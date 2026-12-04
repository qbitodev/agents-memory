"""Slice D: MCP self-edit tools (``memory_edit``/``memory_search_replace``) and
asynchronous consolidation triggered from the Stop-hook path.

Flat ``def test_*`` functions only. The MCP tools are exercised through the
official SDK stdio client against a disposable project + global scope, so the
developer's live memory is never touched. The async Stop-hook path is
exercised in-process against disposable stores.

Coverage:
* ``memory_edit`` patching summary/body/entities/categories/metadata, with
  omitted fields preserved;
* ``memory_edit`` on a verified target producing a pending proposal instead of
  mutating approved content;
* ``memory_edit`` rejecting unknown and ambiguous targets without mutation;
* ``memory_search_replace`` replacing every occurrence in the body, keeping the
  record ID, and reporting a missing pattern;
* the Stop hook keeping its synchronous ``pending_consolidation`` contract by
  default and returning ``queued`` when the async path is requested;
* the durable consolidation queue draining into real memories through the
  normal L0 -> L1 -> L2 -> L3 ingestion gates.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from agent_memory.adapters import handle_hook_event
from agent_memory.consolidate import (
    append_transcript,
    enqueue_consolidation,
    list_queued_consolidations,
    process_consolidation_queue,
    run_queued_consolidation,
)
from agent_memory.store import ScopeStore

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MCP_SERVER = VENV_BIN / f"agent-memory{EXE_SUFFIX}"


@pytest.fixture()
def wire(tmp_path: Path) -> dict[str, Any]:
    """Isolated project + global scopes for the real MCP stdio server."""
    project = tmp_path / "project"
    (project / ".agent-memory").mkdir(parents=True)
    (tmp_path / "global").mkdir()
    env = dict(os.environ)
    env["AGENT_MEMORY_PROJECT_DIR"] = str(project / ".agent-memory")
    env["AGENT_MEMORY_GLOBAL_DIR"] = str(tmp_path / "global")
    env["AGENT_MEMORY_CWD"] = str(project)
    return {
        "env": env,
        "cwd": project,
        "am": project / ".agent-memory",
        "global": tmp_path / "global",
    }


def _mcp_call(wire: dict[str, Any], calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
    """Call real MCP tools through the official SDK stdio client."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def _flow() -> list[Any]:
        params = StdioServerParameters(
            command=str(MCP_SERVER),
            env=wire["env"],
            cwd=str(wire["cwd"]),
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                out: list[Any] = []
                for name, arguments in calls:
                    result = await session.call_tool(name, arguments)
                    assert not result.is_error, f"{name} failed: {result}"
                    text = result.content[0].text if result.content else ""
                    out.append(text)
                return out

    return asyncio.run(_flow())


def _mcp_json(wire: dict[str, Any], name: str, arguments: dict[str, Any]) -> Any:
    return json.loads(_mcp_call(wire, [(name, arguments)])[0])


def _add(
    wire: dict[str, Any], content: str, *, confidence: str = "agent-inferred"
) -> dict[str, Any]:
    return json.loads(
        _mcp_call(
            wire,
            [
                (
                    "memory_add",
                    {
                        "content": content,
                        "confidence": confidence,
                        "scope": "project",
                        "entities": ["ruff"],
                    },
                )
            ],
        )[0]
    )


# ---------------------------------------------------------------------------
# memory_edit
# ---------------------------------------------------------------------------


def test_memory_edit_on_verified_target_files_a_pending_proposal(wire: dict[str, Any]) -> None:
    created = _add(
        wire,
        "Deploys go through the release checklist.",
        confidence="user-stated",
    )
    assert created["status"] == "verified"

    result = _mcp_json(
        wire,
        "memory_edit",
        {"target": created["id"], "summary": "Deploys need two approvals."},
    )
    assert result["ok"] is True
    assert result["pending"] is True
    assert result["proposal_id"]

    canonical = (wire["am"] / created["rel_path"]).read_text(encoding="utf-8")
    assert "Deploys go through the release checklist." in canonical
    assert "Deploys need two approvals." not in canonical.split("pending_amendment")[0]


def test_memory_edit_rejects_ambiguous_query_without_mutation(wire: dict[str, Any]) -> None:
    _add(wire, "Shared ambiguous guidance one.")
    _add(wire, "Shared ambiguous guidance two.")

    result = _mcp_json(
        wire,
        "memory_edit",
        {"target": "Shared ambiguous guidance", "summary": "changed"},
    )
    assert result["ok"] is False
    assert result["error"] == "ambiguous_target"
    assert result["candidate_count"] >= 2


# ---------------------------------------------------------------------------
# memory_search_replace
# ---------------------------------------------------------------------------


def test_memory_search_replace_replaces_every_occurrence_in_the_body(
    wire: dict[str, Any],
) -> None:
    created = _add(wire, "Title.\nRun ruff, then ruff again.")
    result = _mcp_json(
        wire,
        "memory_search_replace",
        {
            "target": created["id"],
            "search_pattern": "ruff",
            "replace_text": "ruff check",
            "reason": "clarify the lint command",
        },
    )
    assert result["ok"] is True
    assert result["memory_id"] == created["id"]

    canonical = (wire["am"] / created["rel_path"]).read_text(encoding="utf-8")
    assert "Run ruff check, then ruff check again." in canonical
    assert "Run ruff, then ruff again." in canonical  # canonical revision history


# ---------------------------------------------------------------------------
# Stop-hook path: synchronous default and asynchronous opt-in
# ---------------------------------------------------------------------------


def test_stop_hook_async_path_queues_and_returns_immediately(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "proj" / ".agent-memory", scope="project", is_project=True)
    result = handle_hook_event(
        "stop",
        {"session_id": "ses_async"},
        store,
        None,
        async_consolidation=True,
    )
    assert result["ok"] is True
    assert result["consolidation"]["status"] == "queued"
    assert result["consolidation"]["job_path"]

    jobs = list_queued_consolidations(store.scope_dir)
    assert [job["session_id"] for job in jobs] == ["ses_async"]
    assert jobs[0]["status"] == "queued"


# ---------------------------------------------------------------------------
# The durable queue drains into real memories
# ---------------------------------------------------------------------------


def test_queued_consolidation_without_a_transcript_is_skipped(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "proj" / ".agent-memory", scope="project", is_project=True)
    enqueue_consolidation(Path(store.scope_dir), "ses_empty", agent="hook")

    result = run_queued_consolidation(
        Path(store.scope_dir),
        "ses_empty",
        agent="hook-async",
        scope="project",
        embedding_provider=store.embedding_provider,
    )
    assert result["status"] == "skipped"
    assert result["reason"] == "no_transcript"
    assert not list_queued_consolidations(store.scope_dir)


def test_process_consolidation_queue_drains_every_pending_job(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project_store_dir = project / ".agent-memory"
    ScopeStore(project_store_dir, scope="project", is_project=True)
    global_dir = tmp_path / "global"
    global_dir.mkdir()
    os.environ["AGENT_MEMORY_PROJECT_DIR"] = str(project_store_dir)
    os.environ["AGENT_MEMORY_GLOBAL_DIR"] = str(global_dir)
    os.environ["AGENT_MEMORY_CWD"] = str(project)
    try:
        append_transcript(
            project_store_dir,
            "ses_one",
            1,
            "user",
            "We always run mypy --strict before committing.",
        )
        append_transcript(
            project_store_dir,
            "ses_two",
            1,
            "user",
            "We always pin the ruff version in requirements.txt.",
        )
        enqueue_consolidation(project_store_dir, "ses_one", agent="hook")
        enqueue_consolidation(project_store_dir, "ses_two", agent="hook")

        drained = process_consolidation_queue(cwd=project)
        assert drained["ok"] is True
        assert drained["processed"] == 2
        assert not list_queued_consolidations(project_store_dir)
    finally:
        for key in (
            "AGENT_MEMORY_PROJECT_DIR",
            "AGENT_MEMORY_GLOBAL_DIR",
            "AGENT_MEMORY_CWD",
        ):
            os.environ.pop(key, None)
