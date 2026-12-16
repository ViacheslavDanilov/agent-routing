# quota-routing

A Claude Code plugin that routes work by the live quota of three subscriptions: Claude (the
session itself), Codex (ChatGPT plan) and Antigravity (Google plan, with a Gemini pool and a
separate Claude pool). It keeps the orchestrator alive when the Claude plan runs hot, and spends
the other plans when they have headroom.

It has three parts:

- **`agent-quota`** reads each plan's own usage report and turns it into a state per pool:
  `surplus`, `normal`, `economy`, `critical`, `exhausted` or `unavailable`.
- **A hook** puts the state and the route for each kind of work into the session when it starts,
  and again only when a state changes.
- **`delegate`** runs one job on Codex or Antigravity, headless, with limits enforced by the CLI.
  Exit 3 means "not available now, take the fallback".

The routing table in each project still decides the roles. The plugin only moves the model
column, by the rules in `skills/quota-routing/SKILL.md`.

Two flowcharts show the algorithm: [how the hint is made](https://github.com/ViacheslavDanilov/agent-routing/blob/main/docs/diagrams/quota-route.png)
and [what one `delegate` run does](https://github.com/ViacheslavDanilov/agent-routing/blob/main/docs/diagrams/quota-delegate.png).
Their HTML sources sit next to the images in `docs/diagrams/`.

## Where the numbers come from

| Pool         | Source                                                         | Costs quota |
| ------------ | -------------------------------------------------------------- | ----------- |
| `claude`     | the statusline's `rate_limits`, saved to a file by the snippet | no          |
| `codex`      | `codex app-server`, JSON-RPC `account/rateLimits/read`         | no          |
| `agy-gemini` | `agy usage --json`, "Gemini Models"                            | no          |
| `agy-claude` | `agy usage --json`, "Claude and GPT models"                    | no          |

Only official CLIs run, with their own logins. No token is read or reused, and no proxy is
involved. A reading that cannot be trusted (signed out, lapsed plan, format change, timeout) is
`unavailable`, never a guess. So a plan that ends drops out of routing by itself.

Pace is linear: projected weekly use at reset = used / share of the week gone, with that share
floored at 25% so a busy first day is not read as a runaway. 55% used two days into the week
projects to about 190%: `economy`.

## Install

1. Install it once in your Claude Code profile. It then works in every repository:

   ```text
   /plugin marketplace add ViacheslavDanilov/agent-routing
   /plugin install quota-routing@agent-routing
   ```

   Each Claude Code profile has its own plugins, so repeat this in every profile you use.
   `/plugin marketplace update agent-routing` pulls a newer version.

   Do not enable it in a project's `.claude/settings.json`. In a shared repository the hook
   would run for every collaborator, who may have no Codex or Antigravity plan and no
   statusline snippet.

2. Add the Claude snapshot to your statusline script, right after it reads stdin into `$input`
   (needs `jq`). Claude Code gives `rate_limits` only to the statusline:

   ```bash
   # agent-quota: share Claude's rate limits with the quota-routing plugin
   if printf '%s' "$input" | jq -e '.rate_limits.five_hour or .rate_limits.seven_day' >/dev/null 2>&1; then
       aq_dir="${AGENT_QUOTA_HOME:-${XDG_CACHE_HOME:-$HOME/.cache}/agent-quota}"
       mkdir -p "$aq_dir" && printf '%s' "$input" | jq -c '{at: (now | floor), rate_limits}' \
           > "$aq_dir/claude.json.$$" 2>/dev/null && mv -f "$aq_dir/claude.json.$$" "$aq_dir/claude.json"
   fi
   ```

   Without it the `claude` pool reads `unavailable`, and the route falls back to the project
   table as written.

3. Sign in once to each CLI you use: `codex login`, `agy login`. A CLI that is missing or
   signed out is skipped.

Needs Python 3.9 or newer, standard library only.

## Use

```bash
agent-quota status            # numbers per pool
agent-quota plan --refresh    # states and the route now
delegate codex implement BRIEF.md
delegate codex review --base main
delegate agy review BRIEF.md --base main          # or: delegate agy review diff.patch BRIEF.md
```

The session reads the route from the hook's note and follows the skill. You can ask it "what
does the quota say?" at any time.

## What the session sees

The hook defaults to `route` mode. It shows each pool's state, a short reason when available,
and which worker to use for each kind of work. The session gets the recommendation so it can
follow the route without interpreting usage figures. Use `agent-quota status` for the figures.

Set `"hint": "full"` in the config to include window usage, numeric reasons and ledger costs
when available. `AGENT_QUOTA_HINT=route` or `AGENT_QUOTA_HINT=full` overrides the config. Values are case-insensitive; anything else falls back to `route`.
`agent-quota plan` uses the same mode, and `agent-quota plan --full` shows the full note for
a single call.

## Configure

Optional, `~/.config/agent-quota/config.json`; anything left out keeps the default in
`lib/quota_routing/policy.py`:

```json
{
  "hint": "route",
  "disabled": ["codex"],
  "thresholds": { "orchestrator_economy": { "weekly_projected": 90 } },
  "models": { "agy_implement": "gemini-4-neon-xhigh" }
}
```

## What it measured (2026-12-13, small brief: one function and one test)

| Worker                       | Time | Quota used                    |
| ---------------------------- | ---- | ----------------------------- |
| Codex, `gpt-6.1-sol`, medium | 33 s | under 1% of 5h, 0% of week    |
| Gemini 4 Neon high (agy)     | 26 s | about 1% of 5h and of week    |
| Claude Sonnet 5.5 via agy    | 14 s | 9% of 5h, 4% of week: reserve |

Every `delegate` run appends the quota before and after to `~/.cache/agent-quota/ledger.jsonl`.

## State on disk

`~/.cache/agent-quota/` (or `$XDG_CACHE_HOME/agent-quota`, or `$AGENT_QUOTA_HOME`):
`claude.json`, `claude-windows.json` (each Claude window last seen), `readings.json`, `marks.json` (pools parked until reset after a failed run),
`ledger.jsonl`, `sessions/` (what the hook last told each session), `runs/` (reports, kept 7
days), `errors.jsonl` (hook errors; the hook itself never fails a prompt).

## Test

```bash
cd plugins/quota-routing
python3 -I -W error::ResourceWarning -m unittest discover -s tests -v
claude plugin validate .
```

The tests use fake `codex` and `agy` CLIs from `tests/fakes/` and spend no quota.

## Credits

The sensor approach (Codex through `app-server`, `agy usage --json`, fail closed on anything
unexpected) follows [quota-router](https://github.com/yuorme/quota-router) (MIT).
