"""Canonical memory links and derived embedding-neighbor edges.

Flat ``def test_*`` functions only. Every fixture lives in a disposable
``tmp_path`` scope (plus a private global dir for the real CLI/MCP flow); no
test reads or writes the developer's live memory.

Coverage:
* canonical explicit link/evolution frontmatter round-trips and public
  projection compatibility;
* same-scope memory-ID wikilink parsing with inline/fenced code exclusions,
  dangling authored links and direction preservation;
* automatic neighbors from real compatible embeddings: shared normalized
  entity, exact cosine threshold, deterministic cosine-then-ID ordering and
  a maximum of three;
* eligibility, cross-scope, self, invalid-dimension, nonfinite, zero-vector
  and missing-shared-entity controls;
* recomputation after content, entity, membership, lifecycle, deletion and
  effective-provider changes, including replacement selections for other
  sources;
* incremental sync/full rebuild convergence with unchanged canonical bytes;
* a constant-query-budget guard;
* a real CLI sync/rebuild flow plus real MCP stdio retrieval.
"""

from __future__ import annotations

import math
import os
import sqlite3
from operator import mul
from pathlib import Path
from typing import Any

import pytest
from tests.invariants import assert_memory_invariants

from agent_memory import embedding_index, embedding_preparation, memory_links
from agent_memory.config import MemoryConfig
from agent_memory.embeddings import EmbeddingProvider, EmbeddingSpace
from agent_memory.engine import MemoryEngine
from agent_memory.memory_links import replace_explicit_links
from agent_memory.models import MemoryRecord, MemorySource
from agent_memory.store import ScopeStore

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"
MCP_SERVER = VENV_BIN / f"agent-memory{EXE_SUFFIX}"

SOURCE_ENTITY = "topic:link-source"


def _unit(cosine: float) -> list[float]:
    """Two-dimensional unit vector whose cosine to ``[1, 0]`` is ``cosine``."""
    return [cosine, math.sqrt(max(0.0, 1.0 - cosine * cosine))]


class ScriptedProvider(EmbeddingProvider):
    """Deterministic provider keyed by a record's first summary line.

    The tests can therefore express exact cosines, ties and unusable vectors
    without depending on the hash feature space. ``embedding_space`` reports
    the identity that actually produced the vectors.
    """

    def __init__(
        self,
        vectors: dict[str, list[float]],
        *,
        backend: str = "scripted",
        model: str = "fixed-vectors",
        dimensions: int = 2,
    ) -> None:
        self.vectors = vectors
        self.dimensions = dimensions
        self._space = EmbeddingSpace(
            backend=backend,
            model=model,
            dimensions=dimensions,
            algorithm="unit-test-vectors",
        )

    def _lookup(self, text: str) -> list[float]:
        first = text.split("\n", 1)[0].strip()
        return list(self.vectors.get(first, [0.0, 1.0]))

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._lookup(text) for text in texts]

    def embed_query(self, query: str) -> list[float] | None:
        return self._lookup(query)

    def embedding_space(self) -> EmbeddingSpace:
        return self._space


def _store(
    tmp_path: Path,
    vectors: dict[str, list[float]],
    *,
    name: str = "scope",
    backend: str = "scripted",
    dimensions: int = 2,
) -> ScopeStore:
    provider = ScriptedProvider(vectors, backend=backend, dimensions=dimensions)
    return ScopeStore(
        tmp_path / name,
        scope="project",
        is_project=True,
        embedding_provider=provider,
    )


def _record(
    mem_id: str,
    summary: str,
    *,
    entities: list[str] | None = None,
    body: str = "",
    status: str = "provisional",
    scope: str = "project",
    **kwargs: Any,
) -> MemoryRecord:
    return MemoryRecord(
        id=mem_id,
        type=kwargs.pop("type", "semantic"),
        summary=summary,
        body=body,
        status=status,  # type: ignore[arg-type]
        scope=scope,  # type: ignore[arg-type]
        entities=list(entities if entities is not None else [SOURCE_ENTITY]),
        source=MemorySource(session_id="link-tests"),
        created_at=kwargs.pop("created_at", "2024-01-01T00:00:00Z"),
        **kwargs,
    )


def _add(store: ScopeStore, record: MemoryRecord) -> MemoryRecord:
    return store.upsert_record(record)


def _edge_rows(
    store: ScopeStore,
    *,
    origins: tuple[str, ...] | None = None,
) -> list[tuple[Any, ...]]:
    sql = (
        "SELECT source_id, target_id, relation, origin, via, score, backend, model, "
        "dimensions, algorithm, space_key, source_fingerprint, target_fingerprint, "
        "dangling FROM memory_links"
    )
    params: tuple[Any, ...] = ()
    if origins:
        placeholders = ",".join("?" for _ in origins)
        sql += f" WHERE origin IN ({placeholders})"
        params = origins
    sql += " ORDER BY origin, source_id, target_id, relation"
    return [tuple(row) for row in store.conn.execute(sql, params).fetchall()]


def _neighbor_ids(store: ScopeStore, source_id: str) -> list[str]:
    return [row["target_id"] for row in store.get_automatic_neighbors(source_id)]


# ---------------------------------------------------------------------------
# Canonical fields and wikilink parsing
# ---------------------------------------------------------------------------


def test_canonical_links_and_evolution_round_trip_without_public_leak(
    tmp_path: Path,
) -> None:
    vectors = {"Linked fact": _unit(0.9), "Target fact": _unit(0.1)}
    store = _store(tmp_path, vectors)
    target = _add(store, _record("mem_target", "Target fact"))
    source = _record(
        "mem_source",
        "Linked fact",
        body="Body mentions [[mem_target]].",
        links=[
            {"target": "mem_target", "relation": "supports"},
            {"target": "mem_target", "relation": "supports"},
        ],
        evolution=[{"target": "mem_target", "relation": "derived-from", "reason": "merged"}],
    )
    saved = _add(store, source)
    assert saved.id == source.id

    markdown = (store.scope_dir / source.rel_path).read_text(encoding="utf-8")
    assert "links:" in markdown and "evolution:" in markdown
    reparsed = MemoryRecord.from_markdown(markdown, rel_path=source.rel_path)
    assert reparsed.links == [
        {"target": "mem_target", "relation": "supports"},
        {"target": "mem_target", "relation": "supports"},
    ]
    assert reparsed.evolution[0]["relation"] == "derived-from"

    # The public/frontmatter projection used by recall keeps its legacy shape
    # unless history is explicitly requested.
    assert "links" not in reparsed.to_frontmatter_dict()
    assert reparsed.to_frontmatter_dict(include_history=True)["links"]
    assert target.id == "mem_target"


# ---------------------------------------------------------------------------
# Automatic neighbor selection
# ---------------------------------------------------------------------------


def test_automatic_threshold_preserves_legacy_rounding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The legacy cosine is exactly 0.65, but replacing its dot product with
    # sumprod would round down to 0.6499999999999999 on Python 3.12.
    source = [-0.9861627754704552, 0.16577991517795101]
    target = [-0.7669876325455665, -0.6416618825535354]
    denom = math.sqrt(sum(map(mul, source, source))) * math.sqrt(sum(map(mul, target, target)))
    legacy_score = sum(map(mul, source, target)) / denom
    assert legacy_score == memory_links.AUTOMATIC_THRESHOLD

    provider = ScriptedProvider({"Source fact": source, "Target fact": target})
    monkeypatch.setattr("agent_memory.engine.get_embedding_provider", lambda _config: provider)
    engine = MemoryEngine(
        cwd=tmp_path, project_dir=tmp_path / "project", global_dir=tmp_path / "global"
    )
    store = engine.target_store()
    try:
        _add(store, _record("mem_source", "Source fact"))
        _add(store, _record("mem_target", "Target fact"))

        def outgoing() -> list[tuple[str, float]]:
            return [
                (row["target_id"], row["score"])
                for row in store.get_automatic_neighbors("mem_source")
            ]

        assert outgoing() == [("mem_target", legacy_score)]
        store._refresh_touched_memory_links({"mem_source", "mem_target"})
        assert outgoing() == [("mem_target", legacy_score)]
        assert_memory_invariants(engine)
    finally:
        store.close()
        engine.global_store.close()


def test_pair_scorer_rejects_non_positive_denominators() -> None:
    # ``_vector_rows`` drops non-positive and non-finite norms before any pair
    # is scored; the scorer still skips (never raises) if that filter weakens.
    scorer = memory_links._automatic_pair_scorer(2)
    for norm_a, norm_b in ((0.0, 1.0), (1.0, 0.0), (float("nan"), 1.0), (float("inf"), 1.0)):
        assert scorer([1.0, 0.0], [1.0, 0.0], norm_a, norm_b) == -math.inf
        assert memory_links._legacy_cosine([1.0, 0.0], [1.0, 0.0], norm_a, norm_b) == -math.inf


def test_unusable_vectors_cannot_become_neighbors(tmp_path: Path) -> None:
    vectors: dict[str, list[float]] = {
        "Source fact": [1.0, 0.0],
        "Zero vector": [0.0, 0.0],
        "Nonfinite vector": [float("nan"), 1.0],
        "Wrong dimension": [1.0, 0.0, 0.0],
        "Good vector": _unit(0.9),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    for mem_id, summary in (
        ("mem_zero", "Zero vector"),
        ("mem_nan", "Nonfinite vector"),
        ("mem_short", "Wrong dimension"),
        ("mem_good", "Good vector"),
    ):
        _add(store, _record(mem_id, summary))
    assert _neighbor_ids(store, "mem_source") == ["mem_good"]
    # The unusable rows either never got a vector or stayed in another space.
    stored = {
        row["memory_id"]: row
        for row in store.conn.execute(
            "SELECT memory_id, space_key, dim FROM vector_embeddings"
        ).fetchall()
    }
    assert "mem_nan" not in stored
    if "mem_short" in stored:
        assert stored["mem_short"]["dim"] == 3


# ---------------------------------------------------------------------------
# Recomputation after edits, deletions and provider changes
# ---------------------------------------------------------------------------


def _assert_scope_invariants(store: ScopeStore) -> None:
    global_dir = store.scope_dir.parent / "global"
    global_dir.mkdir(exist_ok=True)
    engine = MemoryEngine(
        config=MemoryConfig(
            global_dir=global_dir, project_dir=store.scope_dir, project_name="project"
        )
    )
    try:
        assert_memory_invariants(engine, check_vector_parity=False)
    finally:
        if engine.project_store is not None:
            engine.project_store.close()
        engine.global_store.close()


def _count_fingerprints(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    real = embedding_preparation.document_fingerprint_from_parts

    def counting(summary: str, body: str) -> str:
        calls.append((summary, body))
        return real(summary, body)

    monkeypatch.setattr(embedding_preparation, "document_fingerprint_from_parts", counting)
    monkeypatch.setattr(embedding_index, "document_fingerprint_from_parts", counting)
    return calls


def test_link_freshness_recomputes_fingerprint_after_same_id_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vectors = {
        "Source fact": [1.0, 0.0],
        "Candidate a": _unit(0.90),
        "Candidate b": _unit(0.80),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    _add(store, _record("mem_a", "Candidate a"))
    _add(store, _record("mem_b", "Candidate b"))
    assert _neighbor_ids(store, "mem_source") == ["mem_a", "mem_b"]

    with store.conn:
        store.conn.execute("UPDATE memories SET summary = 'Candidate a revised' WHERE id = 'mem_a'")
    calls = _count_fingerprints(monkeypatch)
    store.refresh_memory_links(refresh_embeddings=False)

    # The persisted vector still fingerprints the old summary, so mem_a is stale.
    assert ("Candidate a revised", "") in calls
    assert store._fingerprint_cache["mem_a"][0] == "Candidate a revised"
    assert _neighbor_ids(store, "mem_source") == ["mem_b"]

    store.sync(rebuild=True)
    assert _neighbor_ids(store, "mem_source") == ["mem_a", "mem_b"]
    store.close()
    _assert_scope_invariants(store)


# ---------------------------------------------------------------------------
# Sync/rebuild convergence and batching
# ---------------------------------------------------------------------------


def test_external_markdown_link_edit_is_indexed_once(tmp_path: Path) -> None:
    vectors = {
        "Source fact": [1.0, 0.0],
        "Target fact": _unit(0.2),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    _add(store, _record("mem_target", "Target fact"))
    record = store.get_record("mem_source")
    assert record is not None
    path = Path(store.scope_dir) / record.rel_path
    edited = record.to_markdown().replace("Source fact\n", "Source fact\n\nSee [[mem_target]].\n")
    path.write_text(edited, encoding="utf-8")

    first = store.sync()
    assert first["updated"] == 1
    assert ("mem_source", "mem_target", "related", "explicit", "wikilink") in {
        (row[0], row[1], row[2], row[3], row[4]) for row in _edge_rows(store, origins=("explicit",))
    }
    assert store.sync() == {"added": 0, "updated": 0, "removed": 0}


@pytest.mark.parametrize("raw", ["invalid", "{}", "null", '["", "   "]'])
def test_automatic_entity_prefilter_invalid_or_blank_entities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    engine = MemoryEngine(
        cwd=tmp_path, project_dir=tmp_path / "project", global_dir=tmp_path / "global"
    )
    store = engine.target_store()
    record = store.upsert_record(_record("mem_empty", "Empty entities", entities=[]))
    with store.conn:
        store.conn.execute("UPDATE memories SET entities = ?", (raw,))
    original = memory_links._fresh_vector_rows

    def capture(store: ScopeStore, **kwargs: Any) -> Any:
        assert kwargs["ids"] == set()
        return original(store, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(memory_links, "_fresh_vector_rows", capture)
        assert memory_links.recompute_automatic_links(store, refresh_embeddings=False) == 0
    store.upsert_record(record)
    assert_memory_invariants(engine)


@pytest.mark.parametrize("mutation", ["insert", "entities"])
@pytest.mark.parametrize("caller_transaction", [False, True])
def test_automatic_links_read_one_snapshot_during_concurrent_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    caller_transaction: bool,
) -> None:
    engine = MemoryEngine(
        cwd=tmp_path, project_dir=tmp_path / "project", global_dir=tmp_path / "global"
    )
    store = engine.target_store()
    for memory_id in ("mem_a", "mem_b"):
        store.upsert_record(_record(memory_id, "Connection pool reuse improves throughput"))
    expected = memory_links._automatic_edges(store)
    assert len(expected) == 2
    original = memory_links._fresh_vector_rows
    writer = ScopeStore(store.scope_dir, scope="project", is_project=True)
    committed = False

    def write_between_reads(reader: ScopeStore, **kwargs: Any) -> Any:
        nonlocal committed
        if reader is not store:
            return original(reader, **kwargs)
        if mutation == "insert":
            writer.upsert_record(_record("mem_c", "Connection pool reuse improves throughput"))
        else:
            record = writer.get_record("mem_b")
            assert record is not None
            record.entities = ["unrelated"]
            writer.upsert_record(record)
        assert not writer.conn.in_transaction
        committed = True
        return original(reader, **kwargs)

    if caller_transaction:
        store.conn.execute("BEGIN")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(memory_links, "_fresh_vector_rows", write_between_reads)
            assert memory_links._automatic_edges(store) == expected
        assert committed
        assert store.conn.in_transaction == caller_transaction
    finally:
        if store.conn.in_transaction:
            store.conn.execute("ROLLBACK")
        writer.close()
    current = memory_links._automatic_edges(store)
    assert len(current) == (6 if mutation == "insert" else 0)
    assert_memory_invariants(engine)


def test_explicit_link_rebuild_matches_full_hydration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = MemoryEngine(
        cwd=tmp_path, project_dir=tmp_path / "project", global_dir=tmp_path / "global"
    )
    store = engine.target_store()
    records = [
        _record("mem_plain", "Link-free target"),
        _record("mem_empty", "Empty record"),
        _record(
            "mem_links", "Frontmatter", links=[{"target": "mem_plain"}, {"target": "mem_missing"}]
        ),
        _record("mem_evolution", "Evolution", evolution=[{"target": "mem_plain"}]),
        _record("mem_body", "Body", body="See [[mem_plain|target]]."),
        _record("mem_summary", "Summary [[mem_plain]]"),
        _record("mem_new", "Replacement", supersedes="mem_plain"),
        _record("mem_old", "Predecessor", superseded_by="mem_new"),
        _record("mem_code", "Code only", body="`[[mem_plain]]`\n```\n[[mem_plain]]\n```"),
        _record("mem_invalid", "Invalid", links=[{"target": "bad/path"}]),
    ]
    for record in records:
        _add(store, record)
    rows = store.conn.execute("SELECT * FROM memories").fetchall()
    known_ids = {row["id"] for row in rows}
    expected = memory_links._merge_edges(
        edge
        for row in rows
        for edge in memory_links.authored_edges(store._row_to_record(row), known_ids)
    )
    stamp = "2024-02-01T00:00:00Z"
    monkeypatch.setattr(memory_links, "utc_now_iso", lambda: stamp)
    hydrated: list[str] = []
    original = store._row_to_record

    def hydrate(row: sqlite3.Row) -> MemoryRecord:
        hydrated.append(row["id"])
        return original(row)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_row_to_record", hydrate)
        with store.count_queries(max_queries=3, max_n_plus_one=1) as counter:
            assert replace_explicit_links(store) == len(expected)
    assert sum(sql.startswith("SELECT") for sql in counter.statements) == 1
    assert "mem_plain" not in hydrated
    assert "mem_empty" not in hydrated
    actual = store.conn.execute(
        "SELECT * FROM memory_links WHERE origin = 'explicit' ORDER BY rowid"
    ).fetchall()
    assert [tuple(row) for row in actual] == [edge.as_row(stamp) for edge in expected]
    assert_memory_invariants(engine)


# ---------------------------------------------------------------------------
# Real CLI and MCP flow
# ---------------------------------------------------------------------------
