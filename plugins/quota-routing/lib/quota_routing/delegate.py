"""Run one job on Codex or Antigravity, headless, with the limits enforced by the CLI itself.

    delegate codex implement <brief> [--dir D] [--model M] [--effort E]
    delegate codex plan      <brief> [--dir D]                     read-only
    delegate codex review    (--base REF | --uncommitted) [--dir D] read-only
    delegate agy   implement <brief> [--dir D] [--model M]         edits in D only, no shell
    delegate agy   review    <file>... [--model M]                 no tools at all

Prints the report path on stdout. Exit 3 means "this worker is not available now: use the
fallback row", and covers every failure, expected or not. Exit 2 is a usage error. Nothing
here commits, pushes or installs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import policy, sensors, store

UNAVAILABLE = 3

# Vendor error strings only, searched in stderr or an error status, never in the transcript:
# a job about rate limiting must not park the pool.
LIMIT_PATTERN = re.compile(
    r"you've hit your usage limit|usage limit reached|rate_limit_exceeded|resource_exhausted"
    r"|quota exceeded|exceeded your (?:current )?quota",
    re.I,
)

# Paths an Antigravity worker may never write, even inside the working tree: git internals and
# hooks (they run code at commit time), agent rules and settings, CI, secrets, editor tasks.
# A deny on a folder covers everything under it (checked live, 2026-12-13).
PROTECTED = (
    ".git", ".husky", ".pre-commit-config.yaml", "lefthook.yml", ".lefthook.yml",
    ".claude", ".agents", ".github", ".gemini", ".codex", ".vscode", ".idea",
    "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".env", ".env.local", ".envrc", ".mcp.json",
)
# A deny rule does not end an Antigravity run and is not listed in `denied_actions`: the model
# is told, skips the write and says so in its reply (checked live, 2026-12-13).
DENY_NOTICE = "Matches user-configured deny rule"

# Variables that would make a worker bill an API account instead of the subscription.
SECRET_ENV = re.compile(r"(_API_KEY|_AUTH_TOKEN|_ACCESS_TOKEN|_BASE_URL)$|^(ANTHROPIC|OPENAI|GEMINI|GOOGLE_GENAI)_")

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
    return {w["name"]: round(w["used"], 1) for w in (reading or {}).get("windows", [])}


def _worker_env():
    return {k: v for k, v in os.environ.items() if not SECRET_ENV.search(k)}


def _gate(pool, cfg, cli):
    """Refuse to start on a pool that cannot run. Returns the reading taken before the run."""
    if pool in cfg.get("disabled", []):
        raise Unavailable(f"{pool} is disabled in the config")
    if shutil.which(cli) is None:
        raise Unavailable(f"the {cli} CLI is not installed")
    reading = _read_pool(pool)
    state, reasons = policy.pool_state(reading, cfg, store.active_marks())
    if state == "exhausted" or (state == "unavailable" and reading.get("status") != "unknown"):
        raise Unavailable(f"{pool} is {state}: {'; '.join(reasons)}")
    if reading.get("status") == "unknown":
        _say(f"warning: no quota reading for {pool} ({reading.get('reason')}); trying anyway")
    return reading


def _mark_after_failure(pool, cfg, error_text):
    """After a failed run: if the pool is at its limit, park it until the blocking window resets."""
    reading = _read_pool(pool)
    state, _ = policy.pool_state(reading, cfg, {})
    if state == "exhausted":
        limit = cfg["thresholds"]["exhausted_used"]
        blocking = [w["resets_at"] for w in reading.get("windows", []) if w.get("resets_at") and w["used"] >= limit]
        if not blocking:  # a vendor flag, no full window: the short window is the likely one
            blocking = [w["resets_at"] for w in reading.get("windows", []) if w.get("resets_at") and w["name"] == "5h"]
        store.set_mark(pool, min(blocking) if blocking else time.time() + 3600, "vendor reading at the limit",
                       source="reading")
        return True
    if LIMIT_PATTERN.search(error_text or ""):
        # The vendor reading did not show the limit, so a fresh reading must not clear this mark.
        store.set_mark(pool, time.time() + 1800, "the run failed with a limit error", source="error")
        return True
    return False


def _dirty(workdir):
    """Files the failed worker left changed, so the fallback does not start on a half-edited tree."""
    try:
        out = subprocess.run(["git", "-C", str(workdir), "status", "--porcelain"], capture_output=True,
                             text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [line[3:] for line in out.splitlines() if line.strip()]


PROTECTED_FOLDED = {p.casefold() for p in PROTECTED}
# Folders a caller may open one code folder inside with --allow (some projects keep scripts in
# .agents/skills/<name>/scripts/). Git, hooks, CI and secrets never open.
LIFTABLE = {".agents", ".claude", ".codex", ".gemini", ".vscode", ".idea"}
# Agent instructions stay closed inside an allowed folder too.
AGENT_FILES = {"agents.md", "claude.md", "gemini.md", "skill.md"}


# Inside any .git folder everything is watched except bulk data that cannot change what git
# runs: objects (content-addressed) and logs. objects/info stays watched (alternates).
GIT_SKIPPED = {"logs"}  # objects/ is entered only for objects/info, below
MAX_HASH_BYTES = 50_000_000


def _fingerprint(full):
    if full.is_symlink():
        return "link:" + os.readlink(full)
    if full.is_file():
        import hashlib

        h = hashlib.sha256()
        with open(full, "rb") as fh:
            read = 0
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
                read += len(chunk)
                if read > MAX_HASH_BYTES:
                    break
        return "sha256:" + h.hexdigest()
    return "dir" if full.is_dir() else "other"


def _protected(rel_parts, allow=()):
    folded = tuple(part.casefold() for part in rel_parts)
    for prefix in allow:
        if folded[:len(prefix)] == prefix:
            rest = folded[len(prefix):]
            return any(p in PROTECTED_FOLDED for p in rest) or bool(rest) and rest[-1] in AGENT_FILES
    return any(p in PROTECTED_FOLDED for p in folded)


def _allowed_prefixes(workdir, raw):
    """--allow folders as tuples of case-folded parts. Each must be an existing folder inside the
    tree, reached without a symlink, at least one level below one of LIFTABLE, with no other
    protected name on its path. Anything else is a usage error."""
    root = Path(workdir).resolve()
    out = []
    for item in raw or ():
        full = Path(item) if Path(item).is_absolute() else root / item
        try:
            rel = full.resolve().relative_to(root)
        except ValueError:
            raise SystemExit(f"delegate: --allow {item} is outside {root}") from None
        if not full.is_dir() or Path(os.path.normpath(full)) != root / rel:
            raise SystemExit(f"delegate: --allow {item} must be a folder inside the tree, not a link")
        folded = tuple(p.casefold() for p in rel.parts)
        hits = [i for i, p in enumerate(folded) if p in PROTECTED_FOLDED]
        if len(hits) != 1 or folded[hits[0]] not in LIFTABLE or hits[0] == len(folded) - 1 \
                or any(p in AGENT_FILES for p in folded):
            raise SystemExit(
                f"delegate: --allow {item} must be a folder below one of {', '.join(sorted(LIFTABLE))}, "
                "such as .agents/skills/<name>/scripts; git, hooks, CI and secrets never open")
        out.append(folded)
    return tuple(out)


def _tree_state(workdir, allow=()):
    """{relative path: fingerprint} for every symlink and every path under a protected name, at
    any depth and in any case, found by walking the folder itself: ignored files and nested
    repositories count too. Raises OSError when the folder cannot be walked."""
    root = Path(workdir)
    state = {}
    errors = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=errors.append):
        rel_dir = Path(dirpath).relative_to(root)
        if rel_dir.parts and rel_dir.parts[-1].casefold() == ".git":
            dirnames[:] = [d for d in dirnames if d.casefold() not in GIT_SKIPPED]
        elif len(rel_dir.parts) >= 2 and rel_dir.parts[-2].casefold() == ".git" \
                and rel_dir.parts[-1].casefold() == "objects":
            dirnames[:] = [d for d in dirnames if d.casefold() == "info"]
            filenames = []
        for name in dirnames + filenames:
            full = Path(dirpath) / name
            rel = rel_dir / name
            if full.is_symlink() or _protected(rel.parts, allow):
                state[str(rel)] = _fingerprint(full)
    if errors:
        raise OSError(f"cannot walk {root}: {errors[0]}")
    return state


def _guard_violations(workdir, before, allow=()):
    """Paths this run created, changed or removed that no worker may touch: a protected name at
    any depth, compared without case, or a symlink. A second line behind the CLI's own rules,
    which match path strings and may miss `.Claude/` or a nested `AGENTS.md`."""
    after = _tree_state(workdir, allow)
    root = Path(workdir).resolve()
    bad = []
    for rel in sorted(set(before) | set(after)):
        if before.get(rel) == after.get(rel):
            continue
        fp = after.get(rel)
        if fp and fp.startswith("link:") and not _protected(Path(rel).parts, allow):
            target = (root / rel).parent / fp[5:]
            try:
                target.resolve().relative_to(root)
                continue  # a new link that stays inside the tree is ordinary work
            except ValueError:
                bad.append(f"{rel} (symlink out of the tree)")
                continue
        bad.append(rel if fp else f"{rel} (removed)")
    return bad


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


def _ledger(pool, task, model, before, after, started, ok, extra):
    record = {
        "at": int(time.time()), "pool": pool, "task": task, "model": model, "ok": ok,
        "seconds": int(time.time() - started), "before": _windows_brief(before),
        "after": _windows_brief(after) if after else None, "cwd": os.getcwd(),
    }
    record.update(extra or {})
    store.append_jsonl(store.state_dir() / "ledger.jsonl", record)
    return record


def _succeeded(pool, task, model, before, started, report, extra=None):
    record = _ledger(pool, task, model, before, _read_pool(pool), started, True, extra)
    if record["after"]:
        delta = {k: round(v - record["before"].get(k, 0), 1) for k, v in record["after"].items()}
        _say(f"{pool} quota used by this run: {delta} (now {record['after']})")
    print(report)


def _failed(pool, task, model, cfg, before, started, problem, error_text, run, workdir=None, extra=None):
    marked = _mark_after_failure(pool, cfg, error_text)
    _ledger(pool, task, model, before, None, started, False, extra)
    msg = problem + (" (pool parked until its limit resets)" if marked else "") + f"; output in {run}"
    if task == "implement" and workdir is not None:
        changed = _dirty(workdir)
        if changed:
            msg += f". The tree has changes from this run ({', '.join(changed[:10])}): check or discard them first"
    raise Unavailable(msg)


def _snapshot_tree(workdir, allow=()):
    """The guard's view before a run. A tree that cannot be read is not handed to a worker."""
    try:
        return _tree_state(workdir, allow)
    except OSError as exc:
        raise Unavailable(f"cannot check the working tree before the run: {exc}") from exc


def _enforce_guard(pool, task, model, before, started, run, workdir, tree_before, extra, allow=()):
    try:
        bad = _guard_violations(workdir, tree_before, allow)
    except OSError as exc:
        bad = [f"(the tree could not be checked after the run: {exc})"]
    if bad:
        _ledger(pool, task, model, before, None, started, False, dict(extra, guard=bad))
        raise Unavailable(
            "the worker changed paths no worker may change: " + ", ".join(bad[:10])
            + ". Discard those changes (git checkout / rm) before anything else; output in " + str(run)
        )


def _run(cmd, timeout, cwd, stdin_text=None):
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True,
        env=_worker_env(),
    )
    try:
        out, err = proc.communicate(stdin_text, timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        sensors._kill_group(proc)
        out, err = sensors.drain(proc)
        return None, out, err + f"\n[delegate: killed after {timeout}s]"
    finally:
        sensors._kill_group(proc)


def _real_parts(workdir, folded):
    """The on-disk spelling of an allowed folder, for the sandbox and the prompt."""
    cur, parts = Path(workdir), []
    for want in folded:
        name = next((n for n in os.listdir(cur) if n.casefold() == want), want)
        parts.append(name)
        cur = cur / name
    return parts


def _allow_text(workdir, allow):
    if not allow:
        return ""
    names = ", ".join("/".join(_real_parts(workdir, a)) for a in allow)
    return f"- The brief is about code in {names}: you may edit files there, but no SKILL.md or AGENTS.md.\n"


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
    allow = _allowed_prefixes(workdir, getattr(args, "allow", None))
    run = _run_dir(pool, args.task)
    report, log = run / "report.md", run / "log.txt"
    # Ignore sandbox relaxations in the user's Codex config: no network, and no writable root
    # beyond the folders passed with --allow (Codex keeps .agents and .codex read-only otherwise;
    # a root inside one opens that folder only, checked live 2026-12-14).
    roots = [str(workdir.joinpath(*_real_parts(workdir, a))) for a in allow]
    common = ["-c", f"model_reasoning_effort={effort}", "-o", str(report),
              "-c", f"sandbox_workspace_write.writable_roots={json.dumps(roots)}",
              "-c", "sandbox_workspace_write.network_access=false"]
    if model:
        common = ["-m", model] + common

    if args.task in ("implement", "plan"):
        brief = Path(args.brief).resolve()
        if not brief.is_file():
            raise SystemExit(f"delegate: no brief at {args.brief}")
        if args.task == "implement":
            prompt = (
                f"Read the brief at {brief} and implement it in this working tree.\n{LIMITS_TEXT}\n"
                + _allow_text(workdir, allow) +
                "When done, reply with: the files you changed, the commands you ran and what they "
                "printed, and anything you could not do."
            )
            sandbox = "workspace-write"  # Codex keeps .git read-only and the home folder closed
        else:
            prompt = (
                f"Read the brief at {brief}. Do not edit any file. Return a plan: the approach and "
                "the alternatives you rejected with the reason for each; the files that change; the "
                "steps in order, each with a check that passes or fails; the risks. Mark which steps "
                "depend on taste (visual, copy, UX)."
            )
            sandbox = "read-only"
        cmd = ["codex", "exec", "-C", str(workdir), "-s", sandbox] + common + [prompt]
        cwd, timeout = None, 3600
    else:  # review
        target = ["--base", args.base] if args.base else ["--uncommitted"]
        cmd = ["codex", "exec", "review"] + target + ["-c", "sandbox_mode=read-only"] + common
        cwd, timeout = str(workdir), 1800

    tree_before = _snapshot_tree(workdir, allow) if args.task == "implement" else None
    started = time.time()
    code, out, err = _run(cmd, timeout, cwd)
    log.write_text(f"$ {' '.join(cmd)}\n\n--- stdout\n{out}\n--- stderr\n{err}", encoding="utf-8")
    if args.task == "implement":
        _enforce_guard(pool, args.task, model, before, started, run, workdir, tree_before, {"exit": code}, allow)
    has_report = report.is_file() and report.read_text(encoding="utf-8", errors="replace").strip()
    if code != 0 or not has_report:
        problem = "timed out" if code is None else f"exit {code}" if code != 0 else "the run produced no report"
        _failed(pool, args.task, model, cfg, before, started, f"{problem} (a partial report is not a result)",
                err[-4000:], run, workdir, {"exit": code})
    _succeeded(pool, args.task, model, before, started, report, {"exit": code})


# --- Antigravity -------------------------------------------------------------------------------


def _agy_result(path):
    """(reply, error). A denied action or an empty reply is a failed run, whatever the exit code."""
    data = store.read_json(path)
    if not isinstance(data, dict):
        return None, "no JSON output"
    reply = data.get("response")
    reply = reply.strip() if isinstance(reply, str) else ""
    if data.get("denied_actions"):
        names = ", ".join(str(a.get("action", "?")) if isinstance(a, dict) else "?" for a in data["denied_actions"])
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
    workdir, allow = None, ()

    if args.task == "implement":
        workdir = Path(args.dir).resolve()
        allow = _allowed_prefixes(workdir, args.allow)
        src = Path(args.brief)
        if not src.is_file():
            raise SystemExit(f"delegate: no brief at {args.brief}")
        # The worker reads a copy, so it gets no read access to the folder the brief came from.
        brief = run / "BRIEF.md"
        shutil.copyfile(src, brief)
        settings = {
            # Explicit, so a permissive default in the user's own agy settings never applies:
            # anything not allowed below needs approval, which headless mode cannot give.
            "toolPermission": "request-review",
            "permissions": {
                "allow": [f"read_file({workdir})", f"read_file({brief})", f"write_file({workdir})"],
                "deny": ["command(*)", "mcp(*)", "read_url(*)", "execute_url(*)"]
                # A deny on a folder covers everything under it, so a folder that holds an
                # --allow path loses its deny here; the guard after the run still holds the rest.
                + [f"write_file({workdir / p})" for p in PROTECTED
                   if not any(p.casefold() in a for a in allow)],
            },
        }
        prompt = (
            f"Read the brief at {brief} and implement it in {workdir} by editing files.\n{LIMITS_TEXT}\n"
            + _allow_text(workdir, allow) +
            "- Do not run any command, not even a check: the caller runs it. Commands are refused.\n"
            "- Read and write only inside the folders named here. Any other read or write needs an "
            "approval nobody can give, and ends your run.\n"
            "When done, reply with the files you changed and anything you could not do."
        )
        mode, cwd, timeout = "accept-edits", str(workdir), 2400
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
        if len(prompt) > 1_000_000:
            raise SystemExit("delegate: the files are too large to inline (over 1 MB)")
        settings = {"toolPermission": "strict", "permissions": {"deny": ["command(*)"]}}
        mode, cwd, timeout = "plan", str(run), 900  # an empty folder: nothing to find

    # The prompt goes through stdin: argv is capped at 128 KiB per argument on Linux.
    cmd = ["agy", "--model", model, "--mode", mode, "--disable-slash-commands", "--settings",
           json.dumps(settings), "--output-format", "json", "--print-timeout", f"{timeout - 60}s"]
    tree_before = _snapshot_tree(workdir, allow) if workdir is not None else None
    started = time.time()
    code, out, err = _run(cmd, timeout, cwd, stdin_text=prompt)
    out_json.write_text(out, encoding="utf-8")
    err_txt.write_text(err, encoding="utf-8")
    if workdir is not None:
        _enforce_guard(pool, args.task, model, before, started, run, workdir, tree_before, {"exit": code}, allow)
    reply, problem = _agy_result(out_json)
    data = store.read_json(out_json)
    tokens = (data.get("usage") or {}).get("total_tokens") if isinstance(data, dict) else None
    if problem:
        status_text = problem if problem.startswith("status ") else ""
        _failed(pool, args.task, model, cfg, before, started, problem, err[-4000:] + status_text, run, workdir,
                {"exit": code, "tokens": tokens})
    if DENY_NOTICE in reply:
        _say("warning: a deny rule refused one of the worker's actions (a command or a protected path); "
             "check the diff and the report for what it skipped")
    report.write_text(reply + "\n", encoding="utf-8")
    _succeeded(pool, args.task, model, before, started, report, {"exit": code, "tokens": tokens})


# --- CLI ---------------------------------------------------------------------------------------


def build_parser():
    p = argparse.ArgumentParser(prog="delegate", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="worker", required=True)

    c = sub.add_parser("codex", help="run a job on Codex")
    csub = c.add_subparsers(dest="task", required=True)
    allow_help = ("a code folder under .agents/ or .claude/ (such as .agents/skills/<name>/scripts) that "
                  "the worker may edit; repeat for more")
    for task in ("implement", "plan"):
        t = csub.add_parser(task)
        t.add_argument("brief")
        t.add_argument("--dir", default=".")
        t.add_argument("--model")
        t.add_argument("--effort", choices=["low", "medium", "high", "xhigh"])
        if task == "implement":
            t.add_argument("--allow", action="append", metavar="FOLDER", help=allow_help)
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
    ai.add_argument("--allow", action="append", metavar="FOLDER", help=allow_help)
    ar = asub.add_parser("review")
    ar.add_argument("files", nargs="+")
    ar.add_argument("--model")
    ar.add_argument("--focus")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        cfg = policy.load_config()
        _prune_runs()
        if args.worker == "codex":
            codex(args, cfg)
        else:
            agy(args, cfg)
    except Unavailable as exc:
        _say(f"{exc}. Use the fallback row.")
        return UNAVAILABLE
    except SystemExit as exc:
        if isinstance(exc.code, str):  # a usage error such as a missing brief
            print(exc.code, file=sys.stderr)
            return 2
        raise
    except Exception:  # the fallback contract holds for bugs too
        _say("unexpected error, use the fallback row:\n" + traceback.format_exc(limit=5))
        return UNAVAILABLE
    return 0
