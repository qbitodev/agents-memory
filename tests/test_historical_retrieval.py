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
    apply_managed_content_change,
    approve_pending_amendment,
    supersede_record,
)
from agent_memory.engine import MemoryEngine
from agent_memory.history import select_revision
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


def test_select_revision_uses_half_open_activation_boundary(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = _add(store, "Original wording", "original body")
    amend_record(
        store,
        record.id,
        summary="Corrected wording",
        body="corrected body",
        reason="fix",
        now="2024-02-01T00:00:00.000001Z",
    )
    saved = store.get_record(record.id)
    assert saved is not None

    before = select_revision(saved, _dt("2024-02-01T00:00:00Z"))
    at = select_revision(saved, _dt("2024-02-01T00:00:00.000001Z"))
    later = select_revision(saved, _dt("2024-03-01T00:00:00Z"))

    assert before is not None and before.is_current is False
    assert before.record.summary == "Original wording"
    assert before.record.body == "original body"
    assert before.revision == 1

    assert at is not None and at.is_current is True
    assert at.record.summary == "Corrected wording"
    assert at.record.body == "corrected body"

    assert later is not None and later.record.summary == "Corrected wording"

    # Before creation the record simply did not exist yet.
    assert select_revision(saved, _dt("2023-12-31T23:59:59Z")) is None


def test_select_revision_chooses_correct_link_in_repeated_amendments(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = _add(store, "First")
    amend_record(store, record.id, summary="Second", now="2024-02-01T00:00:00.000001Z")
    amend_record(store, record.id, summary="Third", now="2024-02-01T00:00:00.000002Z")
    saved = store.get_record(record.id)
    assert saved is not None

    assert select_revision(saved, _dt("2024-01-15T00:00:00Z")).record.summary == "First"  # type: ignore[union-attr]
    assert (
        select_revision(saved, _dt("2024-02-01T00:00:00.000001Z")).record.summary == "Second"  # type: ignore[union-attr]
    )
    assert (
        select_revision(saved, _dt("2024-02-01T00:00:00.000002Z")).record.summary == "Third"  # type: ignore[union-attr]
    )
    # Between the two activations the second revision is still the valid one.
    assert (
        select_revision(saved, _dt("2024-02-01T00:00:00.0000015Z")).record.summary == "Second"  # type: ignore[union-attr]
    )


# ---------------------------------------------------------------------------
# Historical search
# ---------------------------------------------------------------------------


def test_historical_search_matches_old_content_after_current_changes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = _add(store, "Deploys use bluegreen strategy", "bluegreen rollout notes")
    amend_record(
        store,
        record.id,
        summary="Deploys use canary strategy",
        body="canary rollout notes",
        reason="strategy change",
        now="2024-02-01T00:00:00Z",
    )

    # Current-only FTS is clean: the old body no longer matches lexically.
    current_old = hybrid_search("bluegreen", [store])
    assert all("fts" not in result.matched_channels for result in current_old)
    assert [hit[1] for hit in _hits(store, "canary", None)] == ["Deploys use canary strategy"]

    before = _hits(store, "bluegreen", "2024-01-31T00:00:00Z")
    assert [hit[0] for hit in before] == [record.id]
    assert before[0][1] == "Deploys use bluegreen strategy"

    # The future revision's body never leaks into the past.
    assert _hits(store, "canary", "2024-01-31T00:00:00Z") == []

    at_activation = _hits(store, "canary", "2024-02-01T00:00:00Z")
    assert [hit[0] for hit in at_activation] == [record.id]
    assert at_activation[0][1] == "Deploys use canary strategy"
    assert _hits(store, "bluegreen", "2024-02-01T00:00:00Z") == []

    _assert_invariants(store)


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


def test_historical_search_entity_terms_use_selected_revision(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = _add(
        store,
        "Auth uses symmetric signing",
        entities=["path:auth_legacy.py"],
    )
    amend_record(
        store,
        record.id,
        summary="Auth uses asymmetric signing",
        entities=["path:auth_modern.py"],
        reason="rotate keys",
        now="2024-02-01T00:00:00Z",
    )

    old_entity = _hits(store, "auth_legacy.py", "2024-01-31T00:00:00Z")
    assert [hit[0] for hit in old_entity] == [record.id]
    assert old_entity[0][1] == "Auth uses symmetric signing"

    assert _hits(store, "auth_modern.py", "2024-01-31T00:00:00Z") == []
    assert [hit[0] for hit in _hits(store, "auth_modern.py", "2024-02-01T00:00:00Z")] == [record.id]


def test_pending_proposal_never_activates_historical_content(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = _add(store, "Approved bluegreen rule", "keep bluegreen", status="verified")
    proposed = amend_record(
        store,
        record.id,
        summary="Proposed canary rule",
        body="switch to canary",
        reason="proposed change",
        now="2024-02-01T00:00:00Z",
    )
    assert proposed["ok"] is True and proposed["pending"] is True

    # After proposal creation the approved revision is still the valid one.
    after_proposal = _hits(store, "bluegreen", "2024-02-01T00:00:01Z")
    assert [hit[1] for hit in after_proposal] == ["Approved bluegreen rule"]
    assert _hits(store, "canary", "2024-02-01T00:00:01Z") == []

    approved = approve_pending_amendment(
        store,
        record.id,
        now="2024-03-01T00:00:00Z",
    )
    assert approved["ok"] is True

    # Immediately before approval the proposal has still not activated.
    assert [hit[1] for hit in _hits(store, "bluegreen", "2024-02-28T00:00:00Z")] == [
        "Approved bluegreen rule"
    ]
    assert _hits(store, "canary", "2024-02-28T00:00:00Z") == []

    activated = _hits(store, "canary", "2024-03-01T00:00:00Z")
    assert [hit[1] for hit in activated] == ["Proposed canary rule"]
    assert _hits(store, "bluegreen", "2024-03-01T00:00:00Z") == []

    _assert_invariants(store)


def test_repeated_amendments_and_managed_update_survive_rebuild(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = _add(store, "Alpha wording", "body one")
    amend_record(
        store,
        record.id,
        summary="Beta wording",
        body="body two",
        now="2024-02-01T00:00:00.000001Z",
    )
    apply_managed_content_change(
        store,
        record.id,
        summary="Gamma wording",
        body="body three",
        reason="managed merge",
        now="2024-02-01T00:00:00.000002Z",
    )

    store.sync(rebuild=True)
    reloaded = store.get_record(record.id)
    assert reloaded is not None
    assert reloaded.version == 3
    assert [entry["summary"] for entry in reloaded.revisions] == ["Alpha wording", "Beta wording"]

    assert [hit[1] for hit in _hits(store, "Alpha", "2024-01-15T00:00:00Z")] == ["Alpha wording"]
    assert [hit[1] for hit in _hits(store, "Beta", "2024-02-01T00:00:00.000001Z")] == [
        "Beta wording"
    ]
    assert [hit[1] for hit in _hits(store, "Gamma", "2024-02-01T00:00:00.000002Z")] == [
        "Gamma wording"
    ]
    assert _hits(store, "Gamma", "2024-02-01T00:00:00.0000015Z") == []
    _assert_invariants(store)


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


def test_staged_and_clone_records_preserve_quarantine_semantics(tmp_path: Path) -> None:
    store = _store(tmp_path)
    source = _add(store, "Promotable rule for deploys", "deploy body")
    _add(
        store,
        "Quarantined deploy override bluegreen",
        "never activate this",
        status="staged",
        id="mem_quarantined",
    )
    # An approved L3 promotion clone also carries ``supersedes`` but is not a
    # correction replacement, so it must not close its source's interval.
    clone = _add(
        store,
        "Promotable rule in core",
        "deploy body",
        status="verified",
        level="L3",
        id="mem_clone",
        supersedes=source.id,
        created_at="2024-02-01T00:00:00Z",
    )
    assert clone.supersedes == source.id

    staged_hits = _hits(store, "bluegreen", "2024-06-01T00:00:00Z")
    assert staged_hits == []

    saved_source = store.get_record(source.id)
    assert saved_source is not None
    assert select_revision(saved_source, _dt("2024-06-01T00:00:00Z")) is not None
    assert saved_source.superseded_by is None

    clone_only = _hits(store, "core", "2024-06-01T00:00:00Z")
    assert [hit[0] for hit in clone_only] == [clone.id]
    assert clone_only[0][1] == "Promotable rule in core"


def test_historical_scan_reads_the_scope_in_one_batch(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ids: set[str] = set()
    for index in range(8):
        record = _add(store, f"Batch item {index} bluegreen")
        ids.add(record.id)
        amend_record(
            store,
            record.id,
            summary=f"Batch item {index} canary",
            reason="batch",
            now=f"2024-02-01T00:00:0{index}.000001Z",
        )
    store.sync()

    with store.count_queries(max_queries=15, max_n_plus_one=3) as counter:
        results = hybrid_search("bluegreen", [store], as_of="2024-01-15T00:00:00Z")
    assert {result.record.id for result in results} == ids
    # One canonical-record batch plus bounded sync bookkeeping; never a query
    # per record/revision.
    assert counter.count <= 15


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


def test_engine_search_as_of_does_not_leak_current_status(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    (project / ".git").mkdir(parents=True)
    engine = MemoryEngine(cwd=project, global_dir=tmp_path / "global")
    assert engine.project_store is not None
    added = engine.add(
        content="Bluegreen deploy notes",
        type="semantic",
        entities=["topic:deploy"],
        confidence="agent-inferred",
    )
    corrected = engine.correct(
        added.id,
        content="Canary deploy notes\nswitch strategy",
        reason="change",
    )
    assert corrected["ok"] is True and corrected["pending"] is False
    activation = str(corrected["effective_from"])
    just_before = (_dt(activation) - timedelta(microseconds=1)).isoformat()

    earlier = engine.search("Bluegreen", as_of=just_before)
    assert [result.record.id for result in earlier] == [added.id]
    assert earlier[0].record.summary == "Bluegreen deploy notes"
    assert engine.search("Bluegreen", as_of=activation) == []
    assert [result.record.id for result in engine.search("Canary", as_of=activation)] == [added.id]

    engine.project_store.sync(rebuild=True)
    rebuilt = engine.search("Bluegreen", as_of=just_before)
    assert [result.record.id for result in rebuilt] == [added.id]
    assert rebuilt[0].record.summary == "Bluegreen deploy notes"
    assert engine.search("Bluegreen", as_of=activation) == []
    assert_memory_invariants(engine)
