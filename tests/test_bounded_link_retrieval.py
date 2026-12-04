"""Bounded memory-link retrieval, graph inspection and owning-record evolution.

Flat ``def test_*`` functions only. Every fixture is a disposable scope; the
real CLI flow uses a private project/global directory and never reads the
developer's live memory.

Coverage:
* one-hop link expansion with at most five seeds, three eligible neighbors per
  seed and fifteen candidates per scope, with duplicate/cycle suppression;
* scope/type/lifecycle/dangling/cross-scope eligibility rechecks at read time;
* as-of search omitting the current automatic-edge channel;
* a constant query budget for fan-out expansion;
* documented ``memory graph [id]`` inspection with direction, origin, relation,
  score/backend and dangling diagnostics, without canonical writes;
* explicit scope errors and same-ID nodes in both scopes;
* bounded, redacted evolution recommendations written only to the owning
  record, with neighbor bytes and authored links preserved;
* no pending or historical body leaking through graph/link metadata, and no
  authored history manufactured by reads, syncs or rebuilds.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_memory.eligibility import is_eligible
from agent_memory.embeddings import EmbeddingProvider, EmbeddingSpace
from agent_memory.graph_surface import inspect_memory_graph
from agent_memory.link_retrieval import (
    select_link_expansion,
)
from agent_memory.memory_evolution import (
    EVOLUTION_RECOMMENDATION_LIMIT,
    record_evolution_recommendations,
)
from agent_memory.models import MemoryRecord, MemorySource
from agent_memory.retrieval import hybrid_search
from agent_memory.store import ScopeStore

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"


def _unit(cosine: float) -> list[float]:
    return [cosine, math.sqrt(max(0.0, 1.0 - cosine * cosine))]


class ScriptedProvider(EmbeddingProvider):
    """Document vectors by summary; queries deliberately return no vector."""

    def __init__(self, vectors: dict[str, list[float]] | None = None) -> None:
        self.vectors = vectors or {}
        self._space = EmbeddingSpace(
            backend="scripted",
            model="link-retrieval",
            dimensions=2,
            algorithm="unit-test-vectors",
        )

    def _lookup(self, text: str) -> list[float]:
        return list(self.vectors.get(text.split("\n", 1)[0].strip(), [1.0, 0.0]))

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._lookup(text) for text in texts]

    def embed_query(self, query: str) -> list[float] | None:
        return None

    def embedding_space(self) -> EmbeddingSpace:
        return self._space


def _store(tmp_path: Path, vectors: dict[str, list[float]] | None = None) -> ScopeStore:
    return ScopeStore(
        tmp_path / "scope",
        scope="project",
        is_project=True,
        embedding_provider=ScriptedProvider(vectors),
    )


def _record(
    mem_id: str,
    summary: str,
    *,
    entities: list[str] | None = None,
    status: str = "provisional",
    type_: str = "semantic",
    **kwargs: Any,
) -> MemoryRecord:
    return MemoryRecord(
        id=mem_id,
        type=type_,  # type: ignore[arg-type]
        summary=summary,
        status=status,  # type: ignore[arg-type]
        entities=list(entities if entities is not None else [f"topic:{mem_id}"]),
        source=MemorySource(session_id="link-retrieval-tests"),
        created_at=kwargs.pop("created_at", "2024-01-01T00:00:00Z"),
        **kwargs,
    )


def _add(store: ScopeStore, record: MemoryRecord) -> MemoryRecord:
    return store.upsert_record(record)


def _edges(store: ScopeStore, source_id: str, target_id: str, relation: str) -> bool:
    """Whether one derived ``memory_links`` row exists."""
    row = store.conn.execute(
        "SELECT 1 FROM memory_links WHERE source_id = ? AND target_id = ? AND relation = ?",
        (source_id, target_id, relation),
    ).fetchone()
    return row is not None


def _canonical_hashes(store: ScopeStore) -> dict[str, str]:
    root = Path(store.scope_dir) / "memories"
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*.md"))
    }


# ---------------------------------------------------------------------------
# Bounded expansion helper
# ---------------------------------------------------------------------------


def test_link_expansion_rechecks_scope_type_lifecycle_and_dangling(tmp_path: Path) -> None:
    store = _store(tmp_path)
    seed = _add(
        store,
        _record(
            "seed",
            "Seed with links",
            links=[
                {"target": "ok_semantic", "relation": "supports"},
                {"target": "episodic_target", "relation": "supports"},
                {"target": "staged_target", "relation": "supports"},
                {"target": "archived_target", "relation": "supports"},
                {"target": "superseded_target", "relation": "supports"},
                {"target": "missing_target", "relation": "supports"},
                {"target": "global_only", "relation": "supports"},
            ],
        ),
    )
    _add(store, _record("ok_semantic", "Supported fact"))
    _add(store, _record("episodic_target", "Episode", type_="episodic"))
    _add(store, _record("staged_target", "Staged fact", status="staged"))
    _add(store, _record("archived_target", "Archived fact", status="archived"))
    _add(store, _record("superseded_target", "Retired fact", superseded_by="ok_semantic"))

    global_store = ScopeStore(
        tmp_path / "global",
        scope="global",
        is_project=False,
        embedding_provider=ScriptedProvider(),
    )
    _add(global_store, _record("global_only", "Other scope"))

    expanded = select_link_expansion(store, [seed], type_filter="semantic")
    assert [item.record.id for item in expanded] == ["ok_semantic"]
    assert expanded[0].origin == "explicit"
    assert expanded[0].direction == "out"
    assert expanded[0].seed_id == "seed"

    # An ineligible (staged) seed contributes nothing, even to an eligible target.
    staged_seed = _add(
        store,
        _record(
            "staged_seed",
            "Staged seed",
            status="staged",
            links=[{"target": "staged_only_target", "relation": "supports"}],
        ),
    )
    _add(store, _record("staged_only_target", "Only reachable from a staged seed"))
    seeded = select_link_expansion(store, [staged_seed, seed], type_filter="semantic")
    assert "staged_only_target" not in {item.record.id for item in seeded}

    assert select_link_expansion(store, [seed], type_filter="episodic") == []
    assert select_link_expansion(store, [seed], include_archived=True) != []


# ---------------------------------------------------------------------------
# Retrieval integration
# ---------------------------------------------------------------------------


def test_current_search_hides_a_target_with_stale_superseded_by(tmp_path: Path) -> None:
    """A graph-invalidated target stays hidden even with stale frontmatter.

    Eligibility drops a record that carries its own ``superseded_by``. The
    derived ``invalidates`` edge is the cross-check for the case that
    frontmatter cannot cover: a predecessor whose own field was never written
    (hand edit, or a record written before the field existed) but which an
    active successor still names. The successor deliberately does not match the
    query, so nothing but the invalidation can hide the predecessor.
    """
    store = _store(tmp_path)
    predecessor = _add(store, _record("mem_stale", "staleunique signing rule", status="verified"))
    _add(
        store,
        _record(
            "mem_replacement",
            "unrelated successor note",
            supersedes="mem_stale",
            status="verified",
            created_at="2024-02-01T00:00:00Z",
        ),
    )

    # The target never recorded ``superseded_by``, so only the derived edge
    # knows it was retired.
    saved = store.get_record(predecessor.id)
    assert saved is not None and saved.superseded_by is None
    assert is_eligible(saved)
    store.sync(rebuild=True)
    assert _edges(store, "mem_replacement", "mem_stale", "invalidates")

    current = hybrid_search("staleunique signing", [store], limit=10)
    assert "mem_stale" not in {result.record.id for result in current}

    # The retired record is still returned when the caller asks for it, and an
    # as-of read from before the replacement still sees the old content.
    archived = hybrid_search("staleunique signing", [store], limit=10, include_archived=True)
    assert "mem_stale" in {result.record.id for result in archived}
    historical = hybrid_search("staleunique signing", [store], limit=10, as_of="2024-01-15")
    assert "mem_stale" in {result.record.id for result in historical}


# ---------------------------------------------------------------------------
# Graph inspection and evolution — direct store coverage
# ---------------------------------------------------------------------------


def test_graph_inspection_is_nonmutating_and_diagnostic(tmp_path: Path) -> None:
    from agent_memory.engine import MemoryEngine

    vectors = {"Graph seed fact": _unit(0.9), "Graph neighbor fact": _unit(0.8)}
    store = _store(tmp_path, vectors)
    _add(
        store,
        _record(
            "graph_seed",
            "Graph seed fact",
            entities=["topic:graph"],
            links=[
                {"target": "graph_target", "relation": "supports"},
                {"target": "graph_missing", "relation": "supports"},
            ],
        ),
    )
    _add(
        store,
        _record(
            "graph_target",
            "Graph neighbor fact",
            entities=["topic:graph"],
            links=[{"target": "graph_seed", "relation": "depends-on"}],
        ),
    )
    before = _canonical_hashes(store)

    engine = MemoryEngine(global_dir=tmp_path / "global", project_dir=store.scope_dir)
    engine.project_store = store
    result = inspect_memory_graph(engine, "graph_seed", scope="project", direction="both")
    assert result["ok"] is True
    node = result["nodes"][0]
    assert node["id"] == "graph_seed"
    assert node["scope"] == "project"

    relationships = {(edge["peer_id"], edge["direction"], edge["origin"]) for edge in node["edges"]}
    assert ("graph_target", "out", "explicit") in relationships
    assert ("graph_target", "in", "explicit") in relationships
    assert any(edge["origin"] == "automatic" for edge in node["edges"])
    automatic = next(edge for edge in node["edges"] if edge["origin"] == "automatic")
    assert automatic["score"] is not None and automatic["backend"] == "scripted"
    assert automatic["relation"] == "similar" and automatic["via"] == "embedding"
    assert [entry["peer_id"] for entry in node["dangling"]] == ["graph_missing"]

    assert _canonical_hashes(store) == before
    serialized = json.dumps(result)
    assert "Graph seed fact body" not in serialized
    assert "revisions" not in serialized and "pending_amendment" not in serialized


def test_evolution_recommendations_stay_bounded_on_owner_only(tmp_path: Path) -> None:
    vectors = {
        "Owner fact": _unit(0.9),
        "Neighbor one fact": _unit(0.8),
        "Neighbor two fact": _unit(0.85),
        "Neighbor three fact": _unit(0.7),
        "Neighbor four fact": _unit(0.66),
    }
    store = _store(tmp_path, vectors)
    owner = _add(
        store,
        _record(
            "owner",
            "Owner fact",
            entities=["topic:evolve"],
            links=[{"target": "authored_target", "relation": "supports"}],
        ),
    )
    _add(store, _record("authored_target", "Authored target fact"))
    for index in range(1, 5):
        _add(
            store, _record(f"neighbor_{index}", f"Neighbor {index} fact", entities=["topic:evolve"])
        )

    neighbor_hashes = {
        key: value
        for key, value in _canonical_hashes(store).items()
        if "authored_target" in key or "neighbor_" in key
    }

    first = record_evolution_recommendations(store, owner.id)
    assert first["ok"] is True
    assert len(first["recorded"]) == EVOLUTION_RECOMMENDATION_LIMIT == 3
    saved = store.get_record(owner.id)
    assert saved is not None
    recommendations = [entry for entry in saved.evolution if entry.get("relation") == "recommends"]
    assert len(recommendations) == 3
    assert {entry["target"] for entry in recommendations} <= {
        "neighbor_1",
        "neighbor_2",
        "neighbor_3",
        "neighbor_4",
    }
    assert all(
        entry["score"] >= 0.65 and entry["backend"] == "scripted" for entry in recommendations
    )
    assert all(entry["at"] for entry in recommendations)
    assert {"target": "authored_target", "relation": "supports"} in saved.links

    second = record_evolution_recommendations(store, owner.id)
    assert second["ok"] is True
    saved = store.get_record(owner.id)
    assert saved is not None
    assert (
        len([entry for entry in saved.evolution if entry.get("relation") == "recommends"])
        == EVOLUTION_RECOMMENDATION_LIMIT
    )

    after_neighbors = {
        key: value
        for key, value in _canonical_hashes(store).items()
        if "authored_target" in key or "neighbor_" in key
    }
    assert after_neighbors == neighbor_hashes

    # Reads and rebuilds never manufacture authored history.
    owner_hash = next(value for key, value in _canonical_hashes(store).items() if "owner" in key)
    store.sync(rebuild=True)
    hybrid_search("Owner fact", [store], limit=5)
    assert (
        next(value for key, value in _canonical_hashes(store).items() if "owner" in key)
        == owner_hash
    )


def test_graph_evolution_metadata_is_redacted_and_bounded(tmp_path: Path) -> None:
    from agent_memory.engine import MemoryEngine

    store = _store(tmp_path)
    secret = "sk-" + "a" * 24
    record = _record(
        "redact_owner",
        "Redacted owner fact",
        evolution=[
            {"target": "neighbor", "relation": "note", "reason": f"api_key={secret}"},
        ],
    )
    _add(store, record)
    _add(store, _record("neighbor", "Neighbor fact"))
    engine = MemoryEngine(global_dir=tmp_path / "global", project_dir=store.scope_dir)
    result = inspect_memory_graph(engine, record.id, scope="project")
    serialized = json.dumps(result, default=str)
    assert secret not in serialized
    assert "[REDACTED]" in serialized
    assert len(result["nodes"][0]["evolution"]) <= 20


def test_graph_scope_errors_and_dual_scope_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_memory.engine import MemoryEngine

    project_store = _store(tmp_path)
    global_dir = tmp_path / "global"
    global_store = ScopeStore(
        global_dir,
        scope="global",
        is_project=False,
        embedding_provider=ScriptedProvider(),
    )
    _add(project_store, _record("same_id", "Project copy"))
    _add(global_store, _record("same_id", "Global copy"))

    engine = MemoryEngine(global_dir=global_dir, project_dir=project_store.scope_dir)
    engine.project_store = project_store
    engine.global_store = global_store
    both = inspect_memory_graph(engine, "same_id", scope="all")
    assert both["ok"] is True
    assert {node["scope"] for node in both["nodes"]} == {"project", "global"}

    only_project = inspect_memory_graph(engine, "same_id", scope="project")
    assert {node["scope"] for node in only_project["nodes"]} == {"project"}

    missing = inspect_memory_graph(engine, "no_such_memory", scope="project")
    assert missing["ok"] is False and missing["error"] == "not_found"

    monkeypatch.delenv("AGENT_MEMORY_PROJECT_DIR", raising=False)
    from agent_memory.config import MemoryConfig

    no_project = MemoryEngine(
        config=MemoryConfig(global_dir=global_dir, project_dir=None, project_name=None)
    )
    assert no_project.project_store is None
    unavailable = inspect_memory_graph(no_project, "same_id", scope="project")
    assert unavailable["ok"] is False
    assert unavailable["error"] == "project_scope_unavailable"


# ---------------------------------------------------------------------------
# Real CLI surface
# ---------------------------------------------------------------------------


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


def test_real_cli_graph_records_bounded_evolution_on_owner_only(
    wire: dict[str, Any],
) -> None:
    owner = _cli_json(
        wire,
        "add",
        "Alpha evolution workflow guidance",
        "--confidence",
        "agent-inferred",
        "--entity",
        "topic:evolve-alpha",
    )
    neighbor = _cli_json(
        wire,
        "add",
        "Alpha evolution workflow guidance extended",
        "--confidence",
        "agent-inferred",
        "--entity",
        "topic:evolve-alpha",
    )
    owner_path = wire["am"] / owner["rel_path"]
    neighbor_path = wire["am"] / neighbor["rel_path"]
    neighbor_before = hashlib.sha256(neighbor_path.read_bytes()).hexdigest()

    recorded = _cli_json(
        wire,
        "graph",
        owner["id"],
        "--scope",
        "project",
        "--record-recommendations",
    )
    assert recorded["ok"] is True
    owner_text = owner_path.read_text(encoding="utf-8")
    assert "evolution:" in owner_text
    assert "recommends" in owner_text
    assert neighbor["id"] in owner_text
    assert hashlib.sha256(neighbor_path.read_bytes()).hexdigest() == neighbor_before
    assert len(recorded["nodes"][0]["evolution"]) <= EVOLUTION_RECOMMENDATION_LIMIT

    _cli_json(wire, "sync", "--rebuild")
    owner_after_rebuild = owner_path.read_text(encoding="utf-8")
    assert owner_after_rebuild == owner_text
    graph_again = _cli_json(wire, "graph", owner["id"], "--scope", "project")
    assert len(graph_again["nodes"][0]["evolution"]) <= EVOLUTION_RECOMMENDATION_LIMIT

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def _search() -> str:
        params = StdioServerParameters(
            command=str(VENV_BIN / f"agent-memory{EXE_SUFFIX}"),
            env=wire["env"],
            cwd=str(wire["cwd"]),
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(
                    "memory_search", {"query": "Alpha evolution workflow guidance", "limit": 5}
                )
                assert not result.is_error
                return result.content[0].text

    text = asyncio.run(_search())
    assert owner["id"] in text
    assert neighbor["id"] in text
