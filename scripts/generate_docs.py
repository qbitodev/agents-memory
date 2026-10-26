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


def _first_line(text: str | None, fallback: str) -> str:
    for line in (text or "").strip().splitlines():
        if line.strip():
            return line.strip()
    return fallback


def _subparser_action(parser: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _choice_help(action: argparse._SubParsersAction) -> dict[str, str]:
    """Map subcommand name -> help text supplied to ``add_parser(help=...)``."""
    return {choice.dest: (choice.help or "") for choice in getattr(action, "_choices_actions", [])}


def _option_names(parser: argparse.ArgumentParser) -> str:
    """Render the visible option strings of one subcommand, skipping hidden global flags."""
    names: list[str] = []
    for action in parser._actions:
        if (
            action.help is argparse.SUPPRESS
            or isinstance(action, argparse._HelpAction)
            or not action.option_strings
        ):
            continue
        names.append("/".join(action.option_strings))
    return ", ".join(f"`{name}`" for name in names) or "—"


def _subcommand_rows(action: argparse._SubParsersAction, prefix: str) -> list[tuple[str, str, str]]:
    """Flatten one subparser level, keeping nested actions next to their parent."""
    helps = _choice_help(action)
    rows: list[tuple[str, str, str]] = []
    for name, sub in sorted(action.choices.items()):
        label = f"{prefix} {name}".strip()
        desc = _first_line(helps.get(name) or sub.description, sub.format_usage())
        rows.append((label, desc, _option_names(sub)))
        nested = _subparser_action(sub)
        if nested is not None:
            rows.extend(_subcommand_rows(nested, label))
    return rows


def _tool_parameters(tool_obj: object) -> str:
    schema = getattr(tool_obj, "parameters", None) or {}
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    if not properties:
        return "—"
    names = [f"`{name}`*" if name in required else f"`{name}`" for name in sorted(properties)]
    return ", ".join(names)


def render_reference_markdown() -> str:
    parser = build_parser()
    rows: list[tuple[str, str, str]] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            rows.extend(_subcommand_rows(action, "memory"))

    lines: list[str] = [
        "# CLI & MCP Reference (Auto-Generated)",
        "",
        "> Generated automatically by `scripts/generate_docs.py` from `agent_memory.cli` and `agent_memory.mcp_server`.",
        "",
        "## `memory` CLI Subcommands",
        "",
        "Options marked in backticks are the public flags of that subcommand; optional positional",
        "arguments are described in the subcommand help (`memory <command> --help`).",
        "",
        "| Subcommand | Description | Options |",
        "| --- | --- | --- |",
    ]
    for label, desc, options in rows:
        lines.append(f"| `{label}` | {desc} | {options} |")

    lines.extend(
        [
            "",
            "## `agent-memory` MCP Tools",
            "",
            "Parameters marked with `*` are required. Both `agent-memory` and `agent-memory-mcp`",
            "start the same stdio server.",
            "",
            "| Tool Name | Summary | Parameters |",
            "| --- | --- | --- |",
        ]
    )
    tool_mgr = getattr(mcp, "_tool_manager", None)
    tools = getattr(tool_mgr, "_tools", {}) if tool_mgr else {}
    for name in sorted(tools):
        tool_obj = tools[name]
        desc = _first_line(getattr(tool_obj, "description", ""), name)
        lines.append(f"| `{name}` | {desc} | {_tool_parameters(tool_obj)} |")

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
