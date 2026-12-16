---
name: quota-routing
description: Picks the worker for a piece of work from the live quota of the Claude, Codex and Antigravity subscriptions, and runs Codex or Antigravity jobs headless with `delegate`. Use before handing work to a subagent or another model, when a "Quota routing" note appears in context, when the owner asks about quota or limits, or when a `delegate` call exits 3.
---

# Quota routing

The project's routing table says **what kind of work goes to which role**. This skill says
**which model fills that role right now**, from each subscription's own usage report. The
table stays the source of truth for roles, review rules and limits. This skill only moves the
model column, and only within the rules below.

## Read the state

The plugin's hook adds a "Quota routing" note when a session starts and again when a pool's
state changes. The note holds each pool's state and the route for each kind of work, not the
usage figures: the code has already weighed them. Follow the route. Do not work out your own
from percentages, and do not read a missing figure as a reason to spend more. For a fresh view,
run:

```bash
agent-quota plan --refresh     # states and the route for each kind of work
```

`agent-quota status` prints the numbers (used %, pace to reset, reset times). Those are for the
owner. Run it only when the owner asks, and never use it to overrule the route.

Pools: `claude` (the orchestrator's own plan), `codex` (ChatGPT plan), `agy-gemini` and
`agy-claude` (two separate pools of the Antigravity plan; `agy-claude` serves Claude Sonnet and
Opus on Google's quota and is small, so it is a reserve, not a workhorse).

| State         | Meaning                                       | What to do                                          |
| ------------- | --------------------------------------------- | --------------------------------------------------- |
| `surplus`     | well under pace to the weekly reset           | spend it: higher effort, heavier model, more review |
| `normal`      | on pace                                       | the project table as written                        |
| `economy`     | over pace or near a limit                     | move bulk work off this pool                        |
| `critical`    | orchestrator pool close to its limit          | the session only talks, briefs, checks and commits  |
| `exhausted`   | at the limit, or a call just failed on it     | do not use until the reset                          |
| `unavailable` | CLI missing, signed out, plan lapsed, no data | skip it; never guess its numbers                    |

## Rules

1. **Protect the orchestrator.** The session runs on the `claude` pool. When that pool stops,
   the work stops. In `economy` and `critical`, follow the route `agent-quota plan` prints:
   code with no taste in it goes to Codex or Gemini through `delegate`, and the session keeps
   the dialog, the brief, the check, the diff review and the commit.
2. **Spend surplus.** When `claude` is `surplus`, raise effort where the table allows a choice:
   reviewer at `xhigh` on every pass, planner at `xhigh`, Fable for a foundational decision. When
   `codex` or `agy-gemini` is `surplus`, run their review lens on every pass, not only on risky
   ones. Quota that resets unused is lost.
3. **Taste stays with Claude.** Visual, copy and UX work stays on a Claude model: the crafter in
   `normal`, `surplus` and `economy`; in `critical`, Claude Sonnet through Antigravity
   (`delegate agy implement BRIEF.md --model claude-sonnet-5-5-high`) if `agy-claude` is usable,
   otherwise pause it and tell the owner.
4. **A delegated job needs a brief and a check.** Write `BRIEF.md` first: the files, the
   acceptance criteria, the check command and its expected output. After the job, the session
   runs the check itself, reads the whole diff, and commits. A worker never commits or pushes.
5. **Exit 3 means fall back, not retry.** `delegate` exits 3 when the worker is missing, out of
   quota, signed out, or produced nothing; each route lists its options in order. Take the
   next one; if a lens has no option left, record it as not run. If the message says the tree
   has changes from the failed run, look at them and discard or keep them before the next
   worker starts. Never redo a second opinion with the same model family that wrote the code.
   Every failure exits 3, a missing brief or a bad argument exits 2.
6. **High-risk paths keep their Claude review.** An external review adds to the project's
   Claude reviewer on a high-risk path; it never replaces it. If that reviewer cannot run, the
   change waits: hold the merge and tell the owner.
7. **Do not switch the session's model mid-task.** Routing moves work to workers. The session
   itself keeps its model; a different model is a new session with `BRIEF.md` and `STATUS.md`.
8. **Say what you routed.** In `STATUS.md` and the final summary, name the worker each step ran
   on, and any step that fell back.

## delegate

```bash
delegate codex implement BRIEF.md [--dir .] [--effort high]   # edits the tree, never commits
                                    [--allow .agents/skills/x/scripts]  # code under .agents/
delegate codex plan BRIEF.md                                    # read-only plan
delegate codex review --base main                               # read-only bug hunt on the branch
delegate codex review --base <reviewed-sha>                     # delta: only the commits since then
delegate agy implement BRIEF.md [--model gemini-4-neon-high]    # edits --dir only, no shell
delegate agy review BRIEF.md --base main [--dir "$WT"]          # the branch's diff inlined, no tools
delegate agy review diff.patch BRIEF.md [--focus "payments"]    # files inlined, no tools at all
```

- It prints the report path on stdout and the quota the run used on stderr. Read the report.
- Antigravity has no shell: `--base` inlines the diff of `--dir` (that folder only) against its merge base with
  that ref (committed and uncommitted changes to tracked files; untracked files are not in it),
  or give it the diff as a file. Add the brief and any file it should read whole. Never ask it
  to run a check. Version 0.3.2 or later has `--base`.
- An implementation that changes no file exits 3 ("changed no file"): read its report; if the
  brief was already met, take it as done, otherwise use the next option. Only inside git, and
  git's view: a change only to ignored files or inside a nested repository counts as none.
- Antigravity refuses a command, and a write to a protected path (`.git`, `.claude`, `.agents`,
  `.github`, `AGENTS.md`, `.env` and similar), without ending the run; `delegate` warns, and
  the diff and the report show what was skipped. A read or write outside the allowed folders
  needs an approval nobody can give: it ends the run, exit 3.
- After every implementation, on Codex and Antigravity alike, `delegate` checks the files the
  run changed. A protected name at any depth (any case), a path the project protects, or a
  symlink out of the tree fails the run with exit 3 and a list of paths to discard first. The
  worker has already spent quota by then, so name in the brief only what it may change.
- A project protects more paths in `.agents/delegate-protect` (or `.claude/delegate-protect`),
  committed at the repository root: one path per line, relative to that root, whole-line `#`
  comments. Use it for files that encode a rule rather than code, such as a renderer that holds a
  design system. It applies to any `--dir` in that repository (a submodule reads its own list),
  and a `--dir` inside a protected folder is refused. Workers are told, Antigravity is denied them, and a
  run that changes one fails (exit 3) after the check. Codex is not stopped earlier: it can
  delete or rewrite a listed file before the check, and git cannot restore one it ignores
  (fonts, photos). Where the list holds ignored files, implement on Antigravity or in the session. A bad line
  is exit 2 with `file:line`. Version 0.3.0 or later reads it: check `delegate --version`.
- Code that lives in a skill (such as `.agents/skills/<name>/scripts/`) is protected too. When
  the brief is about such code, pass that folder with `--allow .agents/skills/<name>/scripts`
  (`src`, `lib`, `bin` and `tests` also work; repeat for more). Only a skill's code folder
  opens: Markdown inside it, links, `SKILL.md` and everything around it stay closed, and hooks,
  agents, settings, `.git`, `.github` and `.env` never open. Codex gets the folder as its one
  writable root. Antigravity gets denies on everything around it and on the Markdown inside,
  and the check after the run catches anything new.
- Agent instructions are never delegated: a run that changes `SKILL.md`, `AGENTS.md`,
  `CLAUDE.md` or `GEMINI.md` anywhere, or Markdown under `.agents/` or `.claude/`, fails with
  exit 3. Write those in the session.
- Codex's sandbox keeps `.git` read-only and the home folder closed, so it cannot commit. It can
  still write the system temp folder.
- Each run is logged to `~/.cache/agent-quota/ledger.jsonl` with the quota before and after.
  `agent-quota plan --full` shows the median 5h-window cost of one run of each kind, from runs
  that ran alone on their pool (the default note leaves it out). Use it to size a batch before spending a `surplus`: the 5h window fills long
  before the week. Parallel runs on one pool may cost less than the sum.
- `agent-quota clear <pool>` forgets an `exhausted` mark once you know the pool is back.
- `delegate --version` and `agent-quota --version` print the installed version. A session keeps
  the version it started with on its PATH; a newer one needs a new session. A flag the running
  version lacks exits 2: treat that like exit 3.
