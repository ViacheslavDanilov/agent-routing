"""Quota-aware routing across Claude Code, Codex and Antigravity subscriptions."""

import json
from pathlib import Path


def plugin_version():
    """The version in the plugin manifest, so an installed copy can say which it is."""
    try:
        manifest = Path(__file__).resolve().parents[2] / ".claude-plugin" / "plugin.json"
        return str(json.loads(manifest.read_text(encoding="utf-8"))["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"
