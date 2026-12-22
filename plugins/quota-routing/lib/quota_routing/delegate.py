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
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import unicodedata
from pathlib import Path

from . import plugin_version, policy, sensors, store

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
    "AGENTS.md", "AGENTS.override.md", "CLAUDE.md", "CLAUDE.local.md", "GEMINI.md", "SKILL.md",
    ".env", ".env.local", ".envrc", ".mcp.json",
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
- Never edit agent instructions or settings: AGENTS.md, CLAUDE.md, GEMINI.md, SKILL.md, any
  Markdown under .agents/ or .claude/, .agents/, .claude/, .github/ or .git/, except a code folder
  this prompt opens below. Such a change fails the whole run.
- Do not use skills or slash commands."""


class Unavailable(Exception):
    pass


def _say(msg):
    print(f"delegate: {msg}", file=sys.stderr)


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


def _work_signature(workdir):
    """What git sees as changed under --dir (modified, deleted and untracked files, each with a
    hash of its content), to tell whether an implement run changed anything. Ignored files and
    nested repositories are not in it. None outside git, or when git cannot list (the check is
    then skipped)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        out = subprocess.run(["git", "-C", str(workdir), "ls-files", "-z", "-m", "-d", "-o", "--exclude-standard"],
                             capture_output=True, timeout=60, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    sig = set()
    budget = [500_000_000]  # bytes hashed per snapshot; past it, size and mtime stand in
    state = store.state_dir().resolve()
    for rel in out.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if not rel:
            continue
        full = Path(workdir) / rel
        try:  # delegate's own reports and logs are not the worker's work
            if full.resolve() == state or state in full.resolve().parents:
                continue
        except (OSError, RuntimeError):
            pass
        try:
            if full.is_symlink():
                sig.add((rel, "link", os.readlink(full)))
            elif full.is_file() and full.stat().st_size <= min(MAX_HASH_BYTES, budget[0]):
                budget[0] -= full.stat().st_size
                sig.add((rel, full.stat().st_mode & 0o7777, hashlib.sha256(full.read_bytes()).hexdigest()))
            else:
                st = full.lstat()
                sig.add((rel, st.st_size, st.st_mtime_ns))
        except OSError:
            sig.add((rel, None, None))
    return frozenset(sig)


def _require_a_change(pool, task, model, cfg, before, started, run, workdir, sig_before, extra):
    """An implement run that left the tree as it found it produced nothing: exit 3, unparked."""
    if sig_before is None or _work_signature(workdir) != sig_before:
        return
    # No workdir: _failed would list files that were dirty before the run as the run's changes.
    _failed(pool, task, model, cfg, before, started,
            "the run changed no file git tracks or would track (read its report: if the brief was already "
            "met, or the change is only in ignored files, take it from there; otherwise use the next "
            "option)", "", run, None, extra)


def _dirty(workdir):
    """Files the failed worker left changed, so the fallback does not start on a half-edited tree."""
    try:
        out = subprocess.run(["git", "-C", str(workdir), "status", "--porcelain"], capture_output=True,
                             text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [line[3:] for line in out.splitlines() if line.strip()]


PROTECTED_FOLDED = {p.casefold() for p in PROTECTED}
# --allow opens one code folder of a skill, and nothing else: <.agents|.claude>/skills/<name>/
# <one of CODE_DIRS>. Hooks, agents, commands, settings, git, CI and secrets never open.
SKILL_ROOTS = {".agents", ".claude"}
CODE_DIRS = {"scripts", "src", "lib", "bin", "tests", "test"}
# Paths under a lifted .agents or .claude that Antigravity is denied whether they exist or not.
WELL_KNOWN = ("settings.json", "settings.local.json", "hooks", "agents", "commands", "rules",
              "output-styles", "AGENTS.md", "CLAUDE.md", ".mcp.json", "delegate-protect")
AGY_SETTINGS_MAX = 100_000  # Linux caps one argument at 128 KiB
OUTSIDE_KEY = "\0outside:"  # no relative path holds a NUL, so these keys never meet a real one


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


def _under(rel_parts, prefix):
    return tuple(rel_parts[:len(prefix)]) == prefix


class Scope(tuple):
    """The --allow folders, plus the paths the project itself protects (PROTECT_FILES)."""

    def __new__(cls, allow=(), extra=(), outside=()):
        obj = super().__new__(cls, allow)
        obj.extra = tuple(extra)  # parts relative to --dir
        obj.outside = tuple(outside)  # absolute paths of listed entries outside --dir
        return obj


# A project lists more paths no worker may change, one per line, relative to the repository
# root: files whose content is a rule rather than code, such as a renderer that encodes a design
# system. Both locations are themselves protected, so a worker cannot edit the list.
PROTECT_FILES = (".agents/delegate-protect", ".claude/delegate-protect")


def _fold(part):
    return unicodedata.normalize("NFC", part).casefold()


def _repo_root(workdir):
    """(repository root, --dir's parts below it, whether the root is a linked worktree), in their
    on-disk spelling, found by git with every GIT_* variable removed so a hook's environment
    cannot point it elsewhere. Outside a repository (or when git fails) it is (--dir, None, False)."""
    work = Path(workdir).resolve()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        out = subprocess.run(["git", "-C", str(work), "rev-parse", "--show-toplevel", "--show-prefix",
                              "--git-dir", "--git-common-dir"],
                             capture_output=True, text=True, timeout=30, env=env)
    except (OSError, subprocess.TimeoutExpired):
        _say(f"note: git could not place {work}; delegate-protect is read from it")
        return work, None, False
    lines = out.stdout.splitlines()
    if out.returncode != 0 or len(lines) < 4 or not lines[0].strip():
        return work, None, False  # git cannot place it: not a repository, or inside .git
    git_dir, common = (work / lines[2].strip()).resolve(), (work / lines[3].strip()).resolve()
    return Path(lines[0].strip()).resolve(), tuple(Path(lines[1].strip()).parts), git_dir != common


def _extra_protected(workdir):
    """(extra, outside): the paths the project protects, read from PROTECT_FILES at the repository
    root and mapped onto --dir. Each is kept as written and, when a link on the way points elsewhere inside the
    repository, as resolved too, so an edit at the real location is caught. A list that is a link
    or not a file, or an entry that is empty, `.`, or leads outside the repository, is a usage
    error. An entry outside --dir comes back as an absolute path in outside."""
    work = Path(workdir).resolve()
    repo, prefix, linked = _repo_root(work)
    # Inside a repository git's prefix says where --dir sits (a worktree under .claude/worktrees/
    # is its own top level, so it passes). When git cannot place it, every part of the path
    # counts, and the folder is refused when any of them is protected.
    # A repository whose own root sits inside a protected folder (~/.claude kept in git, a clone
    # under .agents/) counts as inside it, unless it is a linked worktree such as Claude Code's
    # .claude/worktrees/<name> or Codex's ~/.codex/worktrees/.
    folded = lambda parts: any(p.casefold() in PROTECTED_FOLDED for p in parts)  # noqa: E731
    if any(p.casefold() == ".git" for p in work.parts):
        raise SystemExit(f"delegate: --dir {work} lies inside .git; give the working tree")
    if prefix is None:
        if folded(work.parts):
            raise SystemExit(f"delegate: git could not place --dir {work} in a repository, and its path holds a "
                             "protected folder name; run it from the repository or fix git (`git -C <dir> status`)")
    elif folded(prefix) or work.name.casefold() in PROTECTED_FOLDED:
        raise SystemExit(f"delegate: --dir {work} lies inside a protected folder; give the repository or a "
                         "code folder outside .claude, .agents and the like")
    elif not linked and folded(repo.parts):
        raise SystemExit(f"delegate: the repository at {repo} sits inside a protected folder; use a linked "
                         "worktree (git worktree add) or a clone outside it")
    prefix = prefix or ()
    found = []
    for name in PROTECT_FILES:
        f = repo / name
        if not (f.exists() or f.is_symlink()):
            continue
        if f.is_symlink() or not f.is_file() or f.resolve() != repo / name:
            raise SystemExit(f"delegate: {name} must be a plain file in the repository, not a link or a folder")
        try:
            text = f.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise SystemExit(f"delegate: cannot read {name} as UTF-8: {exc}") from None
        for n, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            path = Path(os.path.normpath(line))
            if "\\" in line or path.is_absolute() or path.parts[:1] == ("..",) or not path.parts \
                    or path.parts == (".",):
                raise SystemExit(f"delegate: {name}:{n}: {line!r} must name a path inside the repository, "
                                 "with / between folders")
            try:
                # Resolved from the line as written: `a/link/../x` follows the link before the `..`.
                real = (repo / line).resolve().relative_to(repo)
            except (ValueError, RuntimeError):
                raise SystemExit(f"delegate: {name}:{n}: {line!r} leads outside the repository") from None
            if not (repo / line).exists():
                _say(f"note: {name}:{n}: {line!r} matches nothing yet; it is still protected")
            found += [path] if real == path else [path, real]
    # Mapped onto --dir by folded names, so neither the list's nor --dir's spelling matters.
    want = tuple(_fold(p) for p in prefix)
    out, outside = [], []
    for path in found:
        got = tuple(_fold(p) for p in path.parts)
        if want[:len(got)] == got:
            raise SystemExit(f"delegate: --dir {work} lies inside {'/'.join(path.parts)}, which delegate-protect "
                             "lists; a run there could change nothing")
        if got[:len(want)] == want:
            out.append(path.parts[len(want):])
        else:
            # Outside --dir. A worker reaches it only through a link, so it is fingerprinted at
            # its real place before and after the run.
            outside.append(repo / path)
    return tuple(out), tuple(outside)


def _protected(rel_parts, allow=()):
    """A protected name at any depth, compared without case, or a path the project protects.
    Inside an --allow folder (matched by its exact on-disk names) only a nested protected name or
    a Markdown file stays protected: Markdown in a skill is instructions."""
    folded = tuple(_fold(p) for p in rel_parts)
    for e in getattr(allow, "extra", ()):
        if folded[:len(e)] == tuple(_fold(p) for p in e):
            return True
    for prefix in allow:
        if _under(rel_parts, prefix):
            rest = rel_parts[len(prefix):]
            if not rest:
                return True  # the folder itself is watched: removing it or swapping in a link fails
            return any(p.casefold() in PROTECTED_FOLDED or p.casefold().endswith(".md") for p in rest)
    return any(p.casefold() in PROTECTED_FOLDED for p in rel_parts)


def _on_disk_parts(root, rel, item):
    """The exact on-disk names of rel under root. Every level must be a real folder, not a link,
    and a name that differs only in case must match exactly one entry."""
    cur, parts = root, []
    for part in rel.parts:
        try:
            names = os.listdir(cur)
        except OSError as exc:
            raise SystemExit(f"delegate: --allow {item}: cannot read {cur}: {exc}") from None
        if part in names:
            name = part
        else:
            want = unicodedata.normalize("NFC", part).casefold()
            matches = [n for n in names if unicodedata.normalize("NFC", n).casefold() == want]
            if len(matches) != 1:
                raise SystemExit(f"delegate: --allow {item}: no single folder named {part} in {cur}")
            name = matches[0]
        cur = cur / name
        if cur.is_symlink() or not cur.is_dir():
            raise SystemExit(f"delegate: --allow {item} must be a folder inside the tree, reached without a link")
        parts.append(name)
    return tuple(parts)


def _allowed_prefixes(workdir, raw):
    """--allow folders as tuples of exact on-disk names: <.agents|.claude>/skills/<name>/<code dir>,
    inside the tree, reached without a link, with no other protected name or Markdown name on the
    way. Anything else is a usage error and nothing runs."""
    root = Path(workdir).resolve()
    out = []
    for item in raw or ():
        full = Path(os.path.normpath(Path(item) if Path(item).is_absolute() else root / item))
        try:
            rel = full.relative_to(root)
        except ValueError:
            raise SystemExit(f"delegate: --allow {item} is outside {root}; give a path relative to --dir") from None
        parts = _on_disk_parts(root, rel, item)
        folded = [p.casefold() for p in parts]
        if len(parts) < 4 or folded[0] not in SKILL_ROOTS or folded[1] != "skills" \
                or folded[3] not in CODE_DIRS or any(p in PROTECTED_FOLDED for p in folded[1:]) \
                or any(p.endswith(".md") for p in folded):
            raise SystemExit(
                f"delegate: --allow {item} must be a skill's code folder, .agents/skills/<name>/<"
                + "|".join(sorted(CODE_DIRS)) + ">; nothing else opens")
        out.append(parts)
    return tuple(out)


def _agy_denies(workdir, allow):
    """Write denies for Antigravity. A deny on a folder covers everything under it, so the outer
    folder of an --allow path cannot keep its deny. Instead every existing sibling on the way down
    is denied, and every existing Markdown file or protected name inside the allowed folder; the
    guard after the run catches anything new."""
    root = Path(workdir)
    lifted = {a[0].casefold() for a in allow}
    denies = [root / p for p in PROTECTED if p.casefold() not in lifted]
    denies += [root.joinpath(*e) for e in getattr(allow, "extra", ())]
    for a in allow:
        denies += [root / a[0] / w for w in WELL_KNOWN]
        denies.append(root.joinpath(*a[:3]) / "SKILL.md")
    chain = {a[:i] for a in allow for i in range(1, len(a) + 1)}
    for a in allow:
        for i in range(len(a)):
            parent = root.joinpath(*a[:i])
            if i == 0:
                continue  # the top level is covered by PROTECTED above
            for name in os.listdir(parent):
                if a[:i] + (name,) not in chain:
                    denies.append(parent / name)
        top = root.joinpath(*a)
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
            keep = []
            for name in dirnames + filenames:
                folded = name.casefold()
                if folded in PROTECTED_FOLDED or folded.endswith(".md") or folded == "node_modules" \
                        or Path(dirpath, name).is_symlink():
                    denies.append(Path(dirpath) / name)  # a folder is denied whole, not walked
                elif name in dirnames:
                    keep.append(name)
            dirnames[:] = keep
    seen, out = set(), []
    for d in denies:
        if str(d) not in seen:
            seen.add(str(d))
            out.append(f"write_file({d})")
    return out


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
    for far in getattr(allow, "outside", ()):
        targets = [far] if not far.is_dir() or far.is_symlink() else \
            [Path(d) / n for d, ds, fs in os.walk(far, followlinks=False, onerror=errors.append) for n in ds + fs]
        for t in targets:
            if t.exists() or t.is_symlink():
                state[OUTSIDE_KEY + str(t)] = _fingerprint(t)
    if errors:
        raise OSError(f"cannot walk {root}: {errors[0]}")
    return state


def _risky_links(workdir, state, allow=()):
    """Existing links a write could pass through to land where the walk after the run does not
    look: a target outside --dir, a protected or listed target, or a loop."""
    root = Path(workdir).resolve()
    out = []
    for rel, fp in state.items():
        if rel.startswith(OUTSIDE_KEY) or not fp.startswith("link:"):
            continue
        try:
            target = (root / rel).resolve().relative_to(root)
        except (ValueError, RuntimeError, OSError):
            out.append(rel)
            continue
        if _protected(target.parts, Scope((), getattr(allow, "extra", ()))):
            out.append(rel)
    return out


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
        parts = Path(rel).parts
        if rel.startswith(OUTSIDE_KEY):
            bad.append(f"{rel[len(OUTSIDE_KEY):]} (listed in delegate-protect, outside --dir)")
            continue
        if fp and fp.startswith("link:") and not _protected(parts, allow):
            if any(_under(parts, a) for a in allow):
                bad.append(f"{rel} (symlink inside an allowed folder)")
                continue
            target = (root / rel).parent / fp[5:]
            try:
                target_rel = target.resolve().relative_to(root)
            except RuntimeError:  # a link loop on Python 3.9
                bad.append(f"{rel} (symlink loop)")
                continue
            except ValueError:
                bad.append(f"{rel} (symlink out of the tree)")
                continue
            if _protected(target_rel.parts, Scope((), getattr(allow, "extra", ()))):
                bad.append(f"{rel} (symlink to a protected path)")
                continue
            continue  # a new link to ordinary code inside the tree is ordinary work
        bad.append(rel if fp else f"{rel} (removed)")
    return bad


def _run_dir(pool, task):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    (store.state_dir() / "runs").mkdir(parents=True, exist_ok=True, mode=0o700)
    return Path(tempfile.mkdtemp(prefix=f"{stamp}-{pool}-{task}-{os.getpid()}-", dir=store.state_dir() / "runs"))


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


def _allow_text(workdir, allow):
    text = ""
    if allow:
        names = ", ".join("/".join(a) for a in allow)
        text += f"- The brief is about code in {names}: you may edit files there, but no Markdown file.\n"
    extra = getattr(allow, "extra", ())
    if extra:
        text += "- The project forbids any edit to: " + ", ".join("/".join(e) or "." for e in extra) + ".\n"
    return text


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
    workdir = Path(args.dir).resolve()
    # A bad value is exit 2 on any worker, so it is checked before the quota gate.
    allow = Scope(_allowed_prefixes(workdir, getattr(args, "allow", None)),
                  *(_extra_protected(workdir) if args.task == "implement" else ()))
    before = _gate(pool, cfg, "codex")
    model = _codex_model(cfg, args.model)
    effort = args.effort or cfg["models"]["codex_effort"]
    run = _run_dir(pool, args.task)
    report, log = run / "report.md", run / "log.txt"
    # Ignore sandbox relaxations in the user's Codex config: no network, and no writable root
    # beyond the folders passed with --allow (Codex keeps .agents and .codex read-only otherwise;
    # a root inside one opens that folder only, checked live 2026-12-14).
    roots = [str(workdir.joinpath(*a)) for a in allow]
    common = ["-c", f"model_reasoning_effort={effort}", "-o", str(report),
              "-c", f"sandbox_workspace_write.writable_roots={json.dumps(roots, ensure_ascii=False)}",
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
    sig_before = _work_signature(workdir) if args.task == "implement" else None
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
    if args.task == "implement":
        _require_a_change(pool, args.task, model, cfg, before, started, run, workdir, sig_before, {"exit": code})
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


def _diff_against(workdir, base):
    """The working tree of --dir against its merge base with BASE: committed and uncommitted
    changes to tracked files, as `codex review --base` sees them. Untracked files are not in it."""
    if not base or base.startswith("-"):
        raise SystemExit(f"delegate: --base {base!r} is not a ref")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git = ["git", "-C", str(Path(workdir).resolve())]
    try:
        mb = subprocess.run(git + ["merge-base", base, "HEAD"], capture_output=True, text=True,
                            timeout=60, env=env)
        if mb.returncode != 0:
            raise SystemExit(f"delegate: git found no merge base with {base} in {workdir}: {mb.stderr.strip()}")
        # Only --dir, paths relative to it; bytes, so CRLF changes survive.
        diff = subprocess.run(git + ["diff", "--no-color", "--no-ext-diff", "--relative", mb.stdout.strip(),
                                     "--", "."], capture_output=True, timeout=120, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(f"delegate: git could not build the diff: {exc}") from exc
    if diff.returncode != 0:
        raise SystemExit(f"delegate: git diff failed: {diff.stderr.decode('utf-8', 'replace').strip()}")
    text = diff.stdout.decode("utf-8", "replace")
    if not text.strip():
        raise SystemExit(f"delegate: no change against {base} in {workdir} (untracked files are not diffed)")
    return text


def _review_prompt(args):
    """The whole review prompt, built before the quota gate so bad input is exit 2."""
    parts = [
        "You review one change. Everything you need is below. Do not call any tool, do not read "
        "or write files, do not run commands and do not use skills: answer from the text alone.\n\n"
        "Report only real problems, most severe first: bugs, security holes, data loss, a "
        "mismatch with the brief. For each: the file and line, what goes wrong, and the input "
        "that triggers it. No style remarks. If you find nothing, say so in one line."
    ]
    if not args.files and args.base is None:
        raise SystemExit("delegate: give the files to review, --base REF, or both")
    if args.focus:
        parts.append(f"Focus: {args.focus}")
    if args.base is not None:
        parts.append(f"===== the change: git diff {args.base}... in {args.dir} =====\n\n"
                     + _diff_against(args.dir, args.base))
    for f in args.files:
        p = Path(f)
        if not p.is_file():
            raise SystemExit(f"delegate: no file {f}")
        parts.append(f"===== {f} =====\n\n{p.read_text(encoding='utf-8', errors='replace')}")
    prompt = "\n\n".join(parts)
    if len(prompt.encode("utf-8", "replace")) > 1_000_000:
        raise SystemExit("delegate: the review is too large to inline (over 1 MB); narrow --dir or split it")
    return prompt


def agy(args, cfg):
    m = cfg["models"]
    model = args.model or (m["agy_implement"] if args.task == "implement" else m["agy_review"])
    if not model.startswith("gemini-"):
        # Exit 3, not a usage error: an old config may still name such a model, and the route's
        # next option has to stay reachable.
        raise Unavailable(f"Antigravity runs Gemini models only, not {model}")
    pool = "agy-gemini"
    workdir, allow, tree_before = None, (), None
    review_prompt = _review_prompt(args) if args.task == "review" else None
    if args.task == "implement":
        workdir = Path(args.dir).resolve()
        allow = Scope(_allowed_prefixes(workdir, args.allow), *_extra_protected(workdir))
        tree_before = _snapshot_tree(workdir, allow)
    before = _gate(pool, cfg, "agy")
    run = _run_dir(pool, args.task)
    out_json, err_txt, report = run / "out.json", run / "err.txt", run / "report.md"

    if args.task == "implement":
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
                + _agy_denies(workdir, allow)
                # A write through an existing link lands wherever it points, which the walk
                # after the run does not follow, so every existing link is denied too.
                + [f"write_file({workdir / rel})" for rel in _risky_links(workdir, tree_before, allow)],
            },
        }
        if len(json.dumps(settings)) > AGY_SETTINGS_MAX:
            raise Unavailable("too many paths to deny one by one for Antigravity (Markdown in the allowed "
                              "folder, or links that lead out of --dir); use Codex or narrow --allow")
        prompt = (
            f"Read the brief at {brief} and implement it in {workdir} by editing files.\n{LIMITS_TEXT}\n"
            + _allow_text(workdir, allow) +
            "- Do not run any command, not even a check: the caller runs it. Commands are refused.\n"
            "- Read and write only inside the folders named here. Any other read or write needs an "
            "approval nobody can give, and ends your run.\n"
            "When done, reply with the files you changed and anything you could not do."
        )
        mode, cwd, timeout = "accept-edits", str(workdir), 2400
    else:  # review: everything inlined, no tool at all; the prompt was built before the gate
        prompt = review_prompt
        settings = {"toolPermission": "strict", "permissions": {"deny": ["command(*)"]}}
        mode, cwd, timeout = "plan", str(run), 900  # an empty folder: nothing to find

    # The prompt goes through stdin: argv is capped at 128 KiB per argument on Linux.
    cmd = ["agy", "--model", model, "--mode", mode, "--disable-slash-commands", "--settings",
           json.dumps(settings), "--output-format", "json", "--print-timeout", f"{timeout - 60}s"]
    if workdir is not None and tree_before is None:
        tree_before = _snapshot_tree(workdir, allow)
    sig_before = _work_signature(workdir) if workdir is not None else None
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
    if workdir is not None:
        _require_a_change(pool, args.task, model, cfg, before, started, run, workdir, sig_before,
                          {"exit": code, "tokens": tokens})
    _succeeded(pool, args.task, model, before, started, report, {"exit": code, "tokens": tokens})


# --- CLI ---------------------------------------------------------------------------------------


def build_parser():
    p = argparse.ArgumentParser(prog="delegate", description=__doc__.split("\n\n")[0])
    p.add_argument("--version", action="version", version="%(prog)s " + plugin_version())
    sub = p.add_subparsers(dest="worker", required=True)

    c = sub.add_parser("codex", help="run a job on Codex")
    csub = c.add_subparsers(dest="task", required=True)
    allow_help = ("a skill's code folder, .agents/skills/<name>/scripts (or src, lib, bin, tests), that "
                  "the worker may edit; Markdown there stays closed; repeat for more")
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
    ar.add_argument("files", nargs="*", help="the brief and any file to inline (a diff, the files it touches)")
    ar.add_argument("--base", help="inline the diff of --dir against its merge base with this ref")
    ar.add_argument("--dir", default=".")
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
