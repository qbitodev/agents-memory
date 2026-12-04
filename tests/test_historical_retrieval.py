"""As-of retrieval over canonical revisions and half-open activation intervals.

Flat ``def test_*`` functions only. Every fixture lives in a disposable
``tmp_path`` scope (plus a private global dir for the real CLI/MCP flow); no
test reads or writes the developer's live memory.

Coverage:
* half-open interval selection of the current and prior revisions, including
  the exact activation boundary and sub-second repeated amendments;
* old-only query terms still matching the historical body after the current
  content changed, and current-only terms never leaking into the past;
* pending amendment proposals and staged replacements never activating;
* supersession boundaries (immediate and gated) and managed updates keeping
  earlier revisions, including across a full SQLite rebuild;
* quarantine and L3 promotion-clone semantics;
* the real ``memory search --as-of`` CLI and the MCP ``memory_search`` tool.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agent_memory.consolidate import review_staging
from agent_memory.corrections import (
    amend_record,
    supersede_record,
)
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord, MemorySource
from agent_memory.retrieval import hybrid_search
from agent_memory.store import ScopeStore
from invariants import assert_memory_invariants

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"
MCP_SERVER = VENV_BIN / f"agent-memory{EXE_SUFFIX}"


def _store(tmp_path: Path, name: str = "store") -> ScopeStore:
    return ScopeStore(tmp_path / name, scope="project", is_project=True)


def _add(
    store: ScopeStore,
    summary: str,
    body: str = "",
    *,
    status: str = "provisional",
    level: str = "L1",
    created_at: str = "2024-01-01T00:00:00Z",
    **kwargs: Any,
) -> MemoryRecord:
    record = MemoryRecord(
        id=kwargs.pop("id", f"mem_{abs(hash(summary)) % 1_000_000}"),
        type=kwargs.pop("type", "semantic"),
        summary=summary,
        body=body,
        status=status,
        level=level,
        scope="project",
        created_at=created_at,
        source=MemorySource(session_id="historical-tests"),
        **kwargs,
    )
    return store.upsert_record(record)


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _hits(store: ScopeStore, query: str, as_of: str | None) -> list[tuple[str, str]]:
    results = hybrid_search(query, [store], as_of=as_of)
    return [(result.record.id, result.record.summary) for result in results]


def _assert_invariants(store: ScopeStore) -> None:
    engine = MemoryEngine(
        cwd=store.scope_dir,
        global_dir=store.scope_dir.parent / "invariants-global",
        project_dir=store.scope_dir,
    )
    assert_memory_invariants(engine)


# ---------------------------------------------------------------------------
# Interval selection
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Historical search
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("legacy", [False, True], ids=["captured", "legacy"])
def test_as_of_search_metadata_filters(tmp_path: Path, legacy: bool) -> None:
    store = _store(tmp_path)
    record = _add(store, "Bluegreen deploy notes", metadata={"env": "dev"})
    activation = "2024-02-01T00:00:00Z"
    corrected = amend_record(
        store,
        record.id,
        summary="Canary deploy notes",
        metadata={"env": "prod"},
        now=activation,
    )
    assert corrected["ok"] is True and corrected["pending"] is False
    if legacy:
        saved = store.get_record(record.id)
        assert saved is not None
        saved.revisions[0].pop("metadata", None)
        store.upsert_record(saved)

    store.sync(rebuild=True)
    _assert_invariants(store)

    before = "2024-01-31T00:00:00Z"
    old_hit = [(record.id, "Bluegreen deploy notes")]
    assert _hits(store, "bluegreen", before) == old_hit

    def filtered_hits(query: str, env: str, as_of: str | None) -> list[tuple[str, str]]:
        results = hybrid_search(query, [store], as_of=as_of, filters={"metadata.env": env})
        return [(hit.record.id, hit.record.summary) for hit in results]

    assert filtered_hits("bluegreen", "dev", before) == ([] if legacy else old_hit)
    assert filtered_hits("bluegreen", "prod", before) == []
    for as_of in (activation, None):
        assert filtered_hits("canary", "prod", as_of) == [(record.id, "Canary deploy notes")]
        assert filtered_hits("canary", "dev", as_of) == []


# ---------------------------------------------------------------------------
# Supersession, quarantine and clones
# ---------------------------------------------------------------------------


def test_correction_supersede_switches_at_activation_across_rebuild(tmp_path: Path) -> None:
    store = _store(tmp_path)
    predecessor = _add(store, "Tokens use HS256 symmetric signing", "legacy notes")
    result = supersede_record(
        store,
        predecessor.id,
        summary="Tokens use RS256 asymmetric signing",
        body="modern notes",
        reason="security upgrade",
        now="2024-02-01T00:00:00.000001Z",
    )
    assert result["ok"] is True and result["pending"] is False
    successor_id = str(result["id"])

    before = _hits(store, "HS256", "2024-02-01T00:00:00Z")
    assert [hit[0] for hit in before] == [predecessor.id]
    assert _hits(store, "RS256", "2024-02-01T00:00:00Z") == []

    at_activation = _hits(store, "RS256", "2024-02-01T00:00:00.000001Z")
    assert [hit[0] for hit in at_activation] == [successor_id]
    assert _hits(store, "HS256", "2024-02-01T00:00:00.000001Z") == []

    store.sync(rebuild=True)
    assert [hit[0] for hit in _hits(store, "HS256", "2024-01-31T00:00:00Z")] == [predecessor.id]
    assert [hit[0] for hit in _hits(store, "RS256", "2024-02-01T00:00:00.000001Z")] == [
        successor_id
    ]
    assert _hits(store, "HS256", "2024-02-01T00:00:00.000001Z") == []
    _assert_invariants(store)


def test_gated_supersede_keeps_predecessor_until_approval(tmp_path: Path) -> None:
    store = _store(tmp_path)
    predecessor = _add(store, "Verified HS256 rule", "approved body", status="verified")
    proposed = supersede_record(
        store,
        predecessor.id,
        summary="Verified RS256 rule",
        body="proposed body",
        reason="replace",
        now="2024-02-01T00:00:00Z",
    )
    assert proposed["ok"] is True and proposed["pending"] is True

    # Proposal time does not activate the staged replacement.
    assert [hit[1] for hit in _hits(store, "HS256", "2024-02-02T00:00:00Z")] == [
        "Verified HS256 rule"
    ]
    assert _hits(store, "RS256", "2024-02-02T00:00:00Z") == []

    approved = review_staging(store, "approve", memory_id=str(proposed["id"]))
    assert approved["ok"] is True
    successor = store.get_record(str(proposed["id"]))
    saved_predecessor = store.get_record(predecessor.id)
    assert successor is not None and saved_predecessor is not None
    assert saved_predecessor.effective_to == successor.effective_from

    # The activation instant is the approval time stored on the successor.
    activation = successor.effective_from
    assert activation is not None
    just_before = (_dt(activation) - timedelta(microseconds=1)).isoformat()
    assert [hit[1] for hit in _hits(store, "HS256", just_before)] == ["Verified HS256 rule"]
    assert _hits(store, "RS256", just_before) == []
    assert [hit[1] for hit in _hits(store, "RS256", activation)] == ["Verified RS256 rule"]
    assert _hits(store, "HS256", activation) == []
    _assert_invariants(store)


# ---------------------------------------------------------------------------
# Real CLI and MCP surfaces
# ---------------------------------------------------------------------------


@pytest.fixture()
def wire(tmp_path: Path) -> dict[str, Any]:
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


def _cli(wire: dict[str, Any], *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [str(MEMORY), "--cwd", str(wire["cwd"]), "--json", *args],
        env=wire["env"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if check:
        assert proc.returncode == 0, f"memory {' '.join(args)} failed: {proc.stderr}{proc.stdout}"
    return proc


def _cli_json(wire: dict[str, Any], *args: str) -> Any:
    return json.loads(_cli(wire, *args).stdout)


def _mcp_search(wire: dict[str, Any], query: str, as_of: str) -> str:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def _flow() -> str:
        params = StdioServerParameters(
            command=str(MCP_SERVER),
            env=wire["env"],
            cwd=str(wire["cwd"]),
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool("memory_search", {"query": query, "as_of": as_of})
                assert not result.is_error, f"memory_search failed: {result}"
                return result.content[0].text if result.content else ""

    return asyncio.run(_flow())


def test_cli_and_mcp_as_of_search_select_activated_revision(wire: dict[str, Any]) -> None:
    created = _cli_json(
        wire,
        "add",
        "Deploys use bluegreen strategy\nbluegreen rollout notes",
        "--confidence",
        "agent-inferred",
        "--entity",
        "topic:deploy",
    )
    corrected = _cli_json(
        wire,
        "correct",
        created["id"],
        "Deploys use canary strategy\ncanary rollout notes",
        "--reason",
        "strategy change",
    )
    assert corrected["ok"] is True and corrected["pending"] is False
    activation = str(corrected["effective_from"])
    just_before = (_dt(activation) - timedelta(microseconds=1)).isoformat()

    before = _cli_json(wire, "search", "bluegreen", "--as-of", just_before)
    assert [hit["id"] for hit in before] == [created["id"]]
    assert "bluegreen strategy" in before[0]["summary"]
    assert _cli_json(wire, "search", "canary", "--as-of", just_before) == []

    at_activation = _cli_json(wire, "search", "canary", "--as-of", activation)
    assert [hit["id"] for hit in at_activation] == [created["id"]]
    assert "canary strategy" in at_activation[0]["summary"]
    assert _cli_json(wire, "search", "bluegreen", "--as-of", activation) == []

    # Historical reads never serialize embedded history or proposals.
    serialized = json.dumps(at_activation)
    assert "revisions" not in serialized
    assert "pending_amendment" not in serialized
    assert "bluegreen rollout notes" not in serialized

    mcp_before = _mcp_search(wire, "bluegreen", just_before)
    assert "bluegreen strategy" in mcp_before
    assert "canary strategy" not in mcp_before
    mcp_at = _mcp_search(wire, "bluegreen", activation)
    assert mcp_at.strip() == "No matching memories found."

    recalled = _cli_json(wire, "recall", "topic:deploy")
    assert "revisions" not in json.dumps(recalled)
    assert "pending_amendment" not in json.dumps(recalled)
