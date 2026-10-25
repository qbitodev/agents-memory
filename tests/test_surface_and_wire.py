"""Lean wire-contract tests for the real CLI and MCP stdio surfaces.

Every test drives the actual binaries as subprocesses (``.venv/bin/memory`` CLI,
``.venv/bin/agent-memory`` MCP stdio server) against an isolated project scope,
so the live store is never touched. Coverage: store init on first write,
import-docs, add (semantic provenance + procedural skill creation), session-start,
search, recall, consolidate (prompt handshake + full Tier-1 payload), telemetry,
review, dispute, explain, forget, gc, sync, adapter-config, the four hook events,
the MCP JSON-RPC protocol, and a README/bash contract check. Naming note: the CLI
has no ``init``/``stats`` subcommands and no ``post-tool``/``session-end`` hook
events; the equivalents exercised here are first-write store creation, count
reporting via ``sync``/``review``/``gc``, and the ``post-response``/``stop`` events.

Flat ``def test_*`` functions only -- no test classes.
"""

import json
import os
import queue
import re
import subprocess
import threading
from pathlib import Path

import pytest

from agent_memory.cli import build_parser

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"
MCP_SERVER = VENV_BIN / f"agent-memory{EXE_SUFFIX}"
README = (REPO / "README.md").read_text(encoding="utf-8")
MCP_TOOLS = {
    "memory_search",
    "memory_recall",
    "memory_add",
    "memory_forget",
    "memory_dispute",
    "memory_consolidate",
    "memory_review",
}
HOOK_EVENTS = {"session-start", "pre-prompt", "post-response", "stop"}


@pytest.fixture()
def wire(tmp_path: Path) -> dict:
    """Isolated project + global scope so subprocesses never touch the live store."""
    project = tmp_path / "project"
    (project / ".agent-memory").mkdir(parents=True)
    (tmp_path / "global").mkdir()
    (project / "README.md").write_text(
        "# Wire Project\n\nRun tests with pytest.\n", encoding="utf-8"
    )
    (project / "docs").mkdir()
    (project / "docs" / "guide.md").write_text("# Guide\n\nUse the memory CLI.\n", encoding="utf-8")
    env = dict(os.environ)
    env["AGENT_MEMORY_PROJECT_DIR"] = str(project / ".agent-memory")
    env["AGENT_MEMORY_GLOBAL_DIR"] = str(tmp_path / "global")
    env["AGENT_MEMORY_CWD"] = str(project)
    return {"env": env, "cwd": project, "am": project / ".agent-memory"}


def run_cli(wire: dict, *args: str):
    """Run the real ``memory`` CLI subprocess; return its parsed JSON stdout."""
    proc = subprocess.run(
        [str(MEMORY), "--cwd", str(wire["cwd"]), "--json", *args],
        env=wire["env"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"memory {' '.join(args)} failed: {proc.stderr}"
    return json.loads(proc.stdout)


def _mcp_session(wire: dict) -> tuple:
    """Start the real ``agent-memory`` MCP stdio server (newline-delimited JSON-RPC).

    Returns ``(call, notify, close)``: ``call`` performs a request and returns
    the ``result`` object, ``notify`` sends a notification, ``close`` shuts down.
    """
    proc = subprocess.Popen(
        [str(MCP_SERVER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=wire["env"],
        cwd=str(wire["cwd"]),
    )
    inbox: queue.Queue = queue.Queue()

    def _pump() -> None:
        for line in proc.stdout:
            inbox.put(line)

    threading.Thread(target=_pump, daemon=True).start()
    counter = [0]

    def call(method: str, params: dict | None = None) -> dict:
        counter[0] += 1
        rid = counter[0]
        proc.stdin.write(
            (
                json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
                + "\n"
            ).encode()
        )
        proc.stdin.flush()
        while True:
            message = json.loads(inbox.get(timeout=90))
            if message.get("id") == rid:
                assert "error" not in message, f"{method} failed: {message['error']}"
                return message["result"]

    def notify(method: str) -> None:
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": method}) + "\n").encode())
        proc.stdin.flush()

    def close() -> None:
        proc.terminate()
        proc.wait(timeout=15)

    return call, notify, close


def _mcp_tool(call, name: str, arguments: dict) -> str:
    """Call an MCP tool over stdio; return its text payload."""
    result = call("tools/call", {"name": name, "arguments": arguments})
    assert not result.get("isError"), f"{name} failed: {result}"
    return result["content"][0]["text"]


def _bash_path_candidates(path: Path) -> list[str]:
    """Path forms the bash on PATH may accept for a file.

    On Windows the bash on PATH is usually WSL, which mounts the drive under
    ``/mnt/<drive>`` and does not understand ``C:\\...`` or ``C:/...``.
    """
    forms = [str(path)]
    if os.name == "nt":
        drive = path.drive.rstrip(":\\").lower()
        rest = path.as_posix()[len(path.drive) :].lstrip("/")
        if drive and rest:
            forms.append(f"/mnt/{drive}/{rest}")
    return forms


def test_cli_workflow_end_to_end(wire: dict) -> None:
    """Full CLI workflow over the real subprocess, store init through forget."""
    # init: the first write creates the on-disk store (there is no `memory init`).
    rec = run_cli(
        wire,
        "add",
        "Always run tests with .venv/bin/pytest",
        "--agent",
        "droid",
        "--session-id",
        "wire-session",
        "--entity",
        "tool:pytest",
    )
    assert rec["status"] == "verified"
    assert (wire["am"] / "memory.db").is_file()
    assert (wire["am"] / rec["rel_path"]).is_file()

    docs = run_cli(wire, "import-docs")
    assert docs["imported"] >= 1 and docs["ids"]

    skill = run_cli(
        wire,
        "add",
        "# Diagnose slow tests\nProfile before optimizing.",
        "--type",
        "procedural",
        "--confidence",
        "agent-inferred",
        "--agent",
        "droid",
        "--session-id",
        "wire-session",
        "--entity",
        "tool:pytest",
    )
    assert skill["status"] == "staged"  # agent-inferred procedural -> staged skill

    bundle = run_cli(wire, "session-start", "--task", "wire the CLI surface")
    assert bundle["text"].strip() and isinstance(bundle["sections"], dict)

    hits = run_cli(wire, "search", "pytest")
    assert any(h["id"] == rec["id"] for h in hits)

    recalled = run_cli(wire, "recall", "tool:pytest")
    assert any(r["id"] == rec["id"] for r in recalled["records"])

    handshake = run_cli(wire, "consolidate", "--schema-only")
    assert "instructions" in handshake and "atoms" in json.dumps(handshake["schema"])

    tier1 = json.dumps(
        {
            "atoms": [
                {
                    "type": "episodic",
                    "summary": "Wire session exercised the CLI",
                    "confidence": "agent-inferred",
                    "entities": ["tool:pytest"],
                }
            ],
            "open_loops": ["Audit remaining agents"],
            "telemetry": [{"memory_id": rec["id"], "label": "used"}],
        }
    )
    result = run_cli(
        wire,
        "consolidate",
        "--session-id",
        "wire-session",
        "--agent",
        "droid",
        "--atoms-json",
        tier1,
    )
    assert result["created"] and result["open_loops"] == ["Audit remaining agents"]
    assert rec["id"] in result["telemetry"]["used"]

    tel = run_cli(wire, "telemetry", "--session-id", "wire-session", "--used", rec["id"])
    assert tel["telemetry"]["used"] == [rec["id"]]

    staged = run_cli(wire, "review", "list")
    assert staged["count"] >= 1 and staged["items"]

    info = run_cli(wire, "explain", rec["id"])
    assert info["source"]["agent"] == "droid" and info["source"]["session_id"] == "wire-session"

    disputed = run_cli(wire, "dispute", rec["id"], "superseded by tooling change")
    assert disputed["disputed"] is True and disputed["status"] == "staged"

    cfg = run_cli(wire, "adapter-config", "droid")
    assert cfg["agent"] == "droid" and "mcp_server" in cfg and "hooks" in cfg

    assert set(run_cli(wire, "gc")) == {"project", "global"}
    synced = run_cli(wire, "sync")
    assert {"added", "updated", "removed"} <= set(synced["project"])

    assert run_cli(wire, "forget", rec["id"]) == {"id": rec["id"], "deleted": True}


def test_hook_events_match_skills_end_to_end(wire: dict) -> None:
    """All four hook events over the real CLI, incl. pre-prompt skill matching."""
    atom = {
        "type": "procedural",
        "summary": "Diagnose fts5 syntax errors in ScopeStore queries",
        "body": "1. Sanitize the FTS5 query.\n2. Retry with quoted terms.",
        "confidence": "agent-inferred",
        "trigger": {
            "tool": "pytest",
            "error_class": "fts5_syntax_error",
            "error_regex": "fts5: syntax error",
        },
        "entities": ["tool:pytest"],
    }
    staged = run_cli(
        wire,
        "consolidate",
        "--session-id",
        "wire-hook",
        "--agent",
        "droid",
        "--atoms-json",
        json.dumps([atom]),
    )
    assert staged["staged"]
    skill_id = staged["staged"][0]

    started = run_cli(
        wire, "hook", "session-start", "--payload-json", json.dumps({"session_id": "wire-hook"})
    )
    assert started["ok"] is True and "bundle" in started

    matched = run_cli(
        wire,
        "hook",
        "pre-prompt",
        "--payload-json",
        json.dumps(
            {
                "session_id": "wire-hook",
                "prompt": "pytest fails with fts5 syntax error when querying ScopeStore",
                "context": {"tool": "pytest", "error_class": "fts5_syntax_error"},
            }
        ),
    )
    assert skill_id in matched["matched_skill_ids"] and matched["injection"].strip()

    answered = run_cli(
        wire, "hook", "post-response", "--payload-json", json.dumps({"session_id": "wire-hook"})
    )
    assert answered["ok"] is True and answered["event"] == "post-response"

    stopped = run_cli(
        wire, "hook", "stop", "--payload-json", json.dumps({"session_id": "wire-hook"})
    )
    assert stopped["consolidation"]["status"] == "pending_consolidation"


def test_mcp_stdio_server_end_to_end(wire: dict) -> None:
    """Real MCP stdio server: initialize, tools/list, and tool round-trips."""
    call, notify, close = _mcp_session(wire)
    try:
        init = call(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "wire-test", "version": "0"},
            },
        )
        assert init["serverInfo"]["name"] == "agent-memory"
        notify("notifications/initialized")

        tools = call("tools/list")["tools"]
        assert {t["name"] for t in tools} == MCP_TOOLS

        handshake = json.loads(_mcp_tool(call, "memory_consolidate", {"session_id": "wire-mcp"}))
        assert "schema" in handshake and "instructions" in handshake

        added = json.loads(
            _mcp_tool(
                call,
                "memory_add",
                {
                    "content": "# Wire rule\nAlways pin test env dirs.",
                    "type": "semantic",
                    "agent": "droid",
                    "session_id": "wire-mcp",
                    "entities": ["topic:wire"],
                },
            )
        )
        assert added["status"] == "verified" and added["id"].startswith("mem_")

        found = _mcp_tool(call, "memory_search", {"query": "pin test env dirs"})
        assert added["id"] in found  # injection text carries the record id

        info = run_cli(wire, "explain", added["id"])  # cross-surface: CLI reads MCP writes
        assert info["source"]["agent"] == "droid" and info["source"]["session_id"] == "wire-mcp"

        tier1 = json.dumps(
            {
                "atoms": [
                    {
                        "type": "episodic",
                        "summary": "MCP wire session consolidated",
                        "confidence": "agent-inferred",
                    }
                ],
                "open_loops": ["Verify MCP writes"],
                "telemetry": [{"memory_id": added["id"], "label": "used"}],
            }
        )
        result = json.loads(
            _mcp_tool(
                call,
                "memory_consolidate",
                {"session_id": "wire-mcp", "agent": "droid", "atoms_json": tier1},
            )
        )
        assert result["created"] and result["open_loops"] == ["Verify MCP writes"]
        assert added["id"] in result["telemetry"]["used"]

        listing = json.loads(_mcp_tool(call, "memory_review", {"action": "list"}))
        assert listing["action"] == "list" and "count" in listing

        forgotten = json.loads(_mcp_tool(call, "memory_forget", {"id": added["id"]}))
        assert forgotten["deleted"] is True
    finally:
        close()


def test_mcp_tool_functions_in_process(wire: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """In-process coverage for the @mcp.tool functions.

    The stdio e2e test drives a real subprocess, which coverage cannot see;
    calling the tools directly pins the same env contract to the wire scope.
    """
    from agent_memory import mcp_server

    monkeypatch.setenv("AGENT_MEMORY_CWD", str(wire["cwd"]))
    monkeypatch.setenv("AGENT_MEMORY_PROJECT_DIR", str(wire["am"]))
    monkeypatch.setenv("AGENT_MEMORY_GLOBAL_DIR", wire["env"]["AGENT_MEMORY_GLOBAL_DIR"])

    added = json.loads(
        mcp_server.memory_add(
            content="prefer uv for dependency management",
            type="semantic",
            session_id="ses_mcp",
        )
    )
    assert added["id"].startswith("mem_")
    assert added["type"] == "semantic"

    out = mcp_server.memory_search(query="uv dependency management")
    assert out != "No matching memories found."
    assert "uv" in out.lower()

    assert "No active memories found" in mcp_server.memory_recall(entity="topic:no-such-entity")
    dd = json.loads(mcp_server.memory_recall(entity="topic:x", drill_down_id="mem_missing"))
    assert dd["error"] == "not_found"

    schema = json.loads(mcp_server.memory_consolidate(session_id="ses_mcp"))
    assert schema.get("instructions") or schema.get("schema") or schema.get("prompt")

    ingested = json.loads(
        mcp_server.memory_consolidate(
            session_id="ses_mcp",
            atoms_json=json.dumps(
                {
                    "atoms": [
                        {
                            "type": "semantic",
                            "summary": "repo uses uv for python deps",
                            "confidence": "user-stated",
                        }
                    ],
                    "open_loops": ["document the watcher"],
                    "telemetry": [{"memory_id": added["id"], "label": "used"}],
                }
            ),
        )
    )
    assert ingested["session_id"] == "ses_mcp"
    assert ingested["created"] or ingested["merged"]
    assert ingested["open_loops"] == ["document the watcher"]

    listed = json.loads(mcp_server.memory_review(action="list"))
    assert listed["action"] == "list"
    assert "count" in listed and "items" in listed

    missing = json.loads(mcp_server.memory_dispute("mem_missing", "bogus"))
    assert missing["disputed"] is False
    disputed = json.loads(mcp_server.memory_dispute(added["id"], "outdated claim"))
    assert disputed["disputed"] is True and disputed["status"] == "staged"

    assert json.loads(mcp_server.memory_forget("mem_missing"))["deleted"] is False
    assert json.loads(mcp_server.memory_forget(added["id"]))["deleted"] is True


def test_cli_promote_moves_memory_across_scopes(wire: dict) -> None:
    """`memory promote` relocates a record; --copy keeps the source."""
    added = run_cli(
        wire,
        "add",
        "prefer uv over pip for python deps",
        "--type",
        "semantic",
        "--scope",
        "project",
    )
    mid = added["id"]

    moved = run_cli(wire, "promote", mid, "--to", "global")
    assert moved["ok"] and moved["from_scope"] == "project" and moved["to_scope"] == "global"
    assert any(h["id"] == mid for h in run_cli(wire, "search", "uv pip deps", "--scope", "global"))
    assert not any(
        h["id"] == mid for h in run_cli(wire, "search", "uv pip deps", "--scope", "project")
    )

    again = subprocess.run(
        [str(MEMORY), "--cwd", str(wire["cwd"]), "promote", mid, "--to", "global"],
        env=wire["env"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert again.returncode == 1
    assert json.loads(again.stdout)["error"] == "already_in_scope"

    copied = run_cli(wire, "add", "team prefers tabs over spaces", "--scope", "project")
    res = run_cli(wire, "promote", copied["id"], "--to", "global", "--copy")
    assert res["ok"] and res["copied"]
    assert any(
        h["id"] == copied["id"]
        for h in run_cli(wire, "search", "tabs over spaces", "--scope", "project")
    )
    assert any(
        h["id"] == copied["id"]
        for h in run_cli(wire, "search", "tabs over spaces", "--scope", "global")
    )


def test_wire_docs_and_bash_contract(wire: dict) -> None:
    """Every build_parser() subcommand is in README.md; hook scripts are valid bash."""
    subcommands = set(build_parser()._subparsers._group_actions[0].choices)
    documented = set(re.findall(r"^### `memory ([a-z-]+)", README, re.MULTILINE))
    missing = subcommands - documented
    assert not missing, f"subcommands missing from README.md: {sorted(missing)}"

    help_proc = subprocess.run(
        [str(MEMORY), "hook", "--help"],
        env=wire["env"],
        cwd=str(wire["cwd"]),
        capture_output=True,
        text=True,
        timeout=60,
    )
    choices = re.search(r"\{([^}]+)\}", help_proc.stdout).group(1).split(",")
    assert set(choices) == HOOK_EVENTS

    scripts = sorted((REPO / "examples" / "hooks").glob("*.sh"))
    assert scripts, "examples/hooks/*.sh example scripts are missing"
    for script in scripts:
        check = None
        for candidate in _bash_path_candidates(script):
            check = subprocess.run(["bash", "-n", candidate], capture_output=True, text=True)
            if check.returncode == 0:
                break
        assert check is not None and check.returncode == 0, (
            f"{script.name}: invalid bash: {check.stderr if check else 'bash not available'}"
        )
        assert "memory hook" in script.read_text(encoding="utf-8")
    assert {p.stem.replace("_", "-") for p in scripts} == HOOK_EVENTS
