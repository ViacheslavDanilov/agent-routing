"""Read each subscription's own usage report. No estimates from logs or token counts.

A reading is a dict:

    {"pool": "codex", "status": "ok" | "stale" | "unknown" | "missing",
     "observed_at": <epoch>, "reason": <str or None>, "flags": {...},
     "windows": [{"name": "5h" | "7d", "used": <0..100>, "resets_at": <epoch or None>,
                  "length": <seconds>}]}

`missing` means the CLI is not installed. `unknown` means it is installed but gave no usable
numbers (signed out, lapsed plan, format change, timeout): the planner treats both as
unavailable, so a lapsed subscription drops out of routing without breaking anything.
"""

from __future__ import annotations

import calendar
import json
from math import isfinite
import os
import select
import shutil
import signal
import subprocess
import time

from . import store

FIVE_HOURS = 5 * 3600
SEVEN_DAYS = 7 * 86400
POOLS = ("claude", "codex", "agy-gemini")
CLAUDE_RESET_TOLERANCE = 600

# agy pool names, as `agy usage --json` reports them.
# Only the Gemini group is read: Claude and GPT models are never run through Antigravity.
AGY_GROUPS = {"Gemini Models": "agy-gemini"}


def _reading(pool, status, *, windows=None, reason=None, flags=None, observed_at=None):
    return {
        "pool": pool,
        "status": status,
        "observed_at": int(observed_at if observed_at is not None else time.time()),
        "reason": reason,
        "flags": flags or {},
        "windows": windows or [],
    }


def _window(name, used, resets_at, length, now):
    used = float(used)
    if not 0 <= used <= 100.5:
        raise ValueError(f"used {used} out of range")
    if resets_at is not None and resets_at <= now:
        # The window reset after the vendor reported it, so its usage is back to zero.
        return {"name": name, "used": 0.0, "resets_at": None, "length": length, "rolled_over": True}
    return {"name": name, "used": min(used, 100.0), "resets_at": resets_at, "length": length}


def _clean_env():
    """The vendor CLIs handle their own logins. Keep API keys and endpoint overrides out."""
    keep = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "TMPDIR", "CODEX_HOME")
    env = {k: v for k, v in os.environ.items() if k in keep or k.startswith(("LC_", "XDG_", "AGENT_QUOTA_"))}
    return env


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def drain(proc, timeout=5):
    """Collect what a killed process left in its pipes, without waiting on a grandchild
    that escaped the process group and still holds them open."""
    try:
        return proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        return "", "[output abandoned: a child kept the pipes open]"


def run_cmd(args, timeout, stdin_text=None):
    """Run a command in its own process group. Returns (returncode or None on timeout, out, err)."""
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
        env=_clean_env(),
    )
    try:
        out, err = proc.communicate(stdin_text, timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        out, err = drain(proc)
        return None, out, err
    finally:
        _kill_group(proc)


# --- Claude: the statusline writes its stdin `rate_limits` to a file ------------------------------


def claude_snapshot_path():
    return store.state_dir() / "claude.json"


def _claude_windows(limits, observed, max_age_s, now):
    """The snapshot's windows. Some statusline payloads carry one window only, so each window seen
    is remembered (with when it was seen), and a missing one is filled from memory while its reset
    is ahead and the memory is no older than max_age_s. Memory also replaces stale values from idle
    sessions. A memory read or write failure leaves the snapshot's own values available."""
    window_specs = (("five_hour", "5h", FIVE_HOURS), ("seven_day", "7d", SEVEN_DAYS))
    windows, replacements = [], {}
    try:
        with store.locked("claude-windows"):
            memory_path = store.state_dir() / "claude-windows.json"
            memory = store.read_json(memory_path)
            memory = memory if isinstance(memory, dict) else {}
            changed = False
            for key, name, length in window_specs:
                prev = memory.get(name)
                try:
                    prev_used = float(prev["used"])
                    prev_reset = float(prev["resets_at"])
                    prev_at = float(prev["at"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    prev_reset = None
                else:
                    if not (0 <= prev_used <= 100.5 and isfinite(prev_reset) and isfinite(prev_at)):
                        prev_reset = None

                w = limits.get(key)
                if w is None:
                    if prev_reset is not None and prev_reset > now and now - prev_at <= max_age_s:
                        replacements[name] = _window(name, prev_used, prev_reset, length, now)
                    continue
                resets = w.get("resets_at")
                resets = float(resets) if resets is not None else None
                used = float(w["used_percentage"])
                if prev_reset is not None:
                    # A missing reset gives no evidence that the window changed.
                    reset_delta = resets - prev_reset if resets is not None else 0
                    same_window = prev_reset > now and abs(reset_delta) <= CLAUDE_RESET_TOLERANCE
                    earlier_window = prev_reset > now and reset_delta < -CLAUDE_RESET_TOLERANCE
                    if earlier_window or (same_window and prev_used > used):
                        replacements[name] = _window(name, prev_used, prev_reset, length, now)
                        continue
                    later_window = reset_delta > CLAUDE_RESET_TOLERANCE
                    # An older reading is stored only when it is strictly fresher.
                    if observed < prev_at and not (later_window or (same_window and used > prev_used)):
                        continue
                    if same_window and (resets is None or resets <= now):
                        resets = prev_reset  # no usable reset given: keep the live window's
                        if 0 <= used <= 100.5:
                            replacements[name] = _window(name, used, resets, length, now)
                if not (0 <= used <= 100.5 and (resets is None or isfinite(resets)) and isfinite(observed)):
                    continue
                entry = {"used": used, "resets_at": resets, "at": observed}
                if prev != entry:
                    memory[name], changed = entry, True
            if changed:
                try:
                    store.write_json(memory_path, memory)
                except OSError:
                    pass  # memory is optional; what was read still applies
    except (KeyError, OSError, TypeError, ValueError):
        replacements = {}
    for key, name, length in window_specs:
        if name in replacements:
            windows.append(replacements[name])
            continue
        w = limits.get(key)
        if w is not None:
            resets = w.get("resets_at")
            windows.append(_window(name, w["used_percentage"], float(resets) if resets is not None else None,
                                   length, now))
    return windows


def read_claude(max_age_s, now=None):
    now = time.time() if now is None else now
    path = claude_snapshot_path()
    data = store.read_json(path)
    if data is None:
        return _reading("claude", "unknown", reason="no statusline snapshot yet (see README: statusline)")
    try:
        observed = float(data.get("at") or path.stat().st_mtime)
        if observed > now + 60:
            raise ValueError("snapshot is from the future")
        limits = data["rate_limits"]
        windows = _claude_windows(limits, observed, max_age_s, now)
        if not windows:
            raise ValueError("no windows in snapshot")
    except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        return _reading("claude", "unknown", reason=f"bad statusline snapshot: {exc}")
    status = "ok" if now - observed <= max_age_s else "stale"
    return _reading("claude", status, windows=windows, observed_at=observed,
                    reason=None if status == "ok" else f"snapshot {int((now - observed) / 60)} min old")


def record_claude(statusline_json: str, now=None) -> bool:
    """Save the statusline's `rate_limits`. Returns False when the input has none."""
    try:
        data = json.loads(statusline_json)
        limits = data.get("rate_limits")
    except (ValueError, AttributeError):
        return False
    if not isinstance(limits, dict) or not (limits.get("five_hour") or limits.get("seven_day")):
        return False
    store.write_json(claude_snapshot_path(),
                     {"at": int(time.time() if now is None else now), "rate_limits": limits})
    return True


# --- Codex: `codex app-server`, JSON-RPC `account/rateLimits/read` -------------------------------


def _codex_exchange(timeout):
    """Returns the `account/rateLimits/read` result, or raises RuntimeError."""
    proc = subprocess.Popen(
        ["codex", "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=_clean_env(),
    )

    def send(msg):
        proc.stdin.write((json.dumps(msg) + "\n").encode())
        proc.stdin.flush()

    def messages():
        """Yield each JSON line as it arrives; raw reads keep select() honest."""
        fd = proc.stdout.fileno()
        pending = b""
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise RuntimeError(f"codex app-server gave no answer in {timeout}s")
            ready, _, _ = select.select([fd], [], [], min(left, 1.0))
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise RuntimeError("codex app-server closed its output")
            pending += chunk
            if len(pending) > 4_000_000:
                raise RuntimeError("codex app-server sent too much output")
            *lines, pending = pending.split(b"\n")
            for line in lines:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue

    deadline = time.monotonic() + timeout
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": "agent-quota", "version": "0.1"}}})
        for msg in messages():
            if not isinstance(msg, dict) or "method" in msg:  # notifications and server requests
                continue
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(f"initialize failed: {_err_text(msg['error'])}")
                send({"jsonrpc": "2.0", "method": "initialized"})
                send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read"})
            elif msg.get("id") == 2:
                if "error" in msg:
                    raise RuntimeError(f"rateLimits/read failed: {_err_text(msg['error'])}")
                result = msg.get("result")
                if not isinstance(result, dict):
                    raise RuntimeError("rateLimits/read returned no result object")
                return result
        raise RuntimeError("codex app-server gave no answer")
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        _kill_group(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        proc.stdout.close()


def _err_text(err):
    return str(err.get("message", "?")) if isinstance(err, dict) else str(err)[:200]


def parse_codex(result, now=None):
    now = time.time() if now is None else now
    limits = result.get("rateLimits")
    if not isinstance(limits, dict):
        raise ValueError("no rateLimits")
    windows = []
    for key in ("primary", "secondary"):
        w = limits.get(key)
        if not w:
            continue
        mins = int(w["windowDurationMins"])
        name = "5h" if mins == 300 else "7d" if mins == 10080 else f"{mins // 60}h"
        resets = w.get("resetsAt")
        if resets is None and float(w["usedPercent"]) > 0:
            raise ValueError(f"{key} has usage but no reset time")
        windows.append(_window(name, w["usedPercent"], float(resets) if resets else None, mins * 60, now))
    if not windows:
        raise ValueError("no windows")
    credits = (result.get("rateLimitResetCredits") or {}).get("availableCount")
    flags = {
        "plan": limits.get("planType"),
        "ordinary_usage_allowed": result.get("ordinaryUsageAllowed"),
        "limit_reached": limits.get("rateLimitReachedType"),
        "spend_control_reached": limits.get("spendControlReached"),
        "free_resets": credits,
    }
    return windows, flags


def read_codex(timeout=20, now=None):
    if shutil.which("codex") is None:
        return _reading("codex", "missing", reason="codex CLI not installed")
    try:
        result = _codex_exchange(timeout)
        windows, flags = parse_codex(result, now)
    except Exception as exc:  # fail closed on anything, expected or not
        return _reading("codex", "unknown", reason=f"{type(exc).__name__}: {exc}"[:200])
    return _reading("codex", "ok", windows=windows, flags=flags)


# --- Antigravity: `agy usage --json`, which spends no model quota --------------------------------


def _iso(ts):
    return float(calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")))


def parse_agy(data, now=None):
    """Returns {pool: reading}. Raises ValueError when the format is not what we know."""
    now = time.time() if now is None else now
    groups = data["command"]["data"]["groups"]
    out = {}
    for group in groups:
        pool = AGY_GROUPS.get(group.get("name"))
        if pool is None:
            continue
        windows = []
        for bucket in group["buckets"]:
            kind = bucket["window"]
            name, length = {"5h": ("5h", FIVE_HOURS), "weekly": ("7d", SEVEN_DAYS)}[kind]
            frac = float(bucket["remaining_fraction"])
            used = (1 - frac) * 100
            reset = bucket.get("reset_time")
            if reset:
                reset = _iso(reset)
            elif used >= 5:
                # agy leaves out the reset time only on a barely used bucket. More usage and
                # no reset time is a format we do not know.
                raise ValueError(f"{pool} {name}: {used:.0f}% used and no reset time")
            windows.append(_window(name, used, reset or None, length, now))
        if {w["name"] for w in windows} != {"5h", "7d"}:
            raise ValueError(f"{pool}: expected a 5h and a weekly bucket")
        out[pool] = _reading(pool, "ok", windows=windows, observed_at=now)
    if not out:
        raise ValueError("no known pools")
    return out


def read_agy(timeout=30, now=None):
    pools = ("agy-gemini",)
    if shutil.which("agy") is None:
        return {p: _reading(p, "missing", reason="agy CLI not installed") for p in pools}
    try:
        code, out, _ = run_cmd(["agy", "usage", "--json"], timeout)
        if code != 0:
            raise ValueError("timed out" if code is None else f"exit {code}")
        data = json.loads(out)
        if not isinstance(data, dict) or data.get("status") != "SUCCESS":
            raise ValueError(f"status {data.get('status')}")
        found = parse_agy(data, now)
    except Exception as exc:  # fail closed on anything, expected or not
        return {p: _reading(p, "unknown", reason=f"agy usage: {type(exc).__name__}: {exc}"[:200]) for p in pools}
    for p in pools:
        found.setdefault(p, _reading(p, "unknown", reason="pool not in agy usage"))
    return found


# --- all of them -------------------------------------------------------------------------------


def readings_path():
    return store.state_dir() / "readings.json"


def refresh(max_age_s, timeout=20):
    """Read the external pools now and cache them. Claude comes from its snapshot file.

    A refresh that finishes after a newer one has written the cache leaves it alone, so a slow
    run that timed out never overwrites good readings.
    """
    import concurrent.futures as cf

    started = time.time()
    with cf.ThreadPoolExecutor(max_workers=2) as ex:
        codex_f = ex.submit(read_codex, timeout)
        agy_f = ex.submit(read_agy, timeout)
        readings = {"codex": codex_f.result(), **agy_f.result()}
    with store.locked("readings"):
        current = store.read_json(readings_path())
        newer = isinstance(current, dict) and isinstance(current.get("started"), (int, float)) \
            and current["started"] > started
        if not newer:
            store.write_json(readings_path(), {"at": int(time.time()), "started": started, "readings": readings})
    return collect(max_age_s, cached_only=True)


def collect(max_age_s, cached_only=False, now=None):
    """Every pool's reading: Claude from its snapshot, the rest from the cache.

    A cached external reading older than max_age_s is marked stale. With cached_only=False and
    no cache at all, the external pools are read now.
    """
    now = time.time() if now is None else now
    cache = store.read_json(readings_path())
    if not isinstance(cache, dict):
        if not cached_only:
            return refresh(max_age_s)
        cache = {}
    readings = {"claude": read_claude(max_age_s, now)}
    cached = cache.get("readings")
    cached = cached if isinstance(cached, dict) else {}
    for pool in POOLS[1:]:
        r = cached.get(pool)
        if not isinstance(r, dict):
            readings[pool] = _reading(pool, "unknown", reason="not read yet")
            continue
        r = dict(r)
        if not isinstance(r.get("observed_at"), (int, float)):
            readings[pool] = _reading(pool, "unknown", reason="bad cached reading")
            continue
        if r.get("status") == "ok" and now - r["observed_at"] > max_age_s:
            r["status"] = "stale"
            r["reason"] = f"read {int((now - r['observed_at']) / 60)} min ago"
        # A window that reset since it was read is back to zero.
        try:
            r["windows"] = [
                _window(w["name"], w["used"], w.get("resets_at"), w["length"], now) for w in r.get("windows", [])
            ]
            if r["windows"] and all(w.get("rolled_over") for w in r["windows"]):
                # Every window reset since the reading, so its limit flags no longer hold. A spend
                # control is not a window limit and stays until the next reading.
                r["flags"] = {k: v for k, v in (r.get("flags") or {}).items()
                              if k not in ("ordinary_usage_allowed", "limit_reached")}
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            r = _reading(pool, "unknown", reason=f"bad cached reading: {exc}")
        readings[pool] = r
    return readings


def cache_age(now=None):
    now = time.time() if now is None else now
    cache = store.read_json(readings_path())
    if not isinstance(cache, dict) or not isinstance(cache.get("at"), (int, float)):
        return None
    return now - cache["at"]
