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
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MCP_SERVER_NAME = "agent-memory"
MANAGED_BEGIN = "# >>> agent-memory managed >>>"
MANAGED_END = "# <<< agent-memory managed <<<"

HOOK_EVENTS = ("session-start", "stop")
#: Agent configuration event name -> CLI hook event name.
AGENT_HOOK_EVENTS = {"SessionStart": "session-start", "Stop": "stop"}
HOOK_TIMEOUT_SECONDS = 20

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
        if appdata:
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
        ),
        AgentSpec(
            agent="droid",
            label="Factory Droid",
            detect=(base / ".factory",),
            mcp_path=base / ".factory" / "mcp.json",
            hooks_path=base / ".factory" / "settings.json",
            hooks_style="flat",
        ),
        AgentSpec(
            agent="kimi",
            label="Kimi CLI",
            detect=(base / ".kimi-code",),
            mcp_path=base / ".kimi-code" / "mcp.json",
            hooks_path=base / ".kimi-code" / "config.toml",
            hooks_format="toml",
            hooks_style="kimi",
        ),
        AgentSpec(
            agent="minimax",
            label="MiniMax Code / Mavis",
            detect=(base / ".minimax", base / ".minimax-code"),
            mcp_path=base / ".minimax" / "mcp.json",
            mcp_style="minimax",
            notes="No hook surface; the MCP server provides search/recall/add.",
        ),
        AgentSpec(
            agent="devin",
            label="Devin",
            detect=(devin,),
            mcp_path=devin / "mcp_config.json",
            mcp_style="devin",
            hooks_path=devin / "config.json",
            hooks_style="flat",
        ),
        AgentSpec(
            agent="omp",
            label="OMP (Tern omp)",
            detect=(base / ".omp",),
            mcp_path=base / ".omp" / "agent" / "mcp.json",
            mcp_style="omp",
            notes="OMP has no hook surface; it loads user MCP servers from ~/.omp/agent/mcp.json.",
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


def quote_command(command: str) -> str:
    """Quote a command path for use inside a shell hook command."""
    if not command or " " in command:
        return f'"{command}"'
    return command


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
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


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
    return value.replace("\\", "/").replace('"', '\\"')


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
    """True when a hook command belongs to Agent Memory (so it can be replaced)."""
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
        path.write_text(updated, encoding="utf-8")
    return True


# --------------------------------------------------------------------------- #
# Installer
# --------------------------------------------------------------------------- #


def install_agent(
    spec: AgentSpec,
    *,
    mcp_command: str,
    cli_command: str,
    env: dict[str, str] | None = None,
    write_hooks: bool = True,
    dry_run: bool = False,
    include_missing: bool = False,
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
                spec.mcp_path.write_text(updated, encoding="utf-8")
            report.mcp_written = True
            report.changes.append(f"mcp: {spec.mcp_path}")
    else:
        if _write_mcp_json(spec.mcp_path, spec.mcp_key, entry, dry_run):
            report.mcp_written = True
            report.changes.append(f"mcp: {spec.mcp_path}")

    if write_hooks and spec.hooks_path is not None:
        report.hooks_path = str(spec.hooks_path)
        commands = {
            agent_event: f"{quote_command(cli_command)} hook {cli_event}"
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
            )
        )
    return reports
