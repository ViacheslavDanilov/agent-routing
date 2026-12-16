# Agent routing kit

A small, project-agnostic template for routing work across Claude models. A Claude Code
session in any project reads it and adapts it into that project's own `.claude/` setup.

The kit gives you:

- A role table (in `ROUTING.md`): which model and effort handles which kind of work.
- Agent templates (planner, crafter, reviewer, runner) with the model and effort pinned.
- A hand-off protocol (`BRIEF.md` and `STATUS.md`) so a quota limit or an account switch loses
  nothing.
- Instructions written for an agent that adapts all of this to a new project.
- A plugin, `quota-routing`, that reads the live quota of the Claude, Codex and Antigravity plans,
  tells the session which worker to use now, and runs Codex or Antigravity jobs headless.

Work is routed by what it is, never by a guess at how hard it is. The role table, the rules and
the working model (one session, one task) are in `ROUTING.md`.

## Adopt it in a new project

Clone the kit anywhere, then start a new session in the project and send the path to `ADOPT.md`:

```bash
gh repo clone ViacheslavDanilov/agent-routing <kit-dir>
```

```text
Read <kit-dir>/ADOPT.md and adapt the routing to this project
```

The agent inspects the project, shows an adapted table, and waits for your confirmation before it
writes anything. It never changes your global settings.

## Install the plugin once

The `quota-routing` plugin is installed once in your Claude Code profile and then works in every
repository, with or without the kit:

```text
/plugin marketplace add ViacheslavDanilov/agent-routing
/plugin install quota-routing@agent-routing
```

Do not enable it in a project's `.claude/settings.json`: in a shared repository its hook would
run for every collaborator. The statusline step is in `plugins/quota-routing/README.md`.

## Flow

![How one task moves through the routing kit](docs/diagrams/flow.png)

The orchestrator writes the brief, builds, and has the runner check. A reviewer in a fresh
context reviews, fixes loop back to the review until no must-fix is open, and the merge ends the
task with `BRIEF.md` and `STATUS.md` deleted. A planner runs first only for a structural change,
and a crafter only for taste work. A small edit skips all of it: the orchestrator edits and
commits, with no brief and no hand-off. The HTML source is `docs/diagrams/flow.html`.

## Files

| Path                               | Purpose                                                           |
| ---------------------------------- | ----------------------------------------------------------------- |
| `ADOPT.md`                         | Steps for an agent adapting the kit to a project                  |
| `ROUTING.md`                       | Principles, role table, rules, hand-off files, task cleanup       |
| `templates/settings.json`          | Project `model` and `effortLevel`                                 |
| `templates/BRIEF.md`               | Skeleton the orchestrator fills once per task, then deletes       |
| `templates/STATUS.md`              | Skeleton updated after every step, then deleted with the brief    |
| `templates/agents/*.md`            | Planner, crafter, reviewer and runner with placeholders           |
| `GITHUB-SETTINGS.md`               | GitHub repository standard (merging, protection, Actions, labels) |
| `scripts/apply-github-standard.sh` | Applies that standard to one repository                           |
| `plugins/quota-routing/`           | Quota-aware routing plugin; see its `README.md`                   |
| `.claude-plugin/marketplace.json`  | Lets Claude Code install the plugin from this repository          |

## Worked example

A project-specific instance of this kit lives in the `ViacheslavDanilov/vdanilov` repository
(a Next.js portfolio site):

- `.agents/skills/shared/site-conventions.md`, sections "Model routing" and "Brief and status"
- `.agents/agents/site-planner.md`, `site-crafter.md`, `site-reviewer.md`, `site-runner.md`
- `.claude/settings.json`

`.claude/skills` and `.claude/agents` are symlinks into `.agents/`.

## Keeping the kit and the copies in sync

- The kit is the template. Each project owns its adapted copy and may change it freely.
- A project never reads the kit at run time. The copy must stand alone.
- When you find an improvement in a project, bring it back here by hand. Strip the project's names
  and paths first, then update the templates and `ROUTING.md`.
- When the kit improves, existing projects do not change on their own. Ask a session to compare the
  project copy with the kit and propose the differences.
