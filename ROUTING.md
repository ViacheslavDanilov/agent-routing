# Routing

How work is split across Claude models. This file is generic. A project keeps its own adapted copy.

## Principles

- Route by what the work is: the kind of work, the file paths it touches, the review pass type.
  Never route by a guess at how hard the work is.
- Two effort levels only. `high` for flow work. `xhigh` where a mistake is expensive or taste
  matters. There is no `low` or `medium`.
- The main session is the orchestrator. It talks to the owner and owns the commits.
- One task per session. A long session re-reads its whole context every turn, and that is the
  biggest quota cost. Finish or hand off the task, then start a new session.
- The routing table is the instruction that sets the Agent tool's `model` and `effort`.

## Roles

| Work                                                                                      | Worker                                            | Model, effort  | Why                                                    |
| ----------------------------------------------------------------------------------------- | ------------------------------------------------- | -------------- | ------------------------------------------------------ |
| Dialog, criteria, brief, status, small edits, commits                                     | the main session (orchestrator)                   | Sonnet, high   | Needs the owner's context and runs all the time        |
| A plan for a structural change: data shape, routing, build or CI config, design tokens    | `planner` agent, read-only                        | Opus, xhigh    | A wrong structure is costly to undo                    |
| Work that depends on taste: visual, copy, UX                                              | `crafter` agent                                   | Sonnet, xhigh  | Taste needs care, and Claude holds the project's voice |
| Code with no taste in it: tests, data, scripts, accessibility, performance, an exact plan | the main session (orchestrator)                   | Sonnet, high   | Has a check that passes or fails                       |
| Review, first pass or delta                                                               | `reviewer` agent                                  | Opus, high     | A context that did not write the code                  |
| Review when the change touches a high-risk path                                           | `reviewer` agent, `effort: xhigh`                 | Opus, xhigh    | A miss on a risky path is expensive                    |
| Review, trivial re-pass or comment-only pass                                              | general-purpose agent, `model: sonnet`            | Sonnet, high   | Little to find, so the cheaper model is enough         |
| Fix loop and QA after review                                                              | general-purpose agent, `model: sonnet`            | Sonnet, high   | Follows concrete findings                              |
| Review lens: bug hunt (`/code-review`), every pass but comment-only, not only risky ones  | general-purpose agent, `model: sonnet`, read-only | Sonnet, xhigh  | A missed bug costs more than the lens                  |
| Merge, once the review passes and CI is green                                             | the step the project assigns (below)              | the step's own | Who merges is project-specific                         |
| Objective audits: accessibility, performance, security scans                              | general-purpose agent, `model: sonnet`, read-only | Sonnet, high   | The result is measurable                               |
| Run check, build and test commands; search; count; summarise long output                  | `runner` agent, read-only                         | Haiku, high    | Cheap, and keeps long output out of the session        |

The owner can override any row: `/model opus` in a session, or a word in chat.

The model column is the default for a `normal` quota state. With the `quota-routing` plugin
enabled, the session moves it by the live quota; see "Quota-aware routing" below.

Who merges is project-specific. The merge happens after the review passes and CI is green, and
the project assigns it to one step. In the worked example the review step merges, never the
orchestrator's own session. Write the project's choice into its copy of this table.

## Rules

- **A small edit stays in the orchestrator.** Handing a one-line change to another model costs
  more than making it. A brief is for larger work, work for another worker, or work that may
  outlive the session.
- **Review runs in a context that did not write the code.** Use a fresh subagent or a new session.
- **Every delegated prompt repeats the limits** in the prompt text: read-only unless the step owns
  the edits, never push, never upgrade tools, never edit the agent docs unless the task is that.
  A skill's own preamble does not know the project's rules.
- **Read-only workers cannot write `STATUS.md`.** The planner, the runner and the read-only
  workers report progress in their reply. The orchestrator records it in `STATUS.md`.
- **Hand-off files.** A worker cannot see the orchestrator's conversation, and a quota limit or
  an account switch can end a session. See "Brief and status" below.

## Quota-aware routing: the `quota-routing` plugin

The table above routes by kind of work, and its model column is the default. The
`quota-routing` plugin in this repository (`plugins/quota-routing/`) moves that column by the
live quota of three plans: Claude (the session), Codex and Antigravity. The roles, the review
rules and the limits stay as the project writes them.

- Each pool gets a state from its plan's own usage report: `surplus`, `normal`, `economy`,
  `critical` (the orchestrator's pool only), `exhausted` or `unavailable`. A hook puts the
  states and the route into the session when it starts, and again when a state changes.
- **The orchestrator comes first.** When the Claude pool reaches `economy`, code with no taste
  in it goes to Codex or Gemini through `delegate`, and the session keeps the dialog, the brief,
  the check, the diff review and the commit. In `critical` the session does only that.
- **Surplus is spent.** A pool well under pace raises effort and review depth instead of
  resetting unused.
- **Taste stays with Claude.** Visual, copy and UX work stays on a Claude model. Antigravity's
  separate Claude pool is a small reserve for it when the main Claude plan is critical.
- **A lapsed plan drops out by itself.** A CLI that is missing, signed out or unreadable makes
  its pool `unavailable`, and the route takes the next option. Nothing in the project changes.
- **Workers never commit.** `delegate` runs Codex in its sandbox (`workspace-write` for an
  implementation, `read-only` for a plan or review; `.git` stays read-only, checked live), and
  Antigravity with no shell, writes allowed only in the working tree, and none to `.git`,
  agent rules, CI or secrets. The orchestrator runs the check, reads the diff and commits.
- **High-risk paths keep their Claude review.** An external review adds to it and never
  replaces it. If the Claude reviewer cannot run, the merge waits.
- **Exit 3 means fall back.** A lens with no option left is recorded as not run, never quietly
  redone by the model family that wrote the code.

The plugin's README has the install steps, the statusline snippet that gives it Claude's
numbers, and what one job cost on each worker. Its skill has the full rules.

Pitfalls the plugin already handles, kept here so a project copy does not find them again:

- In a headless Antigravity run, an action that needs approval ends the run, and it still
  exits 0. An action a deny rule matches is refused and the run goes on. Check the report and
  the diff, not the exit code. Codex can also exit 0 after an error.
- Antigravity's `toolPermission: strict` ignores allow rules. Use it only for a review with
  everything inlined; an implementation needs allow rules for the working tree.
- An allowed shell command can still write (`git log --output=<file>`). Give the Antigravity
  worker no shell at all; the orchestrator runs every command.
- The Antigravity CLI loads `.agents/skills/` on its own and may follow a skill into a denied
  command. `delegate` disables slash commands and the prompt forbids skills.
- Name the model in every call: a CLI's default may sit on another pool.

## Where skills live

Keep the project's skills in `.agents/skills/<name>/SKILL.md`, the folder the Antigravity CLI
reads, and make `.claude/skills` a symlink to `../.agents/skills` for Claude Code. Agents stay
per tool: `.claude/agents/` holds Claude Code's, in its own format. If `.gitignore` excludes
`.claude/*`, re-include the link as `!.claude/skills`, without a trailing slash, since a
pattern with a slash matches only directories.

## Brief and status

When work goes to a worker, or may outlive the session, two files sit at the root of the working
tree. Both are gitignored and never committed. Fill them from `templates/BRIEF.md` and
`templates/STATUS.md`. Both belong to one task.

- **`BRIEF.md`**: the goal; the acceptance criteria the owner confirmed, word for word; what is
  out of scope; the project rules that apply; the files to start from; how to verify, with
  commands and expected output; the limits.
- **`STATUS.md`**: done, with commit shas; in progress; the next step; check results with
  numbers; blockers and questions for the owner.

Lifecycle:

1. The orchestrator writes both when the owner confirms the criteria.
2. `BRIEF.md` is written once. A worker never edits it. A change of scope goes back to the owner,
   who confirms a new brief.
3. `STATUS.md` is updated after every step. A worker with write access updates it. A read-only
   worker reports in its reply, and the orchestrator records it.
4. A new session on the same task, on any account, reads both before anything else and continues.
   It does not rewrite them.
5. A worker in a different worktree, such as the reviewer's own, does not see these gitignored
   files. The caller passes both by absolute path.
6. **Final step: delete both files** when the task ends, as part of "Task cleanup" below. The next
   session then never picks up a finished task.

## Task cleanup

A task ends when its pull request is merged or closed, or when it had no pull request. Then remove
what the task generated and git does not track on purpose.

**Inside the pull request.** Remove the code, text, prompts and files that this change made
obsolete, so the review sees the removal. Remove only what this change made unused, and mention
unrelated dead code instead of deleting it. Never treat research data, provenance, source files or
anything needed to reproduce a result as obsolete. Do not commit scratch output, debug files, logs
or generated artifacts that the repository does not track by rule.

**After the merge, local state only.** Do it after the last review and merge, not before: review
material is needed while the owner is still deciding. Work from the main checkout, not from inside
a worktree you are about to remove.

1. Switch the main checkout to the updated default branch: `git switch <default>` then
   `git pull --ff-only`. Run `git fetch --prune`.
2. Stop the dev servers and background jobs this task started, with the process group, after you
   confirm the PID is yours. Do this before removing the folders they run in.
3. Remove the worktrees this task created: `git worktree remove <path>`. If it refuses because
   of untracked files, look at them and delete the ones that are scratch. Do not use `--force`
   on something you have not looked at.
4. Delete the local branches this task created: `git branch -d <branch>`. A squash merge leaves a
   branch unmerged in git's eyes, so `-d` can refuse. Then check that the pull request is merged
   and that the local tip equals its head:
   `gh pr view <n> --json state,headRefOid`, `git rev-parse <branch>`. Only when both match, use
   `git branch -D <branch>`. A local commit past that head is unpushed work: keep the branch and
   tell the owner.
5. Delete the temporary files this task wrote: the session scratchpad, `/tmp`, stray files in the
   home or project folder, and `BRIEF.md` and `STATUS.md` when they are untracked. Drop stash
   entries this task made. Look at a path before you delete it, and use exact paths.
6. Check that `git status --short`, `git worktree list` and `git branch` show nothing from the
   task, then tell the owner what you removed, what you kept and why.

**A pull request closed without a merge, or no pull request.** Closing is not permission to
discard work. Remove the scratch files and processes, and ask the owner before you delete a branch
or a worktree that holds commits.

**Limits.** Touch only what this task created: another session's worktree, branch, scratchpad,
port, stash or uncommitted change stays. When you are not sure something is yours, list it for
the owner and do not delete it. Keep whatever a repository rule says to keep.

## Working model

One session, one task, one working copy. There are no parallel tasks in the same folder and no
per-task worktrees, because each worktree needs its own dependency install. If `BRIEF.md` for
another unfinished task is present, finish or close that task first. A worktree that a task does
create anyway, such as a reviewer's, is removed by "Task cleanup" above.

- Task sessions start on Sonnet at `high`. The project `settings.json` sets that.
- A process or architecture discussion starts on Opus, chosen explicitly, and stays short.
- Implementation after such a discussion goes to a new Sonnet session. Do not switch models
  mid-session: a switch re-reads the whole context without the cache.

## Claude Code facts this kit relies on

- Project `.claude/settings.json` keys `model` and `effortLevel` override the user's
  `~/.claude/settings.json`.
- Agent frontmatter supports `model` (`sonnet`, `opus`, `haiku`, `fable`, a full model id, or
  `inherit`), `effort` (`low`, `medium`, `high`, `xhigh`, `max`), `tools` and `disallowedTools`.
- The environment variable `CLAUDE_CODE_EFFORT_LEVEL` overrides an agent's `effort`. Unset it
  if an agent seems to run at the wrong level.
- Subagents can invoke skills and spawn subagents, up to three layers deep.

## Why route by kind of work

Routing does not use a difficulty label such as EASY, MEDIUM or HARD.

- Handing a tiny edit to a cheaper model costs more than doing it: the brief, the wait and the
  review of the result outweigh the saving.
- A guessed label misfires. The model that guesses is the one that does not yet know the task.
- The signals used here can be read off the work: what kind of work it is, which paths it touches,
  which review pass it is. They give the same answer every time.
