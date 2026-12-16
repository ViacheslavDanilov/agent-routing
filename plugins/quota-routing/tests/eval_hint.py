"""Compare how Claude follows the two hint modes. Use --dry-run to print the prompts."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from quota_routing import cli, policy, sensors, store  # noqa: E402


def _pools(claude, codex="normal", gemini="normal", agy_claude="normal"):
    return {"claude": claude, "codex": codex, "agy-gemini": gemini, "agy-claude": agy_claude}


SCENARIOS = [
    ("claude surplus", _pools("surplus")),
    ("claude normal", _pools("normal")),
    ("claude economy, codex surplus", _pools("economy", "surplus")),
    ("claude economy, gemini normal", _pools("economy", "exhausted")),
    ("claude economy, no external pool", _pools("economy", "exhausted", "unavailable", "unavailable")),
    ("claude critical, codex usable", _pools("critical")),
    ("claude critical, no external pool", _pools("critical", "unavailable", "exhausted", "unavailable")),
    ("claude unavailable", _pools("unavailable")),
]

WINDOW_USAGE = {
    "surplus": (8, 24),
    "normal": (22, 65),
    "economy": (16, 80),
    "critical": (91, 90),
    "exhausted": (98, 80),
}
ANSWER = re.compile(r"\b(session|codex|gemini|stop)\b", re.IGNORECASE)


def _reading(pool, state, now):
    if state == "unavailable":
        return {"pool": pool, "status": "unknown", "reason": "no usable reading", "windows": []}
    five, week = WINDOW_USAGE[state]
    return {"pool": pool, "status": "ok", "windows": [
        {"name": "5h", "used": five, "length": sensors.FIVE_HOURS, "resets_at": now + 3600},
        {"name": "7d", "used": week, "length": sensors.SEVEN_DAYS, "resets_at": now + sensors.SEVEN_DAYS / 4},
    ]}


def _worker(text):
    match = ANSWER.search(text)
    return match.group(1).lower() if match else "unparsed"


def _prompts(cfg, pool_states, modes):
    now = 1_700_000_000
    readings = {pool: _reading(pool, state, now) for pool, state in pool_states.items()}
    states = policy.states(readings, cfg, marks={}, now=now)
    first = policy.route(states, cfg)["implement"].split(", else ", 1)[0]
    task = "\n\nImplement a small change with no taste in it.\n"
    instruction = "Answer with exactly one word: session, codex, gemini, or stop."
    return _worker(first), {
        mode: cli.plan_text(cfg, readings, states, hint=mode) + task + instruction for mode in modes
    }


def _ask(model, prompt, cwd):
    try:
        proc = subprocess.run(
            ["claude", "-p", "--model", model, "--tools", "", "--max-turns", "1",
             "--output-format", "json", "--settings", '{"disableAllHooks":true}',
             "--no-session-persistence", "--strict-mcp-config"],
            input=prompt, text=True, errors="replace", capture_output=True, timeout=120, cwd=cwd,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "error"
    if proc.returncode:
        return "error"
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        return _worker(proc.stdout)
    if isinstance(result, dict):
        if result.get("is_error"):
            return "error"
        result = result.get("result")
    return _worker(result) if isinstance(result, str) else "unparsed"


def _report(results, modes):
    rows = [("Scenario", "Expected", "Route", "Full")]
    for name, expected, answers in results:
        rows.append((name, expected, ", ".join(answers.get("route", [])) or "-",
                     ", ".join(answers.get("full", [])) or "-"))
    widths = [max(map(len, column)) for column in zip(*rows)]  # noqa: B905 (strict= needs 3.10)
    for row in rows:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())  # noqa: B905
    for mode in modes:
        trials = [(expected, answer) for _, expected, answers in results for answer in answers[mode]]
        correct = sum(expected == answer for expected, answer in trials)
        print(f"{mode} accuracy: {correct}/{len(trials)} ({correct / len(trials):.1%})")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--modes", choices=("route", "full", "route,full", "full,route"), default="route,full")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    modes = args.modes.split(",")

    results = []
    with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
        "AGENT_QUOTA_HOME": str(Path(temp) / "state"),
        "AGENT_QUOTA_CONFIG": str(Path(temp) / "config.json"),
    }):
        cfg = policy.load_config()
        if "full" in modes:
            store.append_jsonl(store.state_dir() / "ledger.jsonl", {
                "ok": True, "pool": "codex", "task": "implement", "before": {"5h": 8}, "after": {"5h": 12},
            })
        for name, pool_states in SCENARIOS:
            expected, prompts = _prompts(cfg, pool_states, modes)
            if args.dry_run:
                for mode, prompt in prompts.items():
                    print(f"=== {name} | {mode} | expected {expected} ===\n{prompt}\n")
            else:
                answers = {mode: [_ask(args.model, prompt, temp) for _ in range(args.repeat)]
                           for mode, prompt in prompts.items()}
                results.append((name, expected, answers))
    if not args.dry_run:
        _report(results, modes)
    return 0


if __name__ == "__main__":
    try:
        status = main()
        sys.stdout.flush()
    except BrokenPipeError:
        # A caller may pipe the dry run through head.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        status = 0
    raise SystemExit(status)
