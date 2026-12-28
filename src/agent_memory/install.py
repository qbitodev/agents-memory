"""Idempotent installer that wires Agent Memory into coding-agent configurations.

Every agent stores MCP servers and lifecycle hooks in its own file and its own
shape. This module owns a registry of those shapes plus the writers that merge
the Agent Memory entry into them without disturbing unrelated configuration.

Design rules:

* **Idempotent.** Re-running the installer replaces only the Agent Memory
  entries; unrelated MCP servers and hooks are preserved byte-for-byte.
* **Backed up.** Every file is copied to ``<name>.agent-memory.bak`` before the
  first write, so a bad merge is always recoverable.
* **Absolute paths.** MCP servers are launched by the agent, not by a shell the
  user configured, so the entry points at an absolute executable path instead of
  relying on ``PATH``.
* **Never pins a project scope.** ``AGENT_MEMORY_PROJECT_DIR`` is left unset so
  each agent resolves the project scope from its own working directory.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_memory._fsio import write_text_lf
from agent_memory.steering import (
    RulesResult,
    inspect_rules,
    install_rules,
    rules_caveats,
    uninstall_rules,
)

MCP_SERVER_NAME = "agent-memory"
MANAGED_BEGIN = "# >>> agent-memory managed >>>"
MANAGED_END = "# <<< agent-memory managed <<<"

HOOK_EVENTS = ("session-start", "stop")
#: Agent configuration event name -> CLI hook event name.
AGENT_HOOK_EVENTS = {"SessionStart": "session-start", "Stop": "stop"}
HOOK_TIMEOUT_SECONDS = 20
#: The exact hook command shape ``install_agent`` writes, whatever the CLI path.
_INSTALLED_HOOK_COMMAND = re.compile(
    r'(?:"[^"]*"|\'[^\']*\'|\S+) hook (?:session-start|stop(?: --async-consolidation)?)'
)

MCP_DESCRIPTION = (
    "Agent Memory - local-first cross-agent memory (Markdown source of truth + "
    "SQLite/FTS5 index). Search, recall and store memories shared by every agent."
)


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class AgentSpec:
    """Where and how one agent stores its MCP servers and lifecycle hooks."""

    agent: str
    label: str
    detect: tuple[Path, ...]
    mcp_path: Path | None = None
    mcp_format: str = "json"
    mcp_style: str = "standard"
    mcp_key: str = "mcpServers"
    hooks_path: Path | None = None
    hooks_format: str = "json"
    hooks_style: str = "flat"
    hooks_key: str = "hooks"
    notes: str = ""
    rules_path: Path | None = None


@dataclass
class InstallReport:
    """What the installer did for one agent."""

    agent: str
    label: str
    detected: bool = False
    mcp_path: str | None = None
    mcp_written: bool = False
    hooks_path: str | None = None
    hooks_written: bool = False
    skipped: str | None = None
    notes: str = ""
    changes: list[str] = field(default_factory=list)
    rules_path: str | None = None
    rules_status: str | None = None
    rules_written: bool = False
    rules_backup: str | None = None
    rules_caveats: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "label": self.label,
            "detected": self.detected,
            "mcp_path": self.mcp_path,
            "mcp_written": self.mcp_written,
            "hooks_path": self.hooks_path,
            "hooks_written": self.hooks_written,
            "skipped": self.skipped,
            "notes": self.notes,
            "changes": list(self.changes),
            "rules_path": self.rules_path,
            "rules_status": self.rules_status,
            "rules_written": self.rules_written,
            "rules_backup": self.rules_backup,
            "rules_caveats": list(self.rules_caveats),
        }


def _devin_dir(home: Path) -> Path:
    """Devin keeps its user config in %APPDATA%/devin on Windows, ~/.config/devin elsewhere.

    An explicitly overridden ``home`` (tests, portable installs) keeps the layout
    relative to that home so the installer never writes outside it.
    """
    if home != Path.home().resolve():
        return home / ".config" / "devin"
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata and Path(appdata).resolve().is_relative_to(home.resolve()):
            return Path(appdata) / "devin"
    return home / ".config" / "devin"


def agent_specs(home: Path | None = None) -> list[AgentSpec]:
    """Return the registry of supported agents with paths resolved against ``home``."""
    base = Path(home) if home is not None else Path.home()
    devin = _devin_dir(base)
    return [
        AgentSpec(
            agent="claude-code",
            label="Claude Code",
            detect=(base / ".claude", base / ".claude.json"),
            mcp_path=base / ".claude.json",
            mcp_style="standard",
            hooks_path=base / ".claude" / "settings.json",
            hooks_style="claude",
            notes="User-level MCP servers live in ~/.claude.json.",
            rules_path=base / ".claude" / "CLAUDE.md",
        ),
        AgentSpec(
            agent="codex",
            label="OpenAI Codex",
            detect=(base / ".codex",),
            mcp_path=base / ".codex" / "config.toml",
            mcp_format="toml",
            mcp_style="codex",
            mcp_key="mcp_servers",
            hooks_path=base / ".codex" / "hooks.json",
            hooks_style="flat",
            notes="Codex hooks may ask for trust approval the first time they run.",
            rules_path=base / ".codex" / "AGENTS.md",
        ),
        AgentSpec(
            agent="droid",
            label="Factory Droid",
            detect=(base / ".factory",),
            mcp_path=base / ".factory" / "mcp.json",
            hooks_path=base / ".factory" / "settings.json",
            hooks_style="flat",
            rules_path=base / ".factory" / "AGENTS.md",
        ),
        AgentSpec(
            agent="kimi",
            label="Kimi CLI",
            detect=(base / ".kimi-code",),
            mcp_path=base / ".kimi-code" / "mcp.json",
            hooks_path=base / ".kimi-code" / "config.toml",
            hooks_format="toml",
            hooks_style="kimi",
            rules_path=base / ".kimi-code" / "AGENTS.md",
        ),
        AgentSpec(
            agent="minimax",
            label="MiniMax Code / Mavis",
            detect=(base / ".minimax", base / ".minimax-code"),
            mcp_path=base / ".minimax" / "mcp.json",
            mcp_style="minimax",
            notes="No hook surface; the MCP server provides search/recall/add.",
            rules_path=base / ".minimax" / "AGENTS.md",
        ),
        AgentSpec(
            agent="devin",
            label="Devin",
            detect=(devin,),
            mcp_path=devin / "mcp_config.json",
            mcp_style="devin",
            hooks_path=devin / "config.json",
            hooks_style="flat",
            rules_path=devin / "AGENTS.md",
        ),
        AgentSpec(
            agent="omp",
            label="OMP (Tern omp)",
            detect=(base / ".omp",),
            mcp_path=base / ".omp" / "agent" / "mcp.json",
            mcp_style="omp",
            notes="OMP has no hook surface; it loads user MCP servers from ~/.omp/agent/mcp.json.",
            rules_path=base / ".omp" / "agent" / "AGENTS.md",
        ),
        AgentSpec(
            agent="opencode",
            label="OpenCode",
            detect=(base / ".config" / "opencode",),
            mcp_path=base / ".config" / "opencode" / "opencode.json",
            mcp_style="opencode",
            mcp_key="mcp",
            hooks_path=base / ".config" / "opencode" / "opencode.json",
            hooks_style="flat",
            rules_path=base / ".config" / "opencode" / "AGENTS.md",
        ),
        AgentSpec(
            agent="amp",
            label="Amp",
            detect=(base / ".config" / "amp" / "settings.json",),
            mcp_path=base / ".config" / "amp" / "settings.json",
            mcp_style="amp",
            mcp_key="amp.mcpServers",
            hooks_path=base / ".config" / "amp" / "settings.json",
            hooks_style="amp",
            hooks_key="amp.hooks",
            rules_path=base / ".config" / "amp" / "AGENTS.md",
        ),
        AgentSpec(
            agent="zcode",
            label="ZCode",
            detect=(base / ".zcode",),
            notes=(
                "ZCode exposes MCP servers only through plugin packages "
                "(a plugin's .mcp.json), so there is no user-level file to write."
            ),
        ),
    ]


# --------------------------------------------------------------------------- #
# Executable resolution
# --------------------------------------------------------------------------- #


def _script_name(stem: str) -> str:
    return f"{stem}.exe" if os.name == "nt" else stem


def resolve_executable(stem: str, explicit: str | None = None) -> str:
    """Resolve a console script to an absolute path, falling back to ``PATH`` lookup."""
    if explicit:
        return explicit.replace("\\", "/")
    exe_dir = Path(sys.executable).parent
    for candidate in (f"{stem}.exe", stem, f"{stem}.cmd"):
        path = exe_dir / candidate
        if path.exists():
            return str(path).replace("\\", "/")
    found = shutil.which(stem)
    if found:
        return found.replace("\\", "/")
    return _script_name(stem)


def quote_command(command: str, *, windows: bool | None = None) -> str:
    """Quote one executable path for the shell that will run it.

    POSIX shells want ``shlex`` quoting; cmd.exe and PowerShell treat single
    quotes as literal characters, so a path with a space
    (``C:/Users/Ada Lovelace/.venv/Scripts/memory.exe``) would not run at all.
    Windows gets double quotes, which cmd.exe, PowerShell and Git Bash all
    accept.
    """
    if windows is None:
        windows = os.name == "nt"
    if windows:
        return f'"{command}"'
    return shlex.quote(command)


# --------------------------------------------------------------------------- #
# File helpers
# --------------------------------------------------------------------------- #


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8-sig")
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _backup(path: Path, dry_run: bool = False) -> Path | None:
    if dry_run or not path.is_file():
        return None
    backup = path.with_name(path.name + ".agent-memory.bak")
    shutil.copy2(path, backup)
    return backup


def _write_json(path: Path, data: dict[str, Any], dry_run: bool) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_lf(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _read_text(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8-sig")


def _replace_managed_block(text: str, block: str) -> str:
    """Replace an existing managed block, or append the block at the end of the file."""
    if MANAGED_BEGIN in text and MANAGED_END in text:
        start = text.index(MANAGED_BEGIN)
        end = text.index(MANAGED_END, start) + len(MANAGED_END)
        return text[:start] + block + text[end:]
    separator = "" if text.endswith("\n") or not text else "\n"
    return f"{text}{separator}{block}\n"


def _remove_managed_block(text: str) -> str:
    """Remove the Agent Memory managed block, collapsing the blank line it leaves."""
    if MANAGED_BEGIN not in text or MANAGED_END not in text:
        return text
    start = text.index(MANAGED_BEGIN)
    end = text.index(MANAGED_END, start) + len(MANAGED_END)
    updated = text[:start] + text[end:]
    if not updated.strip():
        return ""
    return updated.rstrip("\n") + "\n"


# --------------------------------------------------------------------------- #
# MCP entry writers
# --------------------------------------------------------------------------- #


def build_mcp_entry(
    style: str, command: str, env: dict[str, str], args: list[str] | None = None
) -> dict[str, Any]:
    """Build the MCP server entry for one agent's configuration dialect."""
    argv = list(args or [])
    if style == "opencode":
        return {"type": "local", "command": [command, *argv], "enabled": True, "env": env}
    if style == "minimax":
        return {
            "type": "stdio",
            "enabled": True,
            "configured": True,
            "builtin": False,
            "description": MCP_DESCRIPTION,
            "command": command,
            "args": argv,
            "env": env,
        }
    if style == "devin":
        return {"command": command, "transport": "stdio"}
    if style == "omp":
        return {"type": "stdio", "command": command, "args": argv, "env": env}
    if style == "amp":
        return {"command": command, "args": argv, "env": env}
    return {"command": command, "args": argv, "env": env}


def _toml_escape(value: str) -> str:
    # JSON basic strings use the same escapes needed by TOML basic strings.
    # Keep Windows path separators intact instead of silently rewriting them.
    return json.dumps(value, ensure_ascii=False)[1:-1]


def build_codex_toml_block(command: str, env: dict[str, str]) -> str:
    """Render the Codex ``[mcp_servers.agent-memory]`` managed block."""
    lines = [
        MANAGED_BEGIN,
        "[mcp_servers.agent-memory]",
        f'command = "{_toml_escape(command)}"',
        "args = []",
    ]
    if env:
        lines.append("")
        lines.append("[mcp_servers.agent-memory.env]")
        for key, value in env.items():
            lines.append(f'{key} = "{_toml_escape(value)}"')
    lines.append(MANAGED_END)
    return "\n".join(lines)


def _write_mcp_json(path: Path, key: str, entry: dict[str, Any], dry_run: bool) -> bool:
    data = _load_json(path)
    servers = data.get(key)
    if not isinstance(servers, dict):
        servers = {}
    if servers.get(MCP_SERVER_NAME) == entry:
        return False
    servers[MCP_SERVER_NAME] = entry
    data[key] = servers
    _backup(path, dry_run)
    _write_json(path, data, dry_run)
    return True


# --------------------------------------------------------------------------- #
# Hook writers
# --------------------------------------------------------------------------- #


def _is_agent_memory_hook(command: str) -> bool:
    """True when a hook command belongs to Agent Memory (so it can be replaced).

    Matches the exact command ``install_agent`` writes, so hooks installed with a
    custom ``--cli-command`` path are recognized too, plus any hook command that
    names ``memory`` and runs one of its hook events.
    """
    if _INSTALLED_HOOK_COMMAND.fullmatch(command.strip()):
        return True
    lowered = command.lower()
    if "memory" not in lowered:
        return False
    return any(f"hook {event}" in lowered for event in HOOK_EVENTS)


def _hook_entries(commands: dict[str, str], style: str) -> dict[str, list[dict[str, Any]]]:
    """Build the ``hooks`` block for one agent's dialect."""
    blocks: dict[str, list[dict[str, Any]]] = {}
    for event, command in commands.items():
        hook = {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_SECONDS}
        if style == "claude":
            blocks[event] = [{"matcher": "", "hooks": [hook]}]
        else:
            blocks[event] = [{"hooks": [hook]}]
    return blocks


def _strip_agent_memory_hooks(blocks: Any) -> Any:
    """Remove previously installed Agent Memory hook entries from a hooks mapping."""
    if not isinstance(blocks, dict):
        return blocks
    cleaned: dict[str, Any] = {}
    for event, entries in blocks.items():
        if not isinstance(entries, list):
            cleaned[event] = entries
            continue
        kept = []
        for entry in entries:
            inner = entry.get("hooks") if isinstance(entry, dict) else None
            if isinstance(inner, list):
                inner = [h for h in inner if not _is_agent_memory_hook(str(h.get("command", "")))]
                if not inner:
                    continue
                entry = {**entry, "hooks": inner}
            kept.append(entry)
        if kept:
            cleaned[event] = kept
    return cleaned


def _write_hooks_json(
    path: Path, commands: dict[str, str], style: str, dry_run: bool, key: str = "hooks"
) -> bool:
    data = _load_json(path)
    original = data.get(key)
    existing = _strip_agent_memory_hooks(original)
    if not isinstance(existing, dict):
        existing = {}
    for event, entries in _hook_entries(commands, style).items():
        # Append to the event's list so hooks the user already configured survive.
        current = existing.get(event)
        current = current if isinstance(current, list) else []
        existing[event] = [*current, *entries]
    if existing == original:
        return False
    data[key] = existing
    _backup(path, dry_run)
    _write_json(path, data, dry_run)
    return True


def _write_hooks_toml(path: Path, commands: dict[str, str], dry_run: bool) -> bool:
    """Append Kimi-style ``[[hooks]]`` entries, replacing any previous Agent Memory ones."""
    text = _read_text(path)
    blocks: list[str] = []
    for event, command in commands.items():
        blocks.append(
            "\n".join(
                [
                    "[[hooks]]",
                    f'event = "{event}"',
                    f'command = "{_toml_escape(command)}"',
                    f"timeout = {HOOK_TIMEOUT_SECONDS}",
                ]
            )
        )
    new_block = "\n\n".join([MANAGED_BEGIN, *blocks, MANAGED_END])
    updated = _replace_managed_block(text, new_block)
    if updated == text:
        return False
    _backup(path, dry_run)
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_lf(path, updated)
    return True


# --------------------------------------------------------------------------- #
# Installer
# --------------------------------------------------------------------------- #


def _apply_rules_result(report: InstallReport, spec: AgentSpec, result: RulesResult) -> None:
    """Copy a rules outcome onto an install/uninstall report."""
    report.rules_path = result.path
    report.rules_status = result.status
    report.rules_written = result.changed
    report.rules_backup = result.backup
    report.rules_caveats = rules_caveats(spec.agent, Path(result.path))
    if result.changed:
        verb = "rules removed" if result.status in ("removed", "would_remove") else "rules"
        report.changes.append(f"{verb}: {result.path}")


def install_agent(
    spec: AgentSpec,
    *,
    mcp_command: str,
    cli_command: str,
    env: dict[str, str] | None = None,
    write_hooks: bool = True,
    dry_run: bool = False,
    include_missing: bool = False,
    rules: bool = False,
) -> InstallReport:
    """Install the Agent Memory MCP entry and lifecycle hooks for one agent."""
    report = InstallReport(agent=spec.agent, label=spec.label, notes=spec.notes)
    report.detected = any(path.exists() for path in spec.detect)

    if spec.mcp_path is None:
        report.skipped = spec.notes or "no user-level MCP configuration"
        return report

    if not report.detected and not include_missing:
        report.skipped = "agent not detected on this machine"
        return report

    report.mcp_path = str(spec.mcp_path)
    entry = build_mcp_entry(spec.mcp_style, mcp_command, env or {})
    if spec.mcp_format == "toml":
        block = build_codex_toml_block(mcp_command, env or {})
        text = _read_text(spec.mcp_path)
        updated = _replace_managed_block(text, block)
        if updated != text:
            _backup(spec.mcp_path, dry_run)
            if not dry_run:
                spec.mcp_path.parent.mkdir(parents=True, exist_ok=True)
                write_text_lf(spec.mcp_path, updated)
            report.mcp_written = True
            report.changes.append(f"mcp: {spec.mcp_path}")
    else:
        if _write_mcp_json(spec.mcp_path, spec.mcp_key, entry, dry_run):
            report.mcp_written = True
            report.changes.append(f"mcp: {spec.mcp_path}")

    if write_hooks and spec.hooks_path is not None:
        report.hooks_path = str(spec.hooks_path)
        commands = {
            agent_event: (
                f"{quote_command(cli_command)} hook {cli_event} --async-consolidation"
                if cli_event == "stop"
                else f"{quote_command(cli_command)} hook {cli_event}"
            )
            for agent_event, cli_event in AGENT_HOOK_EVENTS.items()
        }
        if spec.hooks_format == "toml":
            written = _write_hooks_toml(spec.hooks_path, commands, dry_run)
        else:
            written = _write_hooks_json(
                spec.hooks_path, commands, spec.hooks_style, dry_run, key=spec.hooks_key
            )
        if written:
            report.hooks_written = True
            report.changes.append(f"hooks: {spec.hooks_path}")

    if rules and spec.rules_path is not None:
        _apply_rules_result(report, spec, install_rules(spec.rules_path, dry_run=dry_run))

    return report


def install_all(
    *,
    home: Path | None = None,
    mcp_command: str | None = None,
    cli_command: str | None = None,
    env: dict[str, str] | None = None,
    agents: list[str] | None = None,
    write_hooks: bool = True,
    dry_run: bool = False,
    include_missing: bool = False,
    rules: bool = False,
) -> list[InstallReport]:
    """Install Agent Memory into every detected agent configuration."""
    base = Path(home) if home is not None else Path.home()
    server = resolve_executable("agent-memory-mcp", mcp_command)
    cli = resolve_executable("memory", cli_command)
    selected = {a.strip().lower() for a in agents} if agents else None

    reports: list[InstallReport] = []
    for spec in agent_specs(base):
        if selected and spec.agent not in selected:
            continue
        reports.append(
            install_agent(
                spec,
                mcp_command=server,
                cli_command=cli,
                env=env or {},
                write_hooks=write_hooks,
                dry_run=dry_run,
                include_missing=include_missing,
                rules=rules,
            )
        )
    return reports


# --------------------------------------------------------------------------- #
# Status check and uninstall
# --------------------------------------------------------------------------- #


def _has_agent_memory_hooks(blocks: Any) -> bool:
    """True when a hooks mapping still contains an Agent Memory hook entry."""
    if not isinstance(blocks, dict):
        return False
    for entries in blocks.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            inner = entry.get("hooks") if isinstance(entry, dict) else None
            if isinstance(inner, list) and any(
                _is_agent_memory_hook(str(h.get("command", "")))
                for h in inner
                if isinstance(h, dict)
            ):
                return True
    return False


def _attach_rules_status(report: dict[str, Any], spec: AgentSpec) -> None:
    """Add managed-rules status and loader caveats to a read-only report."""
    if spec.rules_path is None:
        report["rules_path"] = None
        report["rules"] = "unsupported"
        report["rules_caveats"] = []
        return
    inspection = inspect_rules(spec.rules_path)
    report["rules_path"] = str(spec.rules_path)
    report["rules"] = inspection.status
    report["rules_caveats"] = rules_caveats(spec.agent, spec.rules_path)


def check_agent(
    spec: AgentSpec, *, include_missing: bool = False, rules: bool = False
) -> dict[str, Any]:
    """Report Agent Memory install status for one agent without writing anything.

    Per surface the status is ``installed``, ``missing``, or ``broken`` (the
    registered MCP command path no longer exists on disk). The overall
    ``status`` is ``installed``, ``partial`` (MCP ok, hooks missing),
    ``missing``, ``broken``, ``not_detected``, or ``unsupported``. When
    ``rules`` is requested, ``rules`` reports ``present``, ``absent``,
    ``conflict``, ``invalid`` or ``unsupported``.
    """
    report: dict[str, Any] = {
        "agent": spec.agent,
        "label": spec.label,
        "detected": any(path.exists() for path in spec.detect),
        "mcp_path": str(spec.mcp_path) if spec.mcp_path else None,
        "hooks_path": str(spec.hooks_path) if spec.hooks_path else None,
        "notes": spec.notes,
    }
    if rules:
        _attach_rules_status(report, spec)
    if spec.mcp_path is None:
        report["status"] = "unsupported"
        return report
    if not report["detected"] and not include_missing:
        report["status"] = "not_detected"
        return report

    command: str | None = None
    if spec.mcp_format == "toml":
        mcp_present = MANAGED_BEGIN in _read_text(spec.mcp_path)
    else:
        servers = _load_json(spec.mcp_path).get(spec.mcp_key)
        entry = servers.get(MCP_SERVER_NAME) if isinstance(servers, dict) else None
        mcp_present = entry is not None
        if isinstance(entry, dict):
            raw = entry.get("command")
            if isinstance(raw, list) and raw:
                command = str(raw[0])
            elif isinstance(raw, str):
                command = raw
    mcp_status = "installed" if mcp_present else "missing"
    if command and not Path(command).exists():
        mcp_status = "broken"

    hooks_status: str | None = None
    if spec.hooks_path is not None:
        if spec.hooks_format == "toml":
            hooks_present = MANAGED_BEGIN in _read_text(spec.hooks_path)
        else:
            hooks_present = _has_agent_memory_hooks(_load_json(spec.hooks_path).get(spec.hooks_key))
        hooks_status = "installed" if hooks_present else "missing"

    if mcp_status != "installed":
        status = mcp_status
    elif hooks_status == "missing":
        status = "partial"
    else:
        status = "installed"
    report.update({"mcp": mcp_status, "mcp_command": command, "hooks": hooks_status})
    report["status"] = status
    return report


def check_all(
    *,
    home: Path | None = None,
    agents: list[str] | None = None,
    include_missing: bool = False,
    rules: bool = False,
) -> list[dict[str, Any]]:
    """Report Agent Memory install status across agents without writing anything."""
    base = Path(home) if home is not None else Path.home()
    selected = {a.strip().lower() for a in agents} if agents else None
    return [
        check_agent(spec, include_missing=include_missing, rules=rules)
        for spec in agent_specs(base)
        if selected is None or spec.agent in selected
    ]


def uninstall_agent(
    spec: AgentSpec,
    *,
    write_hooks: bool = True,
    dry_run: bool = False,
    include_missing: bool = False,
    rules: bool = False,
) -> InstallReport:
    """Remove the Agent Memory MCP entry and hooks for one agent, preserving the rest."""
    report = InstallReport(agent=spec.agent, label=spec.label, notes=spec.notes)
    report.detected = any(path.exists() for path in spec.detect)

    if spec.mcp_path is None:
        report.skipped = spec.notes or "no user-level MCP configuration"
        return report
    if not report.detected and not include_missing:
        report.skipped = "agent not detected on this machine"
        return report

    report.mcp_path = str(spec.mcp_path)
    if spec.mcp_format == "toml":
        text = _read_text(spec.mcp_path)
        updated = _remove_managed_block(text)
        if updated != text:
            _backup(spec.mcp_path, dry_run)
            if not dry_run:
                write_text_lf(spec.mcp_path, updated)
            report.mcp_written = True
            report.changes.append(f"mcp removed: {spec.mcp_path}")
    else:
        data = _load_json(spec.mcp_path)
        servers = data.get(spec.mcp_key)
        if isinstance(servers, dict) and MCP_SERVER_NAME in servers:
            del servers[MCP_SERVER_NAME]
            data[spec.mcp_key] = servers
            _backup(spec.mcp_path, dry_run)
            _write_json(spec.mcp_path, data, dry_run)
            report.mcp_written = True
            report.changes.append(f"mcp removed: {spec.mcp_path}")

    if write_hooks and spec.hooks_path is not None:
        report.hooks_path = str(spec.hooks_path)
        if spec.hooks_format == "toml":
            text = _read_text(spec.hooks_path)
            updated = _remove_managed_block(text)
            if updated != text:
                _backup(spec.hooks_path, dry_run)
                if not dry_run:
                    write_text_lf(spec.hooks_path, updated)
                report.hooks_written = True
                report.changes.append(f"hooks removed: {spec.hooks_path}")
        else:
            data = _load_json(spec.hooks_path)
            original = data.get(spec.hooks_key)
            cleaned = _strip_agent_memory_hooks(original)
            if cleaned != original:
                data[spec.hooks_key] = cleaned
                _backup(spec.hooks_path, dry_run)
                _write_json(spec.hooks_path, data, dry_run)
                report.hooks_written = True
                report.changes.append(f"hooks removed: {spec.hooks_path}")

    if rules and spec.rules_path is not None:
        _apply_rules_result(report, spec, uninstall_rules(spec.rules_path, dry_run=dry_run))

    return report


def uninstall_all(
    *,
    home: Path | None = None,
    agents: list[str] | None = None,
    write_hooks: bool = True,
    dry_run: bool = False,
    include_missing: bool = False,
    rules: bool = False,
) -> list[InstallReport]:
    """Remove Agent Memory entries from every detected agent configuration."""
    base = Path(home) if home is not None else Path.home()
    selected = {a.strip().lower() for a in agents} if agents else None
    return [
        uninstall_agent(
            spec,
            write_hooks=write_hooks,
            dry_run=dry_run,
            include_missing=include_missing,
            rules=rules,
        )
        for spec in agent_specs(base)
        if selected is None or spec.agent in selected
    ]
