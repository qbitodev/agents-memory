#!/usr/bin/env python3
"""Automated CLI & MCP reference documentation generator from live parser and server schemas."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from agent_memory.cli import build_parser  # noqa: E402
from agent_memory.mcp_server import mcp  # noqa: E402


def render_reference_markdown() -> str:
    parser = build_parser()
    lines: list[str] = [
        "# CLI & MCP Reference (Auto-Generated)",
        "",
        "> Generated automatically by `scripts/generate_docs.py` from `agent_memory.cli` and `agent_memory.mcp_server`.",
        "",
        "## `memory` CLI Subcommands",
        "",
        "| Subcommand | Description |",
        "| --- | --- |",
    ]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in sorted(action.choices.items()):
                desc = (sub.description or sub.format_usage()).strip().splitlines()[0]
                lines.append(f"| `memory {name}` | {desc} |")

    lines.extend(
        [
            "",
            "## `agent-memory` MCP Tools",
            "",
            "| Tool Name | Summary |",
            "| --- | --- |",
        ]
    )
    tool_mgr = getattr(mcp, "_tool_manager", None)
    tools = getattr(tool_mgr, "_tools", {}) if tool_mgr else {}
    for name in sorted(tools):
        tool_obj = tools[name]
        desc = (getattr(tool_obj, "description", "") or "").strip().splitlines()[0]
        lines.append(f"| `{name}` | {desc} |")

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    check_only = "--check" in sys.argv
    target = REPO_ROOT / "docs" / "CLI_AND_MCP_REFERENCE.md"
    rendered = render_reference_markdown()
    if check_only:
        if not target.is_file() or target.read_text(encoding="utf-8") != rendered:
            print(
                "docs/CLI_AND_MCP_REFERENCE.md is out of date; run `python scripts/generate_docs.py`.",
                file=sys.stderr,
            )
            return 1
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
