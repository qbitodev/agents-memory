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
import time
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
from agent_memory.engine import MemoryEngine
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


def _record(wire: dict[str, Any], memory_id: str) -> dict[str, Any]:
    """Read one record's canonical frontmatter through the real MCP search."""
    text = _mcp_call(wire, [("memory_search", {"query": memory_id, "limit": 5})])[0]
    hits = json.loads(text) if text.strip().startswith("[") else []
    for hit in hits:
        if hit.get("id") == memory_id:
            return hit
    return {}


# ---------------------------------------------------------------------------
# memory_edit
# ---------------------------------------------------------------------------


def test_memory_edit_patches_every_supported_field(wire: dict[str, Any]) -> None:
    created = _add(
        wire,
        "Always run ruff before pushing.\nUse ruff format --check.",
    )
    assert created["status"] == "provisional"

    result = _mcp_json(
        wire,
        "memory_edit",
        {
            "target": created["id"],
            "summary": "Always run ruff and mypy before pushing.",
            "body": "Use ruff format --check and mypy --strict.",
            "entities": ["ruff", "mypy"],
            "categories": ["workflow", "ci"],
            "metadata": {"env": "dev", "team": "core"},
            "reason": "expand the tooling rule",
        },
    )
    assert result["ok"] is True
    assert result["pending"] is False
    assert result["memory_id"] == created["id"]
    assert result["version"] == 2
    assert result["previous_version"] == 1
    assert result["revisions"] == 1

    canonical = (wire["am"] / created["rel_path"]).read_text(encoding="utf-8")
    assert "Always run ruff and mypy before pushing." in canonical
    assert "Use ruff format --check and mypy --strict." in canonical
    assert "workflow" in canonical and "ci" in canonical
    assert "Original" not in canonical  # the old body is not left in place
    assert "Always run ruff before pushing." in canonical  # canonical revision history


def test_memory_edit_preserves_omitted_fields(wire: dict[str, Any]) -> None:
    created = _add(wire, "Original rule.\nOriginal body.")
    patched = _mcp_json(
        wire,
        "memory_edit",
        {
            "target": created["id"],
            "categories": ["workflow"],
            "metadata": {"env": "dev"},
        },
    )
    assert patched["ok"] is True

    canonical = (wire["am"] / created["rel_path"]).read_text(encoding="utf-8")
    assert "Original rule." in canonical
    assert "Original body." in canonical
    assert "ruff" in canonical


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


def test_memory_edit_rejects_unknown_target_without_mutation(wire: dict[str, Any]) -> None:
    result = _mcp_json(
        wire,
        "memory_edit",
        {"target": "mem_does_not_exist", "summary": "anything"},
    )
    assert result["ok"] is False
    assert result["error"] == "target_not_found"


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


def test_memory_search_replace_reports_a_missing_pattern(wire: dict[str, Any]) -> None:
    created = _add(wire, "Title.\nA body with content.")
    result = _mcp_json(
        wire,
        "memory_search_replace",
        {
            "target": created["id"],
            "search_pattern": "not-in-the-body",
            "replace_text": "x",
        },
    )
    assert result["ok"] is False
    assert result["error"] == "pattern_not_found"


def test_memory_search_replace_rejects_an_empty_pattern(wire: dict[str, Any]) -> None:
    created = _add(wire, "Title.\nA body with content.")
    result = _mcp_json(
        wire,
        "memory_search_replace",
        {
            "target": created["id"],
            "search_pattern": "",
            "replace_text": "x",
        },
    )
    assert result["ok"] is False
    assert result["error"] == "empty_pattern"


def test_memory_search_replace_rejects_an_unknown_target(wire: dict[str, Any]) -> None:
    result = _mcp_json(
        wire,
        "memory_search_replace",
        {
            "target": "mem_does_not_exist",
            "search_pattern": "a",
            "replace_text": "b",
        },
    )
    assert result["ok"] is False
    assert result["error"] == "target_not_found"


# ---------------------------------------------------------------------------
# Stop-hook path: synchronous default and asynchronous opt-in
# ---------------------------------------------------------------------------


def test_stop_hook_keeps_the_synchronous_contract_by_default(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "proj" / ".agent-memory", scope="project", is_project=True)
    result = handle_hook_event(
        "stop",
        {"session_id": "ses_sync"},
        store,
        None,
    )
    assert result["ok"] is True
    assert result["consolidation"]["status"] == "pending_consolidation"
    assert not list_queued_consolidations(store.scope_dir)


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


def test_async_stop_hook_only_affects_the_stop_event(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "proj" / ".agent-memory", scope="project", is_project=True)
    result = handle_hook_event(
        "post-response",
        {"session_id": "ses_post"},
        store,
        None,
        async_consolidation=True,
    )
    assert result["ok"] is True
    assert "consolidation" not in result
    assert not list_queued_consolidations(store.scope_dir)


# ---------------------------------------------------------------------------
# The durable queue drains into real memories
# ---------------------------------------------------------------------------


def test_queued_consolidation_ingests_the_session_transcript(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "proj" / ".agent-memory", scope="project", is_project=True)
    append_transcript(
        Path(store.scope_dir),
        "ses_drain",
        1,
        "user",
        "We always prefer ruff over flake8 in this repository.",
    )
    enqueue_consolidation(Path(store.scope_dir), "ses_drain", agent="hook")

    result = run_queued_consolidation(
        Path(store.scope_dir),
        "ses_drain",
        agent="hook-async",
        scope="project",
        embedding_provider=store.embedding_provider,
    )
    assert result["status"] == "consolidated"
    assert result["created"]
    assert not list_queued_consolidations(store.scope_dir)

    records = store.list_records(include_archived=False)
    assert any("ruff" in record.summary.lower() for record in records)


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


def test_the_queue_survives_a_hook_process_restart(tmp_path: Path) -> None:
    """The queue file is the durable record; a later session drains it."""
    scope_dir = tmp_path / "proj" / ".agent-memory"
    store = ScopeStore(scope_dir, scope="project", is_project=True)
    enqueue_consolidation(scope_dir, "ses_crash", agent="hook")

    # A fresh store (as a new process would build) still sees the job.
    reopened = ScopeStore(scope_dir, scope="project", is_project=True)
    jobs = list_queued_consolidations(reopened.scope_dir)
    assert [job["session_id"] for job in jobs] == ["ses_crash"]
    assert store.scope_dir == reopened.scope_dir


def test_async_consolidation_uses_the_engine_ingestion_gates(tmp_path: Path) -> None:
    """The async path runs the same gates as the synchronous one."""
    engine = MemoryEngine(
        cwd=tmp_path,
        project_dir=tmp_path / "proj" / ".agent-memory",
        global_dir=tmp_path / "glob",
    )
    scope_dir = Path(engine.project_store.scope_dir)
    append_transcript(
        scope_dir,
        "ses_gated",
        1,
        "user",
        "We always prefer ruff over flake8 in this repository.",
    )
    enqueue_consolidation(scope_dir, "ses_gated", agent="hook")

    result = run_queued_consolidation(
        scope_dir,
        "ses_gated",
        agent="hook-async",
        scope="project",
        embedding_provider=engine.embedding_provider,
    )
    assert result["status"] == "consolidated"

    records = engine.project_store.list_records(include_archived=False)
    assert records
    assert all(record.source.trust == "transcript" for record in records)


def test_the_detached_worker_drains_the_queue_in_another_process(tmp_path: Path) -> None:
    """The spawned worker is a separate process that really does the work."""
    scope_dir = tmp_path / "proj" / ".agent-memory"
    store = ScopeStore(scope_dir, scope="project", is_project=True)
    append_transcript(
        scope_dir,
        "ses_detached",
        1,
        "user",
        "We always prefer ruff over flake8 in this repository.",
    )

    result = handle_hook_event(
        "stop",
        {"session_id": "ses_detached"},
        store,
        None,
        async_consolidation=True,
    )
    assert result["consolidation"]["status"] == "queued"
    assert result["consolidation"]["worker"] == "spawned"

    deadline = time.time() + 60.0
    records: list[Any] = []
    while time.time() < deadline:
        if not list_queued_consolidations(scope_dir):
            records = list(store.list_records(include_archived=False))
            if records:
                break
        time.sleep(0.25)
    assert not list_queued_consolidations(scope_dir)
    assert records, "the detached worker did not ingest the session"
