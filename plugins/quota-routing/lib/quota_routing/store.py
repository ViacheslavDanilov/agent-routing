"""Files under the state directory: readings, marks, the ledger, per-session hook state, config."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path


def state_dir() -> Path:
    override = os.environ.get("AGENT_QUOTA_HOME")
    if override:
        base = Path(override)
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "agent-quota"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return base


def config_path() -> Path:
    override = os.environ.get("AGENT_QUOTA_CONFIG")
    if override:
        return Path(override)
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "agent-quota" / "config.json"


def read_json(path: Path):
    """The parsed file, or None when it is missing or not valid JSON."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def write_json(path: Path, data) -> None:
    """Write atomically, so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    line = json.dumps(record, sort_keys=True) + "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write(line)


@contextlib.contextmanager
def try_lock(name: str):
    """Yield True when this process holds the lock, False when another one does."""
    path = state_dir() / f"{name}.lock"
    fh = open(path, "a+")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


# --- marks: a pool known to be exhausted until a time ------------------------------------------


def marks_path() -> Path:
    return state_dir() / "marks.json"


def active_marks(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    data = read_json(marks_path()) or {}
    if not isinstance(data, dict):
        return {}
    return {
        pool: mark
        for pool, mark in data.items()
        if isinstance(mark, dict) and isinstance(mark.get("until"), (int, float)) and mark["until"] > now
    }


@contextlib.contextmanager
def locked(name: str):
    """A blocking lock for a short read-modify-write."""
    with open(state_dir() / f"{name}.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _marks_lock():
    return locked("marks")


def set_mark(pool: str, until: float, reason: str, source: str = "reading") -> None:
    """source "reading": a vendor reading showed the limit, a later clean reading clears it.
    source "error": only an error message showed it; it lasts until `until`."""
    with _marks_lock():
        data = active_marks()
        data[pool] = {"until": int(until), "reason": reason, "set_at": int(time.time()), "source": source}
        write_json(marks_path(), data)


def clear_mark(pool: str) -> bool:
    with _marks_lock():
        data = active_marks()
        if pool not in data:
            return False
        del data[pool]
        write_json(marks_path(), data)
        return True


# --- per-session hook state ------------------------------------------------------------------


def session_file(session_id: str) -> Path:
    safe = "".join(c for c in session_id if c.isalnum() or c in "-_")[:80] or "unknown"
    return state_dir() / "sessions" / f"{safe}.json"


def prune_sessions(max_age_days: float = 7) -> None:
    folder = state_dir() / "sessions"
    if not folder.is_dir():
        return
    cutoff = time.time() - max_age_days * 86400
    for entry in folder.glob("*.json"):
        with contextlib.suppress(OSError):
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
