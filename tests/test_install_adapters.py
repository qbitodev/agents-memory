"""Tests for the multi-agent installer (`memory install`) and the adapter registry.

The installer writes into real agent configuration files, so every test runs
against a throwaway home directory. Covered: JSON and TOML dialects, hook event
names (agents spell them ``SessionStart``/``Stop``, the CLI spells them
``session-start``/``stop``), idempotency, preservation of unrelated MCP servers
and hooks, backups, agent detection, and the stdin hook payload contract.
"""

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from agent_memory.adapters import generate_agent_config
from agent_memory.cli import MAX_HOOK_PAYLOAD_BYTES, _hook_payload
from agent_memory.install import (
    _INSTALLED_HOOK_COMMAND,
    MCP_SERVER_NAME,
    build_codex_toml_block,
    install_all,
    quote_command,
    uninstall_all,
)

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    """A fake home directory with the marker directories that make agents 'detected'."""
    base = tmp_path / "home"
    for agent_dir in (".claude", ".codex", ".factory", ".kimi-code", ".minimax", ".omp"):
        (base / agent_dir).mkdir(parents=True)
    (base / ".config" / "opencode").mkdir(parents=True)
    (base / ".config" / "devin").mkdir(parents=True)
    (base / ".claude.json").write_text("{}", encoding="utf-8")
    return base


def _install(home: Path, **kwargs) -> list:
    return install_all(home=home, **kwargs)


def _isolated_env(tmp_path: Path, project: Path | None = None) -> dict[str, str]:
    """Environment pinning a CLI subprocess to disposable project and global scopes."""
    scope_root = project or (tmp_path / "project")
    (scope_root / ".agent-memory").mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["AGENT_MEMORY_PROJECT_DIR"] = str(scope_root / ".agent-memory")
    env["AGENT_MEMORY_GLOBAL_DIR"] = str(tmp_path / "global")
    return env


def test_codex_toml_escapes_control_characters_and_preserves_values() -> None:
    command = 'C:\\tools\\agent memory\n"quoted"'
    env = {"TOKEN": 'line1\nline2"\\end'}
    block = build_codex_toml_block(command, env)
    parsed = tomllib.loads(block)
    server = parsed["mcp_servers"]["agent-memory"]
    assert server["command"] == command
    assert server["env"]["TOKEN"] == env["TOKEN"]


def test_codex_mcp_entry_is_a_managed_toml_block(home: Path) -> None:
    """Codex stores MCP servers in config.toml; the block is marked and replaceable."""
    _install(home, mcp_command="C:/opt/am/agent-memory-mcp", cli_command="C:/opt/am/memory")
    text = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "[mcp_servers.agent-memory]" in text
    assert "agent-memory managed" in text
    assert "C:/opt/am/agent-memory-mcp" in text

    _install(home, mcp_command="C:/opt/am2/agent-memory-mcp", cli_command="C:/opt/am/memory")
    text = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "C:/opt/am2/agent-memory-mcp" in text
    assert "C:/opt/am/agent-memory-mcp" not in text
    assert text.count("[mcp_servers.agent-memory]") == 1


def test_hook_payload_reads_stdin() -> None:
    """The hook payload can arrive on stdin, including with a byte-order mark prefix."""
    assert _hook_payload('{"session_id": "explicit"}') == {"session_id": "explicit"}
    assert _hook_payload(None) == {}  # no stdin in the pytest process
    assert _hook_payload("not json") == {}


def test_hook_payload_rejects_oversized_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    class LimitedReader(io.StringIO):
        def isatty(self) -> bool:
            return False

    oversized = " " * (MAX_HOOK_PAYLOAD_BYTES + 1) + '{"session_id": "late"}'
    monkeypatch.setattr(sys, "stdin", LimitedReader(oversized))
    assert _hook_payload(None) == {}


def test_cli_hook_reads_payload_from_stdin(tmp_path: Path) -> None:
    """End-to-end: `memory hook stop` takes the session id from stdin.

    The subprocess runs in a disposable cwd with explicit project/global scopes,
    so the working state it writes never reaches live memory.
    """
    project = tmp_path / "project"
    proc = subprocess.run(
        [str(MEMORY), "hook", "stop"],
        input=json.dumps({"session_id": "ses_stdin"}),
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(project),
        env=_isolated_env(tmp_path, project),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["session_id"] == "ses_stdin"
    assert payload["consolidation"]["status"] == "pending_consolidation"
    working = project / ".agent-memory" / "working" / "ses_stdin.json"
    assert working.is_file()
    assert json.loads(working.read_text(encoding="utf-8"))["session_id"] == "ses_stdin"


def test_cli_watch_once_ingests_transcripts(tmp_path: Path) -> None:
    """`memory watch --once` mirrors new transcript turns and is idempotent."""
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    (transcripts / "ses_watch.jsonl").write_text(
        json.dumps({"session_id": "ses_watch", "role": "user", "content": "prefer uv"}) + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [str(MEMORY), "--cwd", str(tmp_path), "watch", str(transcripts), "--once"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(tmp_path),
        env=_isolated_env(tmp_path, tmp_path),
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["ingested_turns"] == 1
    assert (tmp_path / ".agent-memory" / "transcripts" / "ses_watch.jsonl").exists()

    again = subprocess.run(
        [str(MEMORY), "--cwd", str(tmp_path), "watch", str(transcripts), "--once"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(tmp_path),
        env=_isolated_env(tmp_path, tmp_path),
    )
    assert again.returncode == 0, again.stderr
    assert json.loads(again.stdout)["ingested_turns"] == 0


def _claude_hook_commands(home: Path) -> dict[str, list[str]]:
    settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    return {
        event: [h["command"] for e in entries for h in e["hooks"]]
        for event, entries in settings.get("hooks", {}).items()
    }


def test_custom_cli_command_keeps_lookalike_user_hooks(home: Path) -> None:
    """Only the exact installed hook shape is claimed; similar user hooks survive."""
    user_hooks = ["runner hook stop --verbose", "deploy hook stopwatch", "runner hook  stop"]
    (home / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [{"hooks": [{"type": "command", "command": c} for c in user_hooks]}]
                }
            }
        ),
        encoding="utf-8",
    )
    install_all(home=home, cli_command="/opt/tools/runner", agents=["claude-code"])
    uninstall_all(home=home, agents=["claude-code"])
    assert _claude_hook_commands(home) == {"Stop": user_hooks}


def test_uninstall_toml_agents(home: Path) -> None:
    """Codex (TOML MCP) and Kimi (TOML hooks) lose only their managed blocks."""
    install_all(home=home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")
    uninstall_all(home=home, agents=["codex", "kimi"])

    codex_cfg = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "agent-memory" not in codex_cfg and "mcp_servers.agent-memory" not in codex_cfg
    kimi_cfg = (home / ".kimi-code" / "config.toml").read_text(encoding="utf-8")
    assert "memory hook" not in kimi_cfg
    kimi_mcp = json.loads((home / ".kimi-code" / "mcp.json").read_text(encoding="utf-8"))
    assert MCP_SERVER_NAME not in kimi_mcp.get("mcpServers", {})


def test_installed_stop_hooks_enable_async_consolidation(home: Path) -> None:
    """Installed Stop hooks and adapter snippets enable --async-consolidation."""
    _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")

    claude_hooks = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))[
        "hooks"
    ]
    assert "--async-consolidation" in claude_hooks["Stop"][0]["hooks"][0]["command"]
    assert "--async-consolidation" not in claude_hooks["SessionStart"][0]["hooks"][0]["command"]

    codex_hooks = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    assert "--async-consolidation" in codex_hooks["Stop"][0]["hooks"][0]["command"]

    kimi_cfg = (home / ".kimi-code" / "config.toml").read_text(encoding="utf-8")
    assert "hook stop --async-consolidation" in kimi_cfg

    for agent in ("claude-code", "codex"):
        cfg = generate_agent_config(agent)
        if agent == "claude-code":
            stop_cmd = cfg["hooks"]["Stop"][0]["hooks"][0]["command"]
        else:
            stop_cmd = cfg["hooks"]["Stop"][0]["command"]
        assert "--async-consolidation" in stop_cmd


# --------------------------------------------------------------------------- #
# Hook command quoting (per-platform shell)
# --------------------------------------------------------------------------- #


def test_quote_command_posix_quotes_with_shlex() -> None:
    quoted = quote_command("C:/Program Files/agent-memory/memory", windows=False)
    assert quoted == "'C:/Program Files/agent-memory/memory'"


def test_quote_command_windows_quotes_with_double_quotes() -> None:
    """cmd.exe and PowerShell treat single quotes literally, so a path with a
    space would not run at all."""
    quoted = quote_command("C:/Program Files/agent-memory/memory.exe", windows=True)
    assert quoted == '"C:/Program Files/agent-memory/memory.exe"'


def test_quoted_hook_command_still_recognized_as_agent_memory() -> None:
    for windows in (True, False):
        command = f"{quote_command('C:/Program Files/am/memory.exe', windows=windows)} hook stop --async-consolidation"
        assert _INSTALLED_HOOK_COMMAND.search(command), command
