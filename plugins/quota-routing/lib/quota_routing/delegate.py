"""Run one job on Codex or Antigravity, headless, with the limits enforced by the CLI itself.

    delegate codex implement <brief> [--dir D] [--model M] [--effort E]
    delegate codex plan      <brief> [--dir D]                     read-only
    delegate codex review    (--base REF | --uncommitted) [--dir D] read-only
    delegate agy   implement <brief> [--dir D] [--model M]         edits in D only, no shell
    delegate agy   review    <file>... [--model M]                 no tools at all

Prints the report path on stdout. Exit 3 means "this worker is not available now: use the
fallback row". Exit 2 is a usage error. Nothing here commits, pushes or installs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

from . import policy, sensors, store

UNAVAILABLE = 3
LIMIT_PATTERN = re.compile(
    r"usage limit|rate[ _-]?limit|quota|resource_exhausted|\b429\b|limit (?:reached|exceeded)|exceeded your",
    re.I,
)

LIMITS_TEXT = """Limits:
- Edit only what the brief names. Never run git add, git commit, git push or any command that
  changes git state.
- Never install or upgrade a package or a tool.
- Never edit AGENTS.md, CLAUDE.md, .agents/, .claude/ or .github/ unless the brief is about them.
- Do not use skills or slash commands."""


class Unavailable(Exception):
    pass


def _say(msg):
    print(f"delegate: {msg}", file=sys.stderr)


def _pool_for_model(model):
    return "agy-claude" if model.startswith(("claude-", "gpt-")) else "agy-gemini"


def _read_pool(pool):
    if pool == "codex":
        return sensors.read_codex()
    return sensors.read_agy()[pool]


def _windows_brief(reading):
    return {w["name"]: round(w["used"], 1) for w in reading.get("windows", [])}


def _gate(pool, cfg, cli):
    """Refuse to start on a pool that cannot run. Returns the reading taken before the run."""
    if shutil.which(cli) is None:
        raise Unavailable(f"the {cli} CLI is not installed")
    reading = _read_pool(pool)
    state, reasons = policy.pool_state(reading, cfg, store.active_marks())
    if state == "exhausted" or (state == "unavailable" and reading.get("status") != "unknown"):
        raise Unavailable(f"{pool} is {state}: {'; '.join(reasons)}")
    if reading.get("status") == "unknown":
        _say(f"warning: no quota reading for {pool} ({reading.get('reason')}); trying anyway")
    return reading


def _mark_after_failure(pool, cfg, text):
    """After a failed run: if the pool is at its limit, park it until the window resets."""
    reading = _read_pool(pool)
    state, _ = policy.pool_state(reading, cfg, {})
    resets = [w["resets_at"] for w in reading.get("windows", []) if w.get("resets_at")]
    if state == "exhausted":
        full = [w["resets_at"] for w in reading["windows"] if w.get("resets_at") and w["used"] >= 98]
        until = max(full or resets or [time.time() + 3600])
        store.set_mark(pool, until, "vendor reading at the limit")
        return True
    if LIMIT_PATTERN.search(text or ""):
        store.set_mark(pool, time.time() + 1800, "the run failed with a limit message")
        return True
    return False


def _run_dir(pool, task):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    d = store.state_dir() / "runs" / f"{stamp}-{pool}-{task}-{os.getpid()}"
    d.mkdir(parents=True, mode=0o700)
    return d


def _prune_runs(keep_days=7):
    root = store.state_dir() / "runs"
    if not root.is_dir():
        return
    cutoff = time.time() - keep_days * 86400
    for d in root.iterdir():
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d)
        except OSError:
            pass


def _finish(pool, task, model, cfg, before, started, ok, report, extra=None):
    after = _read_pool(pool) if ok else None
    record = {
        "at": int(time.time()),
        "pool": pool,
        "task": task,
        "model": model,
        "ok": ok,
        "seconds": int(time.time() - started),
        "before": _windows_brief(before),
        "after": _windows_brief(after) if after else None,
        "cwd": os.getcwd(),
    }
    record.update(extra or {})
    store.append_jsonl(store.state_dir() / "ledger.jsonl", record)
    if ok and after:
        delta = {k: round(v - record["before"].get(k, 0), 1) for k, v in record["after"].items()}
        _say(f"{pool} quota used by this run: {delta} (now {record['after']})")
    if ok:
        print(report)


# --- Codex -------------------------------------------------------------------------------------


def _codex_model(cfg, override):
    if override:
        return override
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    data = store.read_json(home / "models_cache.json") or {}
    try:
        slugs = {m["slug"] for m in data["models"]}
    except (KeyError, TypeError):
        slugs = set()
    for slug in cfg["models"]["codex_implement"]:
        if slug in slugs:
            return slug
    return None  # let Codex use its own default


def codex(args, cfg):
    pool = "codex"
    before = _gate(pool, cfg, "codex")
    model = _codex_model(cfg, args.model)
    effort = args.effort or cfg["models"]["codex_effort"]
    workdir = Path(args.dir).resolve()
    run = _run_dir(pool, args.task)
    report, log = run / "report.md", run / "log.txt"
    base = ["codex", "exec"]
    common = ["-c", f"model_reasoning_effort={effort}", "-o", str(report)]
    if model:
        common = ["-m", model] + common

    if args.task in ("implement", "plan"):
        brief = Path(args.brief).resolve()
        if not brief.is_file():
            raise SystemExit(f"delegate: no brief at {args.brief}")
        if args.task == "implement":
            prompt = (
                f"Read the brief at {brief} and implement it in this working tree.\n{LIMITS_TEXT}\n"
                "When done, reply with: the files you changed, the commands you ran and what they "
                "printed, and anything you could not do."
            )
            sandbox = "workspace-write"
        else:
            prompt = (
                f"Read the brief at {brief}. Do not edit any file. Return a plan: the approach and "
                "the alternatives you rejected with the reason for each; the files that change; the "
                "steps in order, each with a check that passes or fails; the risks. Mark which steps "
                "depend on taste (visual, copy, UX)."
            )
            sandbox = "read-only"
        cmd = base + ["-C", str(workdir), "-s", sandbox] + common + [prompt]
        cwd = None
        timeout = 3600
    else:  # review
        target = ["--base", args.base] if args.base else ["--uncommitted"]
        cmd = base + ["review"] + target + ["-c", "sandbox_mode=read-only"] + common
        cwd = str(workdir)
        timeout = 1800

    started = time.time()
    code, out, err = _run(cmd, timeout, cwd)
    log.write_text(f"$ {' '.join(cmd[:-1] if args.task != 'review' else cmd)}\n{out}\n{err}", encoding="utf-8")
    ok = report.is_file() and report.stat().st_size > 0
    if not ok:
        tail = (out + err)[-4000:]
        marked = _mark_after_failure(pool, cfg, tail)
        _finish(pool, args.task, model, cfg, before, started, False, report, {"exit": code})
        raise Unavailable(
            f"the run produced no report (exit {code}{', pool marked exhausted' if marked else ''}; log: {log})"
        )
    _finish(pool, args.task, model, cfg, before, started, True, report, {"exit": code})


def _run(cmd, timeout, cwd):
    import subprocess

    proc = subprocess.Popen(
        cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        sensors._kill_group(proc)
        out, err = proc.communicate()
        return None, out, err + f"\n[delegate: killed after {timeout}s]"
    finally:
        sensors._kill_group(proc)


# --- Antigravity -------------------------------------------------------------------------------


def _agy_result(path):
    """(reply, error). A denied action or an empty reply is a failed run, whatever the exit code."""
    data = store.read_json(path)
    if not isinstance(data, dict):
        return None, "no JSON output"
    reply = (data.get("response") or "").strip()
    if data.get("denied_actions"):
        names = ", ".join(a.get("action", "?") for a in data["denied_actions"])
        return None, f"a tool call was denied ({names}), which ends a headless run"
    if data.get("status") != "SUCCESS":
        return None, f"status {data.get('status')}: {reply[:300]}"
    if not reply:
        return None, "empty reply"
    return reply, None


def agy(args, cfg):
    m = cfg["models"]
    model = args.model or (m["agy_implement"] if args.task == "implement" else m["agy_review"])
    pool = _pool_for_model(model)
    before = _gate(pool, cfg, "agy")
    run = _run_dir(pool, args.task)
    out_json, err_txt, report = run / "out.json", run / "err.txt", run / "report.md"

    if args.task == "implement":
        workdir = Path(args.dir).resolve()
        brief = Path(args.brief).resolve()
        if not brief.is_file():
            raise SystemExit(f"delegate: no brief at {args.brief}")
        settings = {
            "permissions": {
                "allow": [f"read_file({workdir})", f"read_file({brief.parent})", f"write_file({workdir})"],
                "deny": ["command(*)", f"write_file({workdir / '.git'})"],
            }
        }
        prompt = (
            f"Read the brief at {brief} and implement it in {workdir} by editing files.\n{LIMITS_TEXT}\n"
            "- Do not run any command, not even a check: the caller runs it. A command is denied and "
            "would end your run.\n- Read and write only inside the folders named here.\n"
            "When done, reply with the files you changed and anything you could not do."
        )
        cmd = ["agy", "-p", prompt, "--model", model, "--mode", "accept-edits",
               "--disable-slash-commands", "--settings", json.dumps(settings)]
        cwd = str(workdir)
        timeout = 2400
    else:  # review: everything inlined, no tool at all
        parts = [
            "You review one change. Everything you need is below. Do not call any tool, do not read "
            "or write files, do not run commands and do not use skills: answer from the text alone.\n\n"
            "Report only real problems, most severe first: bugs, security holes, data loss, a "
            "mismatch with the brief. For each: the file and line, what goes wrong, and the input "
            "that triggers it. No style remarks. If you find nothing, say so in one line."
        ]
        if args.focus:
            parts.append(f"Focus: {args.focus}")
        for f in args.files:
            p = Path(f)
            if not p.is_file():
                raise SystemExit(f"delegate: no file {f}")
            parts.append(f"===== {f} =====\n\n{p.read_text(encoding='utf-8', errors='replace')}")
        prompt = "\n\n".join(parts)
        if len(prompt) > 400_000:
            raise SystemExit("delegate: the files are too large to inline (over 400 kB)")
        settings = {"toolPermission": "strict", "permissions": {"deny": ["command(*)"]}}
        cmd = ["agy", "-p", prompt, "--model", model, "--mode", "plan",
               "--disable-slash-commands", "--settings", json.dumps(settings)]
        cwd = str(run)  # an empty folder: nothing to find even if a read slipped through
        timeout = 900

    cmd += ["--output-format", "json", "--print-timeout", f"{timeout - 60}s"]
    started = time.time()
    code, out, err = _run(cmd, timeout, cwd)
    out_json.write_text(out, encoding="utf-8")
    err_txt.write_text(err, encoding="utf-8")
    reply, problem = _agy_result(out_json)
    data = store.read_json(out_json) or {}
    tokens = (data.get("usage") or {}).get("total_tokens") if isinstance(data, dict) else None
    if problem:
        marked = _mark_after_failure(pool, cfg, err[-4000:] + (problem or ""))
        _finish(pool, args.task, model, cfg, before, started, False, report, {"exit": code, "tokens": tokens})
        raise Unavailable(
            f"{problem}{' (pool marked exhausted)' if marked else ''}; output in {run}"
        )
    report.write_text(reply + "\n", encoding="utf-8")
    _finish(pool, args.task, model, cfg, before, started, True, report, {"exit": code, "tokens": tokens})


# --- CLI ---------------------------------------------------------------------------------------


def build_parser():
    p = argparse.ArgumentParser(prog="delegate", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="worker", required=True)

    c = sub.add_parser("codex", help="run a job on Codex")
    csub = c.add_subparsers(dest="task", required=True)
    for task in ("implement", "plan"):
        t = csub.add_parser(task)
        t.add_argument("brief")
        t.add_argument("--dir", default=".")
        t.add_argument("--model")
        t.add_argument("--effort", choices=["low", "medium", "high", "xhigh"])
    r = csub.add_parser("review")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--base")
    g.add_argument("--uncommitted", action="store_true")
    r.add_argument("--dir", default=".")
    r.add_argument("--model")
    r.add_argument("--effort", choices=["low", "medium", "high", "xhigh"])

    a = sub.add_parser("agy", help="run a job on Antigravity")
    asub = a.add_subparsers(dest="task", required=True)
    ai = asub.add_parser("implement")
    ai.add_argument("brief")
    ai.add_argument("--dir", default=".")
    ai.add_argument("--model")
    ar = asub.add_parser("review")
    ar.add_argument("files", nargs="+")
    ar.add_argument("--model")
    ar.add_argument("--focus")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    cfg = policy.load_config()
    _prune_runs()
    try:
        if args.worker == "codex":
            codex(args, cfg)
        else:
            agy(args, cfg)
    except Unavailable as exc:
        _say(f"{exc}. Use the fallback row.")
        return UNAVAILABLE
    return 0
