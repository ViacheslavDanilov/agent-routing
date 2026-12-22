"""agent-quota: one view of every subscription's quota, and the route that follows from it.

    agent-quota status [--refresh] [--json]   each pool's windows and state
    agent-quota plan   [--refresh] [--json] [--full]   states plus the worker for each kind of work
    agent-quota refresh                       read Codex and Antigravity now, cache the result
    agent-quota record-claude                 statusline stdin -> Claude snapshot (see README)
    agent-quota hook                          SessionStart / UserPromptSubmit hook
    agent-quota clear <pool>                  forget an exhausted mark set after a failed run
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

from . import plugin_version, policy, sensors, store


def _fmt_reset(resets, now):
    if not resets:
        return "-"
    mins = int((resets - now) / 60)
    if mins < 90:
        return f"{mins}m"
    hours = mins / 60
    return f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.1f}d"


def snapshot(refresh=False, now=None):
    cfg = policy.load_config()
    max_age = cfg["max_age_minutes"] * 60
    readings = sensors.refresh(max_age) if refresh else sensors.collect(max_age)
    st = policy.states(readings, cfg, now=now)
    return cfg, readings, st


def cmd_status(args):
    cfg, readings, st = snapshot(args.refresh)
    now = time.time()
    if args.json:
        out = {p: {"state": st[p][0], "reasons": st[p][1], "reading": readings[p]} for p in readings}
        print(json.dumps(out, indent=1))
        return 0
    floor = cfg["pace_min_elapsed"]
    print(f"{'POOL':<11} {'STATE':<11} {'5H':>5} {'RESET':>6} {'7D':>5} {'PACE':>5} {'RESET':>6}  NOTE")
    for pool, r in readings.items():
        w = {x["name"]: x for x in r.get("windows", [])}
        five, week = w.get("5h"), w.get("7d")
        proj = policy.projected(week, now, floor) if week else None
        pace = "%.0f%%" % proj if proj is not None else "-"
        five_used = "%.0f%%" % five["used"] if five else "-"
        week_used = "%.0f%%" % week["used"] if week else "-"
        five_reset = _fmt_reset(five.get("resets_at") if five else None, now)
        week_reset = _fmt_reset(week.get("resets_at") if week else None, now)
        note = "; ".join(st[pool][1])
        print(
            f"{pool:<11} {st[pool][0]:<11} {five_used:>5} {five_reset:>6} "
            f"{week_used:>5} {pace:>5} {week_reset:>6}  {note}"
        )
    print("\nPACE: projected weekly use at reset at the current average rate.")
    return 0


def _ledger_tail(limit=400):
    path = store.state_dir() / "ledger.jsonl"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except (ValueError, RecursionError):
            continue
    return out


def plan_text(cfg, readings, st, compact=False, *, hint=None):
    r = policy.route(st, cfg)
    orch = cfg["orchestrator"]
    full = (hint or cfg.get("hint")) == "full"
    lines = []
    head = policy.summary_line(orch, *st[orch], readings[orch], full=full)
    others = " · ".join(
        policy.summary_line(p, *st[p], readings[p], full=full) for p in readings if p != orch
    )
    lines.append(f"Quota routing (orchestrator pool): {head}")
    if not full:
        lines.append("Follow the route below without recalculating it from usage figures.")
    lines.append(f"Other pools: {others}")
    if full:
        try:
            # The ledger keeps runs of pools that no longer exist.
            records = [r for r in _ledger_tail() if not isinstance(r, dict) or r.get("pool") in sensors.POOLS]
            costs = policy.cost_line(policy.run_costs(records))
        except Exception:  # an optional line: a corrupt ledger never costs the note
            costs = None
        if costs:
            lines.append(costs)
    lines.append("Route now:")
    for kind in ("implement", "taste", "plan", "review", "bug_hunt", "second_opinion", "run"):
        lines.append(f"- {kind}: {r[kind]}")
    if not compact:
        lines.append("Rules: see the quota-routing skill. A `delegate` exit 3 means use the next option.")
    return "\n".join(lines)


def cmd_plan(args):
    cfg, readings, st = snapshot(args.refresh)
    if args.json:
        print(json.dumps({"states": {p: st[p][0] for p in st}, "route": policy.route(st, cfg)}, indent=1))
    else:
        print(plan_text(cfg, readings, st, hint="full" if args.full else None))
    return 0


def cmd_refresh(args):
    with store.try_lock("refresh") as held:
        if not held:
            return 0
        cfg = policy.load_config()
        sensors.refresh(cfg["max_age_minutes"] * 60)
    return 0


def cmd_record_claude(args):
    sensors.record_claude(sys.stdin.read())
    return 0  # never break the statusline


def cmd_clear(args):
    print("cleared" if store.clear_mark(args.pool) else "no mark")
    return 0


def _spawn_refresh():
    """Refresh in the background so the hook never waits on a vendor CLI."""
    me = os.path.abspath(sys.argv[0])
    subprocess.Popen(
        [sys.executable, "-I", me, "refresh"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )


def cmd_hook(args):
    """Inject the route when a session starts, and again only when a pool's state changes."""
    try:
        try:
            event = json.load(sys.stdin)
        except ValueError:
            event = {}
        name = event.get("hook_event_name") or "UserPromptSubmit"
        session = str(event.get("session_id") or "unknown")
        cfg = policy.load_config()
        max_age = cfg["max_age_minutes"] * 60
        age = sensors.cache_age()
        if name == "SessionStart" and (age is None or age > max_age):
            # Block only when there is nothing usable to show; otherwise refresh in the background.
            with store.try_lock("refresh") as held:
                if held:
                    sensors.refresh(max_age, timeout=12)  # the hook's own limit is 30 s
        elif age is None or age > cfg["refresh_minutes"] * 60:
            _spawn_refresh()
        readings = sensors.collect(max_age, cached_only=True)
        st = policy.states(readings, cfg)
        signature = {p: st[p][0] for p in st}
        sfile = store.session_file(session)
        last = store.read_json(sfile)
        if name != "SessionStart" and isinstance(last, dict) and last.get("signature") == signature:
            return 0
        store.write_json(sfile, {"signature": signature, "at": int(time.time())})
        if name == "SessionStart":
            store.prune_sessions()
        text = plan_text(cfg, readings, st, compact=False)
        if name != "SessionStart" and isinstance(last, dict):
            text = "Quota state changed. " + text
        print(json.dumps({"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}))
    except Exception as exc:  # a hook must never break the session
        try:
            store.append_jsonl(store.state_dir() / "errors.jsonl",
                               {"at": int(time.time()), "where": "hook", "error": repr(exc)[:500]})
        except Exception:
            pass
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="agent-quota", description=__doc__.split("\n\n")[0])
    p.add_argument("--version", action="version", version="%(prog)s " + plugin_version())
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--refresh", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)
    pl = sub.add_parser("plan")
    pl.add_argument("--refresh", action="store_true")
    pl.add_argument("--json", action="store_true")
    pl.add_argument("--full", action="store_true", help="include usage figures and ledger costs")
    pl.set_defaults(fn=cmd_plan)
    sub.add_parser("refresh").set_defaults(fn=cmd_refresh)
    sub.add_parser("record-claude").set_defaults(fn=cmd_record_claude)
    sub.add_parser("hook").set_defaults(fn=cmd_hook)
    c = sub.add_parser("clear")
    c.add_argument("pool", choices=sensors.POOLS)
    c.set_defaults(fn=cmd_clear)
    args = p.parse_args(argv)
    return args.fn(args)
