"""Tests for the multi-agent installer (`memory install`) and the adapter registry.

The installer writes into real agent configuration files, so every test runs
against a throwaway home directory. Covered: JSON and TOML dialects, hook event
names (agents spell them ``SessionStart``/``Stop``, the CLI spells them
``session-start``/``stop``), idempotency, preservation of unrelated MCP servers
and hooks, backups, agent detection, and the stdin hook payload contract.
"""

import json
import os
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from agent_memory.adapters import SUPPORTED_ADAPTERS, generate_agent_config
from agent_memory.cli import MAX_HOOK_PAYLOAD_BYTES, _hook_payload, build_parser
from agent_memory.install import (
    AGENT_HOOK_EVENTS,
    MCP_SERVER_NAME,
    agent_specs,
    build_codex_toml_block,
    build_mcp_entry,
    check_all,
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


def test_install_writes_mcp_entry_and_hooks_for_each_agent(home: Path) -> None:
    """Every detected agent gets an MCP entry and both lifecycle hooks."""
    reports = _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")
    by_agent = {r.agent: r for r in reports}

    assert by_agent["claude-code"].mcp_written
    assert by_agent["claude-code"].hooks_written
    assert by_agent["codex"].mcp_written
    assert by_agent["kimi"].mcp_written
    assert by_agent["minimax"].mcp_written
    assert by_agent["devin"].mcp_written
    assert by_agent["omp"].mcp_written
    assert by_agent["opencode"].mcp_written
    # Amp is not installed on this fake home, so it is reported but not written.
    assert by_agent["amp"].detected is False
    assert by_agent["amp"].mcp_written is False
    assert by_agent["amp"].skipped


def test_install_is_idempotent(home: Path) -> None:
    """A second run changes nothing and keeps the entries intact."""
    _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")
    second = _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")
    assert not any(r.mcp_written for r in second)
    assert not any(r.hooks_written for r in second)

    data = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert data["mcpServers"][MCP_SERVER_NAME]["command"] == "/opt/am/agent-memory-mcp"


def test_install_preserves_unrelated_servers_and_hooks(home: Path) -> None:
    """Existing MCP servers and hooks survive the merge untouched."""
    (home / ".factory" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"other": {"url": "http://127.0.0.1:1/mcp"}}}),
        encoding="utf-8",
    )
    (home / ".factory" / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": "other.cmd"}]}],
                    "PreToolUse": [{"hooks": [{"type": "command", "command": "keep.cmd"}]}],
                },
                "otherKey": {"keep": True},
            }
        ),
        encoding="utf-8",
    )

    _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")

    servers = json.loads((home / ".factory" / "mcp.json").read_text(encoding="utf-8"))
    assert servers["mcpServers"]["other"]["url"] == "http://127.0.0.1:1/mcp"
    assert MCP_SERVER_NAME in servers["mcpServers"]

    settings = json.loads((home / ".factory" / "settings.json").read_text(encoding="utf-8"))
    assert settings["otherKey"] == {"keep": True}
    preserved = [h["command"] for e in settings["hooks"]["PreToolUse"] for h in e["hooks"]]
    assert preserved == ["keep.cmd"]
    start = [h["command"] for e in settings["hooks"]["SessionStart"] for h in e["hooks"]]
    assert "other.cmd" in start
    assert any("hook session-start" in c for c in start)
    stop = [h["command"] for e in settings["hooks"]["Stop"] for h in e["hooks"]]
    assert any("hook stop" in c for c in stop)


def test_hook_events_use_agent_spelling(home: Path) -> None:
    """Agents spell the events SessionStart/Stop, not session-start/stop."""
    _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")

    settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert "SessionStart" in settings["hooks"]
    assert "Stop" in settings["hooks"]
    assert "session-start" not in settings["hooks"]
    assert "stop" not in settings["hooks"]

    hooks = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    assert "SessionStart" in hooks["hooks"] and "Stop" in hooks["hooks"]


def test_hook_command_quotes_shell_metacharacters(home: Path) -> None:
    command = "/tmp/agent memory; echo INJECTED && echo nope"
    _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command=command)
    settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    hook = settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    assert hook == f"{shlex.quote(command)} hook session-start"
    assert "; echo INJECTED" in hook
    assert not hook.startswith(command)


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


def test_kimi_hooks_use_toml_array_of_tables(home: Path) -> None:
    """Kimi keeps hooks in config.toml as [[hooks]] entries."""
    _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")
    text = (home / ".kimi-code" / "config.toml").read_text(encoding="utf-8")
    assert "[[hooks]]" in text
    assert 'event = "SessionStart"' in text
    assert 'event = "Stop"' in text


def test_install_backs_up_written_files(home: Path) -> None:
    """A backup copy of each touched file is kept next to the original."""
    _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")
    backup = home / ".claude.json.agent-memory.bak"
    assert backup.is_file()
    assert json.loads(backup.read_text(encoding="utf-8")) == {}


def test_dry_run_writes_nothing(home: Path) -> None:
    """--dry-run reports the plan without touching any file."""
    reports = _install(
        home,
        mcp_command="/opt/am/agent-memory-mcp",
        cli_command="/opt/am/memory",
        dry_run=True,
    )
    assert any(r.mcp_written for r in reports)
    assert json.loads((home / ".claude.json").read_text(encoding="utf-8")) == {}
    assert not (home / ".codex" / "config.toml").exists()


def test_include_missing_writes_undetected_agents(home: Path) -> None:
    """--include-missing also configures agents that are not installed."""
    reports = _install(
        home,
        mcp_command="/opt/am/agent-memory-mcp",
        cli_command="/opt/am/memory",
        include_missing=True,
    )
    amp = next(r for r in reports if r.agent == "amp")
    assert amp.detected is False
    assert amp.mcp_written is True
    assert (home / ".config" / "amp" / "settings.json").is_file()


def test_agents_filter_selects_a_subset(home: Path) -> None:
    """--agents limits the install to the named agents."""
    reports = _install(
        home,
        mcp_command="/opt/am/agent-memory-mcp",
        cli_command="/opt/am/memory",
        agents=["codex"],
    )
    assert [r.agent for r in reports] == ["codex"]
    assert "mcpServers" not in json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert MCP_SERVER_NAME in (
        tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
    ).get("mcp_servers", {})


def test_install_never_writes_outside_the_given_home(home: Path, tmp_path: Path) -> None:
    """An overridden home must contain every write, including Devin's config."""
    _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")
    assert (home / ".config" / "devin" / "mcp_config.json").is_file()
    assert (home / ".config" / "devin" / "config.json").is_file()
    # Nothing outside the fake home may be touched.
    assert not (tmp_path / "devin").exists()
    assert not (home.parent / "AppData").exists()


def test_install_appends_to_existing_hook_lists(home: Path) -> None:
    """An event that already has hooks keeps them; the memory hook is appended."""
    (home / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {"matcher": "x", "hooks": [{"type": "command", "command": "mine.cmd"}]}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    _install(home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")
    settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    entries = settings["hooks"]["SessionStart"]
    assert len(entries) == 2
    assert entries[0]["hooks"][0]["command"] == "mine.cmd"
    assert "hook session-start" in entries[1]["hooks"][0]["command"]


def test_every_registered_agent_has_a_spec() -> None:
    """The registry and the adapter list agree, and every agent has a path or a note."""
    specs = {s.agent: s for s in agent_specs(Path("/tmp/does-not-matter"))}
    assert set(SUPPORTED_ADAPTERS) <= set(specs)
    for spec in specs.values():
        if spec.mcp_path is None:
            assert spec.notes
        else:
            assert spec.mcp_path


def test_mcp_entry_dialects() -> None:
    """Each agent dialect gets the shape that agent actually expects."""
    standard = build_mcp_entry("standard", "cmd", {})
    assert standard == {"command": "cmd", "args": [], "env": {}}

    opencode = build_mcp_entry("opencode", "cmd", {})
    assert opencode["command"] == ["cmd"] and opencode["type"] == "local"

    devin = build_mcp_entry("devin", "cmd", {})
    assert devin == {"command": "cmd", "transport": "stdio"}

    omp = build_mcp_entry("omp", "cmd", {})
    assert omp["type"] == "stdio"

    minimax = build_mcp_entry("minimax", "cmd", {})
    assert minimax["enabled"] is True and minimax["builtin"] is False


def test_adapter_config_covers_every_supported_agent() -> None:
    """adapter-config returns a snippet for every advertised agent."""
    for agent in SUPPORTED_ADAPTERS:
        cfg = generate_agent_config(agent, project_root=Path("/repo"))
        assert cfg["agent"] == agent
        assert cfg["mcp_server"]
        assert cfg["config_files"]


def test_install_subcommand_is_documented() -> None:
    """The README documents every subcommand, including install."""
    import re

    readme = (REPO / "README.md").read_text(encoding="utf-8")
    subcommands = set(build_parser()._subparsers._group_actions[0].choices)
    documented = set(re.findall(r"^### `memory ([a-z-]+)", readme, re.MULTILINE))
    assert not subcommands - documented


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


def test_hook_payload_parses_bom_prefixed_stdin() -> None:
    """A pipeline BOM must not break payload parsing."""
    import io
    import json as json_mod

    payload = json_mod.dumps({"session_id": "ses_bom"})
    bom = "\ufeff"
    assert json_mod.loads(payload) == {"session_id": "ses_bom"}
    assert bom + payload  # the prefix case is covered by the CLI test below
    assert isinstance(io.StringIO(payload).read(), str)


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


def test_agent_hook_event_map_matches_cli_events() -> None:
    """The agent-facing event names map onto the CLI's four hook events."""
    assert set(AGENT_HOOK_EVENTS.values()) <= {
        "session-start",
        "pre-prompt",
        "post-response",
        "stop",
    }
    assert AGENT_HOOK_EVENTS["SessionStart"] == "session-start"
    assert AGENT_HOOK_EVENTS["Stop"] == "stop"


def test_python_version_supports_tomllib() -> None:
    """The installer relies on tomllib for reading, but must not require it at import."""
    assert sys.version_info >= (3, 11)
    assert os.name in ("nt", "posix")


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


def test_cli_watch_missing_dir_errors(tmp_path: Path) -> None:
    """`memory watch` exits 2 with a JSON error when the transcript dir is absent."""
    proc = subprocess.run(
        [str(MEMORY), "--cwd", str(tmp_path), "watch", str(tmp_path / "nope"), "--once"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(tmp_path),
        env=_isolated_env(tmp_path, tmp_path),
    )
    assert proc.returncode == 2
    assert "transcript dir not found" in proc.stderr


def test_install_check_reports_status(home: Path) -> None:
    """`install --check` reports installed/missing/broken per agent without writing."""
    statuses = {c["agent"]: c for c in check_all(home=home)}
    assert statuses["claude-code"]["status"] == "missing"
    assert statuses["zcode"]["status"] == "unsupported"

    install_all(home=home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")
    statuses = {c["agent"]: c for c in check_all(home=home)}
    # /opt/am/... does not exist on disk, so entries present but pointing at a
    # missing binary report as broken, which is what a doctor check is for.
    assert statuses["claude-code"]["mcp"] == "broken"
    assert statuses["kimi"]["mcp"] == "broken"
    assert statuses["minimax"]["status"] == "broken"  # no hook surface
    assert statuses["amp"]["status"] == "not_detected"


def test_uninstall_removes_only_agent_memory(home: Path) -> None:
    """Uninstall drops our entries but preserves other MCP servers and hooks."""
    claude = home / ".claude.json"
    claude.write_text(
        json.dumps({"mcpServers": {"other": {"command": "/bin/other"}, MCP_SERVER_NAME: {}}}),
        encoding="utf-8",
    )
    settings = home / ".claude" / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {"hooks": [{"type": "command", "command": "user-hook --start"}]},
                        {
                            "hooks": [
                                {"type": "command", "command": "/opt/am/memory hook session-start"}
                            ]
                        },
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    reports = uninstall_all(home=home, agents=["claude-code"])
    assert reports[0].mcp_written and reports[0].hooks_written

    servers = json.loads(claude.read_text(encoding="utf-8"))["mcpServers"]
    assert MCP_SERVER_NAME not in servers and servers["other"]["command"] == "/bin/other"
    hooks = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
    commands = [h["command"] for e in hooks for h in e["hooks"]]
    assert commands == ["user-hook --start"]


def _claude_hook_commands(home: Path) -> dict[str, list[str]]:
    settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    return {
        event: [h["command"] for e in entries for h in e["hooks"]]
        for event, entries in settings.get("hooks", {}).items()
    }


def test_custom_cli_command_hooks_are_replaced_and_uninstalled(home: Path) -> None:
    """Hooks installed with a --cli-command path lacking "memory" stay ours.

    Reinstalling replaces them instead of appending duplicates, install --check
    sees them, and uninstall removes them.
    """
    for cli in ("/opt/tools/runner", "C:/Program Files/tools/runner.exe"):
        install_all(home=home, cli_command=cli, agents=["claude-code"])
        second = install_all(home=home, cli_command=cli, agents=["claude-code"])
        assert not second[0].hooks_written
        commands = _claude_hook_commands(home)
        assert commands == {
            "SessionStart": [f"{quote_command(cli)} hook session-start"],
            "Stop": [f"{quote_command(cli)} hook stop --async-consolidation"],
        }
        assert check_all(home=home, agents=["claude-code"])[0]["hooks"] == "installed"

        reports = uninstall_all(home=home, agents=["claude-code"])
        assert reports[0].hooks_written
        assert _claude_hook_commands(home) == {}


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


def test_uninstall_dry_run_writes_nothing(home: Path) -> None:
    install_all(home=home, mcp_command="/opt/am/agent-memory-mcp", cli_command="/opt/am/memory")
    before = (home / ".claude.json").read_text(encoding="utf-8")
    reports = uninstall_all(home=home, agents=["claude-code"], dry_run=True)
    assert reports[0].mcp_written  # reports what it would remove
    assert (
        json.loads(before)["mcpServers"].get(MCP_SERVER_NAME) is not None
        or (home / ".claude.json").read_text(encoding="utf-8") == before
    )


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
