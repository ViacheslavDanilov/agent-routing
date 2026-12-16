"""Turn readings into a state per pool, and states into a route per kind of work.

States, from most headroom to least:

    surplus   well under pace: spend it, use heavier models and higher effort
    normal    use the project's routing table as written
    economy   over pace or near a limit: move bulk work off this pool
    critical  only for the orchestrator's pool: it may stop mid-task, keep it for dialog
    exhausted at the limit, or a call failed on the limit: do not use until reset
    unavailable  CLI missing, signed out, or no usable reading

Pace is linear: projected = used / elapsed share of the window. Early in a window that share
is floored, so one busy hour on Monday does not read as "will run out by Wednesday".
"""

from __future__ import annotations

import copy
import math
import os
import re
import time

from . import store

ORDER = ["surplus", "normal", "economy", "critical", "exhausted", "unavailable"]

DEFAULTS = {
    "max_age_minutes": 30,
    "refresh_minutes": 5,
    "orchestrator": "claude",
    "hint": "route",
    "disabled": [],
    "pace_min_elapsed": 0.25,
    "thresholds": {
        "exhausted_used": 98,
        "surplus": {"weekly_projected": 60, "five_hour_used": 50},
        "economy": {"weekly_projected": 110, "weekly_used": 85, "five_hour_used": 80},
        # The orchestrator's pool turns to economy earlier: when it stops, the session stops.
        "orchestrator_economy": {"weekly_projected": 100, "weekly_used": 75, "five_hour_used": 70},
        "orchestrator_critical": {"weekly_used": 92, "five_hour_used": 90},
    },
    "models": {
        "codex_implement": ["gpt-6.2-sol", "gpt-6.1-sol"],
        "codex_effort": "high",
        "agy_implement": "gemini-4-neon-high",
        "agy_review": "gemini-4-neon-xhigh",
        "agy_taste": "claude-sonnet-5-5-high",
    },
}


def _merge(base, extra):
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    user = store.read_json(store.config_path())
    cfg = _merge(DEFAULTS, user if isinstance(user, dict) else {})
    for hint in (os.environ.get("AGENT_QUOTA_HINT"), cfg.get("hint")):
        hint = hint.strip().lower() if isinstance(hint, str) else None
        if hint in ("route", "full"):
            cfg["hint"] = hint
            break
    else:
        cfg["hint"] = DEFAULTS["hint"]
    return cfg


class Reason(str):
    """Keep the original reason for status and a plain version for the route hint."""

    def __new__(cls, text, plain=None):
        reason = super().__new__(cls, text)
        reason.plain = text if plain is None else plain
        return reason


def _plain_reason(text):
    if "%" in text:
        text = re.sub(r"(?:[<>~+-]?(?:\d+(?:[.,]\d+)*|[.,]\d+)\s*)?%", "", text)
        text = " ".join(text.split())
    # Sensor errors can include usage figures or timestamps in several formats.
    return "" if any(c.isdigit() for c in text) else text


def _sensor_reason(reading, fallback):
    text = reading.get("reason") or fallback
    return Reason(text, _plain_reason(text) or fallback)


def projected(window, now, floor):
    """Used % at the window's reset if spending continues at the average pace so far.

    None when the window has usage but no reset time: there is no pace to speak of.
    """
    used = window["used"]
    resets = window.get("resets_at")
    if not resets:
        if used > 0:
            return None
        elapsed = floor
    else:
        elapsed = 1 - (resets - now) / window["length"]
        elapsed = min(max(elapsed, floor), 1.0)
    return used / elapsed


def _cleared_by_reading(mark, reading, cfg):
    """A fresh vendor reading taken after the mark, with no limit flag and no full window,
    beats the mark: the owner may have used a free reset, or the limit lifted early."""
    if mark.get("source") == "error":
        return False  # the reading never showed this limit, so it cannot clear it
    if reading.get("status") != "ok" or reading.get("observed_at", 0) <= mark.get("set_at", 0):
        return False
    flags = reading.get("flags") or {}
    if flags.get("ordinary_usage_allowed") is False or flags.get("limit_reached") or flags.get("spend_control_reached"):
        return False
    limit = cfg["thresholds"]["exhausted_used"]
    return all(w["used"] < limit for w in reading.get("windows", []))


def pool_state(reading, cfg, marks, now=None):
    """Returns (state, reasons)."""
    now = time.time() if now is None else now
    pool = reading["pool"]
    if pool in cfg.get("disabled", []):
        return "unavailable", [Reason("disabled in config")]
    mark = marks.get(pool)
    if mark and _cleared_by_reading(mark, reading, cfg):
        mark = None
    if mark:
        mins = int((mark["until"] - now) / 60)
        return "exhausted", [Reason(f"hit its limit ({mark.get('reason', '?')}), retry in {mins} min",
                                    "hit its limit, retry after the reset")]
    status = reading.get("status")
    if status in ("missing", "unknown"):
        return "unavailable", [_sensor_reason(reading, status)]
    flags = reading.get("flags") or {}
    if flags.get("ordinary_usage_allowed") is False or flags.get("limit_reached") or flags.get("spend_control_reached"):
        return "exhausted", [Reason("vendor reports the limit reached")]

    t = cfg["thresholds"]
    is_orch = pool == cfg.get("orchestrator")
    econ = t["orchestrator_economy"] if is_orch else t["economy"]
    floor = cfg["pace_min_elapsed"]
    five = next((w for w in reading["windows"] if w["name"] == "5h"), None)
    week = next((w for w in reading["windows"] if w["name"] == "7d"), None)
    reasons = []
    if status == "stale":
        reasons.append(_sensor_reason(reading, "stale"))

    used_max = max((w["used"] for w in reading["windows"]), default=0)
    if used_max >= t["exhausted_used"]:
        return "exhausted", reasons + [Reason(f"a window is at {used_max:.0f}%", "a window is full")]

    if is_orch:
        crit = t["orchestrator_critical"]
        if (week and week["used"] >= crit["weekly_used"]) or (five and five["used"] >= crit["five_hour_used"]):
            return "critical", reasons + [Reason("the orchestrator is close to its limit")]

    proj = projected(week, now, floor) if week else None
    if (five and five["used"] >= econ["five_hour_used"]) or (week and week["used"] >= econ["weekly_used"]) or (
        proj is not None and proj >= econ["weekly_projected"]
    ):
        if proj is not None and proj >= econ["weekly_projected"]:
            reasons.append(Reason(f"weekly on pace for {proj:.0f}% by reset",
                                  "weekly use is ahead of pace"))
        return "economy", reasons

    sur = t["surplus"]
    if (
        status == "ok"
        and proj is not None
        and proj <= sur["weekly_projected"]
        and (five is None or five["used"] < sur["five_hour_used"])
    ):
        return "surplus", reasons + [Reason(f"weekly on pace for {proj:.0f}% by reset",
                                            "weekly use is behind pace")]
    return "normal", reasons


def states(readings, cfg, marks=None, now=None):
    marks = store.active_marks(now) if marks is None else marks
    return {pool: pool_state(r, cfg, marks, now) for pool, r in readings.items()}


# --- routes ------------------------------------------------------------------------------------

USABLE = ("surplus", "normal", "economy")


def _external_order(st, pools):
    """Usable external pools, most headroom first; ties keep the given order."""
    usable = [p for p in pools if st[p][0] in USABLE]
    return sorted(usable, key=lambda p: ORDER.index(st[p][0]))


REVIEW_CMD = {
    "codex": "`delegate codex review --base <base>`",
    "agy-gemini": "`delegate agy review <diff> BRIEF.md`",
}
HIGH_RISK = "on a high-risk path the project's Claude reviewer still runs; if it cannot, hold the merge"


def _chain(options, last):
    return ", else ".join(options + [last])


def route(st, cfg):
    """The worker for each kind of work, given pool states. Kinds follow the kit's role table.

    Each entry lists its options in order, so after an exit 3 the session takes the next one
    instead of asking again.
    """
    orch = st[cfg["orchestrator"]][0]
    m = cfg["models"]
    impl_cmd = {
        "codex": "Codex `delegate codex implement BRIEF.md`",
        "agy-gemini": f"Gemini `delegate agy implement BRIEF.md` ({m['agy_implement']})",
    }
    impl = _external_order(st, ["codex", "agy-gemini"])
    lenses = _external_order(st, ["codex", "agy-gemini"])
    taste_reserve = st["agy-claude"][0] in USABLE
    claude_can_run = orch not in ("exhausted",)

    r = {}
    if orch == "surplus":
        r["implement"] = "the session (Claude); headroom is spare, keep the project table"
        r["taste"] = "crafter at xhigh"
        r["plan"] = "planner at xhigh; Fable for a foundational decision"
        r["review"] = "reviewer on Opus at xhigh on every pass, not only risky paths"
    elif orch in ("normal", "unavailable"):
        r["implement"] = "the session (Claude), as the project table says"
        r["taste"] = "crafter, as the project table says"
        r["plan"] = "planner, as the project table says"
        r["review"] = "reviewer, as the project table says"
    elif orch == "economy":
        r["implement"] = _chain([impl_cmd[p] for p in impl], "the session (Claude)")
        r["taste"] = "crafter on Sonnet at high, not xhigh"
        r["plan"] = "planner on Opus at high, only for a structural change"
        r["review"] = f"reviewer on Sonnet at high; {HIGH_RISK.replace('still runs', 'runs on Opus')}"
    else:  # critical or exhausted
        stop = "stop and tell the owner: no pool can do it"
        r["implement"] = _chain([impl_cmd[p] for p in impl], stop)
        r["taste"] = (
            f"Claude via Antigravity `delegate agy implement BRIEF.md --model {m['agy_taste']}` (small pool)"
            if taste_reserve
            else "pause taste work and tell the owner"
        )
        plan_opts = ["Codex read-only `delegate codex plan BRIEF.md --effort xhigh`"] if "codex" in impl else []
        r["plan"] = _chain(plan_opts, "planner on Opus at high" if claude_can_run else stop)
        review_opts = [REVIEW_CMD[p] for p in lenses]
        r["review"] = _chain(review_opts, "reviewer on Sonnet at high" if claude_can_run else stop) + (
            f"; the session judges the findings; {HIGH_RISK}"
        )

    no_claude_lens = orch in ("critical", "exhausted")
    r["bug_hunt"] = _chain(
        [REVIEW_CMD[p] for p in lenses],
        "not run: record it as not run" if no_claude_lens else "/code-review in a fresh subagent",
    )
    # A second opinion comes from a family that did not write the code. When the route sends
    # implementation to an external worker, that worker's pool is left out here.
    second = _external_order(st, ["agy-gemini", "codex"])
    if orch in ("economy", "critical", "exhausted") and impl:
        second = [p for p in second if p != impl[0]]
    r["second_opinion"] = _chain(
        [REVIEW_CMD[p] for p in second], "not run: record it as not run"
    ) + "; skip the pool whose worker wrote the change"
    r["run"] = "runner on Haiku" if orch not in ("critical", "exhausted") else "run commands in Bash yourself"
    return r


def summary_line(pool, state, reasons, reading, *, full=True):
    text = f"{pool} {state.upper()}"
    if full:
        nums = ", ".join(f"{w['name']} {w['used']:.0f}%" for w in reading.get("windows", []))
        if nums:
            text += f" ({nums})"
    else:
        reasons = filter(None, (r.plain if isinstance(r, Reason) else _plain_reason(r) for r in reasons))
    why = "; ".join(reasons)
    if why:
        text += f": {why}"
    return text


def run_costs(records, keep=20):
    """{(pool, task): median 5h-window points one run used}, from the last `keep` successful runs
    of each kind in the ledger that ran alone among delegate runs on their pool."""
    # A run that overlapped another run on the same pool shares the window's movement with it,
    # so its before/after is not one run's cost: such runs are left out.
    spans = {}
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("pool"), str):
            try:
                end = float(rec["at"])
                spans.setdefault(rec["pool"], []).append((end - float(rec.get("seconds") or 0), end, id(rec)))
            except (KeyError, TypeError, ValueError, OverflowError):
                pass

    def overlaps(rec):
        try:
            end = float(rec["at"])
            start = end - float(rec.get("seconds") or 0)
        except (KeyError, TypeError, ValueError, OverflowError):
            return False  # no times recorded: nothing to compare
        return any(s < end and start < e for s, e, i in spans.get(rec["pool"], ()) if i != id(rec))

    by_kind = {}
    for rec in records:
        if not isinstance(rec, dict) or not rec.get("ok"):
            continue
        pool, task = rec.get("pool"), rec.get("task")
        if not isinstance(pool, str) or not isinstance(task, str):
            continue
        before, after = rec.get("before") or {}, rec.get("after") or {}
        try:
            used = float(after["5h"]) - float(before["5h"])
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
            continue
        if not math.isfinite(used) or used < 0:  # garbage, or the window reset during the run
            continue
        if overlaps(rec):
            continue
        by_kind.setdefault((pool, task), []).append(used)
    out = {}
    for kind, values in by_kind.items():
        values = sorted(values[-keep:])
        mid = len(values) // 2
        out[kind] = values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2
    return out


def cost_line(costs):
    if not costs:
        return None
    parts = [f"{pool} {task} " + ("<1%" if value < 1 else f"~{value:.0f}%")
             for (pool, task), value in sorted(costs.items())]
    return "Typical 5h-window cost of one run (ledger median): " + ", ".join(parts) if parts else None

