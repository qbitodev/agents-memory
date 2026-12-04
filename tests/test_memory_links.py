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

import asyncio
import hashlib
import json
import math
import os
import sqlite3
import subprocess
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


def _canonical_hashes(store: ScopeStore) -> dict[str, str]:
    root = Path(store.scope_dir) / "memories"
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*.md"))
    }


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


def test_legacy_record_without_links_round_trips_unchanged(tmp_path: Path) -> None:
    store = _store(tmp_path, {"Legacy fact": _unit(0.5)})
    record = _add(store, _record("mem_legacy", "Legacy fact"))
    text = (store.scope_dir / record.rel_path).read_text(encoding="utf-8")
    assert "links" not in text
    assert "evolution" not in text
    reparsed = MemoryRecord.from_markdown(text)
    assert reparsed.to_markdown() == text


def test_explicit_links_preserve_direction_and_dangle_out_of_scope(
    tmp_path: Path,
) -> None:
    vectors = {
        "Source fact": _unit(0.9),
        "Target fact": _unit(0.1),
        "Second target": _unit(0.2),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    _add(store, _record("mem_target", "Target fact"))
    _add(store, _record("mem_second", "Second target"))

    source = store.get_record("mem_source")
    assert source is not None
    source.links = [
        {"target": "mem_target", "relation": "supports"},
        {"target": "mem_target", "relation": "supports"},
    ]
    source.body = "Points at [[mem_second]] and [[mem_missing]]."
    _add(store, source)
    target = store.get_record("mem_target")
    assert target is not None
    target.links = [{"target": "mem_source", "relation": "depends-on"}]
    _add(store, target)

    rows = _edge_rows(store, origins=("explicit",))
    asserted = {(row[0], row[1], row[2], row[3], row[4]) for row in rows}
    assert ("mem_source", "mem_target", "supports", "explicit", "frontmatter") in asserted
    assert ("mem_target", "mem_source", "depends-on", "explicit", "frontmatter") in asserted
    assert ("mem_source", "mem_second", "related", "explicit", "wikilink") in asserted
    assert sum(1 for row in rows if row[0] == "mem_source" and row[1] == "mem_target") == 1

    dangling = [row for row in rows if row[1] == "mem_missing"]
    assert len(dangling) == 1 and dangling[0][4] == "wikilink" and dangling[0][-1] == 1

    # A record that exists only in another scope is not resolved by this one.
    global_store = ScopeStore(
        tmp_path / "global",
        scope="global",
        is_project=False,
        embedding_provider=ScriptedProvider({"Global fact": _unit(0.3)}, backend="global-script"),
    )
    _add(global_store, _record("mem_global_only", "Global fact", scope="global"))
    source = store.get_record("mem_source")
    assert source is not None
    source.body = "Cross-scope [[mem_global_only]]."
    _add(store, source)
    cross = [row for row in _edge_rows(store, origins=("explicit",)) if row[1] == "mem_global_only"]
    assert len(cross) == 1 and cross[0][-1] == 1
    assert _edge_rows(global_store, origins=("explicit",)) == []


def test_wikilink_parser_ignores_inline_and_fenced_code_examples(tmp_path: Path) -> None:
    vectors = {
        "Source fact": _unit(0.9),
        "Inline target": _unit(0.1),
        "Fenced target": _unit(0.2),
        "Real target": _unit(0.3),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    for mem_id, summary in (
        ("mem_inline", "Inline target"),
        ("mem_fenced", "Fenced target"),
        ("mem_real", "Real target"),
    ):
        _add(store, _record(mem_id, summary))
    source = store.get_record("mem_source")
    assert source is not None
    source.body = (
        "Real link [[mem_real]].\n"
        "Inline `[[mem_inline]]` example.\n"
        "```python\n"
        "# [[mem_fenced]]\n"
        "```\n"
        "A title is not an ID: [[Some Note]].\n"
        "A path is not an ID: [[docs/page.md]].\n"
    )
    _add(store, source)

    targets = {row[1] for row in _edge_rows(store, origins=("explicit",)) if row[0] == "mem_source"}
    assert targets == {"mem_real"}


# ---------------------------------------------------------------------------
# Automatic neighbor selection
# ---------------------------------------------------------------------------


def test_automatic_neighbors_use_exact_embedding_top_three(tmp_path: Path) -> None:
    vectors = {
        "Source fact": [1.0, 0.0],
        "Cosine 95": _unit(0.95),
        "Cosine 80": _unit(0.80),
        "Cosine 70": _unit(0.70),
        "Cosine 68": _unit(0.68),
        "Cosine 60": _unit(0.60),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    for mem_id, summary in (
        ("mem_c60", "Cosine 60"),
        ("mem_c70", "Cosine 70"),
        ("mem_c95", "Cosine 95"),
        ("mem_c80", "Cosine 80"),
        ("mem_c68", "Cosine 68"),
    ):
        _add(store, _record(mem_id, summary))

    neighbors = store.get_automatic_neighbors("mem_source")
    assert [row["target_id"] for row in neighbors] == ["mem_c95", "mem_c80", "mem_c70"]
    assert all(float(row["score"]) >= 0.65 for row in neighbors)
    assert all(row["origin"] == "automatic" for row in neighbors)
    backend = neighbors[0]["backend"]
    assert backend == "scripted"


def test_automatic_threshold_is_inclusive_and_excludes_below(tmp_path: Path) -> None:
    vectors = {
        "Source fact": [1.0, 0.0],
        "Exactly 65": _unit(0.65),
        "Just below": _unit(0.649),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    _add(store, _record("mem_exact", "Exactly 65"))
    _add(store, _record("mem_below", "Just below"))
    assert _neighbor_ids(store, "mem_source") == ["mem_exact"]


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


def test_automatic_ties_break_by_target_id(tmp_path: Path) -> None:
    vectors = {
        "Source fact": [1.0, 0.0],
        "Tie one": _unit(0.8),
        "Tie two": _unit(0.8),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    _add(store, _record("mem_zed", "Tie one"))
    _add(store, _record("mem_alpha", "Tie two"))
    assert _neighbor_ids(store, "mem_source") == ["mem_alpha", "mem_zed"]


def test_automatic_neighbors_require_shared_normalized_entity(tmp_path: Path) -> None:
    vectors = {
        "Source fact": [1.0, 0.0],
        "Shared entity": _unit(0.9),
        "No shared entity": _unit(0.99),
        "Cased entity": _unit(0.8),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact", entities=["Topic:Link-Source"]))
    _add(store, _record("mem_shared", "Shared entity", entities=[" topic:link-source "]))
    _add(store, _record("mem_other", "No shared entity", entities=["topic:unrelated"]))
    _add(store, _record("mem_cased", "Cased entity", entities=["TOPIC:LINK-SOURCE"]))
    assert _neighbor_ids(store, "mem_source") == ["mem_shared", "mem_cased"]


def test_automatic_neighbors_exclude_self_ineligible_and_cross_scope(
    tmp_path: Path,
) -> None:
    vectors = {
        "Source fact": [1.0, 0.0],
        "Active target": _unit(0.9),
        "Staged target": _unit(0.95),
        "Archived target": _unit(0.94),
        "Superseded target": _unit(0.93),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    _add(store, _record("mem_active", "Active target"))
    _add(store, _record("mem_staged", "Staged target", status="staged"))
    _add(store, _record("mem_archived", "Archived target", status="archived"))
    _add(store, _record("mem_superseded", "Superseded target", superseded_by="mem_active"))

    assert _neighbor_ids(store, "mem_source") == ["mem_active"]

    other = _store(
        tmp_path, {"Other source": [1.0, 0.0], "Cross target": _unit(0.99)}, name="other"
    )
    _add(
        other,
        _record(
            "mem_other_source",
            "Other source",
            entities=[SOURCE_ENTITY],
            scope="global",
        ),
    )
    _add(other, _record("mem_cross", "Cross target", entities=[SOURCE_ENTITY], scope="global"))
    assert all(
        row["target_id"] != "mem_cross" for row in store.get_automatic_neighbors("mem_source")
    )
    assert _neighbor_ids(other, "mem_other_source") == ["mem_cross"]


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


def test_edit_archive_delete_and_add_recompute_other_sources(tmp_path: Path) -> None:
    vectors: dict[str, list[float]] = {
        "Source fact": [1.0, 0.0],
        "Candidate a": _unit(0.90),
        "Candidate b": _unit(0.80),
        "Candidate c": _unit(0.70),
        "Candidate d": _unit(0.68),
        "Candidate e": _unit(0.97),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    for mem_id, summary in (
        ("mem_a", "Candidate a"),
        ("mem_b", "Candidate b"),
        ("mem_c", "Candidate c"),
        ("mem_d", "Candidate d"),
    ):
        _add(store, _record(mem_id, summary))
    assert _neighbor_ids(store, "mem_source") == ["mem_a", "mem_b", "mem_c"]

    # Content edit changes b's vector; d replaces it in the top three.
    vectors["Candidate b revised"] = _unit(0.60)
    candidate_b = store.get_record("mem_b")
    assert candidate_b is not None
    candidate_b.summary = "Candidate b revised"
    _add(store, candidate_b)
    assert _neighbor_ids(store, "mem_source") == ["mem_a", "mem_c", "mem_d"]

    # Entity change removes the shared-entity requirement.
    candidate_c = store.get_record("mem_c")
    assert candidate_c is not None
    candidate_c.entities = ["topic:different"]
    _add(store, candidate_c)
    assert _neighbor_ids(store, "mem_source") == ["mem_a", "mem_d"]

    # Lifecycle change removes an archived candidate.
    candidate_a = store.get_record("mem_a")
    assert candidate_a is not None
    candidate_a.status = "archived"
    _add(store, candidate_a)
    assert _neighbor_ids(store, "mem_source") == ["mem_d"]

    # New membership can displace an existing neighbor.
    _add(store, _record("mem_e", "Candidate e"))
    assert _neighbor_ids(store, "mem_source") == ["mem_e", "mem_d"]

    # Deleting a target removes its derived endpoint references.
    assert store.delete_record("mem_d") is True
    assert _neighbor_ids(store, "mem_source") == ["mem_e"]
    assert not store.conn.execute(
        "SELECT 1 FROM memory_links WHERE target_id = 'mem_d' OR source_id = 'mem_d'"
    ).fetchall()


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


def test_link_freshness_reuses_refresh_fingerprint_memo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vectors = {
        "Source fact": [1.0, 0.0],
        "Candidate a": _unit(0.90),
        "Candidate b": _unit(0.80),
        "Candidate c": _unit(0.70),
    }
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    for mem_id, summary in (
        ("mem_a", "Candidate a"),
        ("mem_b", "Candidate b"),
        ("mem_c", "Candidate c"),
    ):
        _add(store, _record(mem_id, summary))
    assert store.refresh_embeddings() == 0
    edges = _edge_rows(store, origins=("automatic",))

    calls = _count_fingerprints(monkeypatch)
    store.refresh_memory_links()

    assert calls == []
    assert _edge_rows(store, origins=("automatic",)) == edges
    assert _neighbor_ids(store, "mem_source") == ["mem_a", "mem_b", "mem_c"]
    store.close()
    _assert_scope_invariants(store)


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


def test_provider_change_refreshes_vectors_before_ranking(tmp_path: Path) -> None:
    vectors = {"Source fact": [1.0, 0.0], "Candidate": _unit(0.9)}
    store = _store(tmp_path, vectors, backend="provider-a")
    _add(store, _record("mem_source", "Source fact"))
    _add(store, _record("mem_candidate", "Candidate"))
    assert _neighbor_ids(store, "mem_source") == ["mem_candidate"]
    first_space = store.current_embedding_space()
    assert first_space is not None

    # A different effective provider must regenerate all required vectors; the
    # old rows can never be compared with the new space.
    replacement = ScriptedProvider(
        {"Source fact": [1.0, 0.0], "Candidate": [0.0, 1.0]},
        backend="provider-b",
    )
    store.embedding_provider = replacement
    assert store.refresh_memory_links()["automatic"] == 0
    assert _neighbor_ids(store, "mem_source") == []
    rows = store.conn.execute("SELECT space_key FROM vector_embeddings").fetchall()
    assert {row["space_key"] for row in rows} == {replacement.embedding_space().key}

    # Switching to a third space with a compatible high cosine selects again.
    third = ScriptedProvider(
        {"Source fact": [1.0, 0.0], "Candidate": _unit(0.9)},
        backend="provider-c",
    )
    store.embedding_provider = third
    store.refresh_memory_links()
    neighbors = store.get_automatic_neighbors("mem_source")
    assert [row["target_id"] for row in neighbors] == ["mem_candidate"]
    assert neighbors[0]["backend"] == "provider-c"
    assert neighbors[0]["space_key"] == third.embedding_space().key

    # Unknown legacy vector metadata is refreshed, never assumed comparable.
    with store.conn:
        store.conn.execute(
            "UPDATE vector_embeddings SET space_key = NULL, content_fingerprint = NULL"
        )
    store.refresh_memory_links()
    repaired = store.conn.execute(
        "SELECT COUNT(*) AS n FROM vector_embeddings WHERE space_key IS NULL"
    ).fetchone()
    assert int(repaired["n"]) == 0
    assert _neighbor_ids(store, "mem_source") == ["mem_candidate"]


# ---------------------------------------------------------------------------
# Sync/rebuild convergence and batching
# ---------------------------------------------------------------------------


def test_incremental_sync_and_rebuild_converge_without_canonical_churn(
    tmp_path: Path,
) -> None:
    vectors = {
        "Source fact": [1.0, 0.0],
        "Candidate a": _unit(0.92),
        "Candidate b": _unit(0.80),
    }
    store = _store(tmp_path, vectors)
    other = ScopeStore(
        tmp_path / "other",
        scope="global",
        is_project=False,
        embedding_provider=ScriptedProvider({"Another scope": [1.0, 0.0]}, backend="other"),
    )
    _add(other, _record("mem_other", "Another scope", scope="global"))
    _add(store, _record("mem_source", "Source fact"))
    _add(store, _record("mem_a", "Candidate a"))
    _add(store, _record("mem_b", "Candidate b"))
    source = store.get_record("mem_source")
    assert source is not None
    source.links = [{"target": "mem_a", "relation": "supports"}]
    source.body = "See [[mem_b]]."
    _add(store, source)

    before_hashes = _canonical_hashes(store)
    other_hashes = _canonical_hashes(other)
    before_edges = _edge_rows(store)
    assert any(row[3] == "automatic" for row in before_edges)

    assert store.sync() == {"added": 0, "updated": 0, "removed": 0}
    assert _edge_rows(store) == before_edges
    assert _canonical_hashes(store) == before_hashes

    # A read-only sync must not rebuild the derived graph at all.
    with store.count_queries(max_queries=40, max_n_plus_one=5) as counter:
        assert store.sync() == {"added": 0, "updated": 0, "removed": 0}
    assert not any("INSERT INTO memory_links" in sql for sql in counter.statements)

    rebuilt = store.sync(rebuild=True)
    assert set(rebuilt) >= {"added", "updated", "removed"}
    assert _edge_rows(store) == before_edges
    assert _canonical_hashes(store) == before_hashes
    assert _canonical_hashes(other) == other_hashes
    assert store.sync() == {"added": 0, "updated": 0, "removed": 0}


@pytest.mark.parametrize("entities", [["  TOPIC:link-source  "], ["unrelated"], []])
def test_incremental_link_vectors_match_full_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entities: list[str]
) -> None:
    from agent_memory import memory_links

    monkeypatch.setattr(memory_links, "utc_now_iso", lambda: "2024-01-01T00:00:00Z")
    vectors = {"Source fact": _unit(0.8), "Candidate": [1.0, 0.0]}
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    for index in range(4):
        _add(store, _record(f"mem_{index}", "Candidate"))
    _add(store, _record("mem_unrelated", "Candidate", entities=["elsewhere"]))
    store.refresh_memory_links()
    source = store.get_record("mem_source")
    assert source is not None
    source.entities = entities
    source.body = "Edited content with [[mem_0]] and [[mem_missing]]."
    (store.scope_dir / source.rel_path).write_text(source.to_markdown(), encoding="utf-8")
    assert store.sync()["updated"] == 1
    incremental = [
        tuple(row) for row in store.conn.execute("SELECT * FROM memory_links ORDER BY 1,2,3,4")
    ]
    store.refresh_memory_links()
    assert incremental == [
        tuple(row) for row in store.conn.execute("SELECT * FROM memory_links ORDER BY 1,2,3,4")
    ]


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


def test_link_recomputation_uses_a_constant_query_budget(tmp_path: Path) -> None:
    vectors: dict[str, list[float]] = {"Source fact": [1.0, 0.0]}
    for index in range(12):
        vectors[f"Candidate {index}"] = _unit(0.9 - index * 0.02)
    store = _store(tmp_path, vectors)
    _add(store, _record("mem_source", "Source fact"))
    for index in range(12):
        _add(store, _record(f"mem_c{index:02d}", f"Candidate {index}"))

    with store.count_queries(max_queries=20, max_n_plus_one=3) as counter:
        stats = store.refresh_memory_links()
    assert stats["explicit"] >= 0
    # Every record independently selects its own best three; the guard is
    # about SQL statements, not the number of derived rows.
    assert stats["automatic"] == 13 * 3
    assert len(store.get_automatic_neighbors("mem_source")) == 3
    assert counter.count <= 20


@pytest.mark.parametrize("corpus", ["empty", "sparse", "shared"])
def test_automatic_entity_prefilter_matches_full_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corpus: str
) -> None:
    engine = MemoryEngine(
        cwd=tmp_path, project_dir=tmp_path / "project", global_dir=tmp_path / "global"
    )
    store = engine.target_store()
    if corpus != "empty":
        for memory_id, entities in [
            ("mem_a", [" Topic:  Shared ", "topic: shared"]),
            ("mem_b", ["TOPIC:\tSHARED"]),
            ("mem_self", ["alone", " Alone ", "alone"]),
            ("mem_unique", ["unique"]),
            ("mem_empty", []),
            ("mem_archived", ["topic: shared"]),
        ]:
            if corpus == "shared" and memory_id in {"mem_self", "mem_unique", "mem_empty"}:
                continue
            store.upsert_record(
                _record(
                    memory_id,
                    "Connection pool reuse improves database throughput",
                    entities=entities,
                    status="archived" if memory_id == "mem_archived" else "provisional",
                )
            )
    monkeypatch.setattr(memory_links, "utc_now_iso", lambda: "2024-02-01T00:00:00Z")
    original = memory_links._fresh_vector_rows
    requested_ids: list[set[str] | None] = []

    def capture(store: ScopeStore, **kwargs: Any) -> Any:
        requested_ids.append(kwargs.get("ids"))
        return original(store, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(memory_links, "_fresh_vector_rows", capture)
        memory_links.recompute_automatic_links(store, refresh_embeddings=False)
    expected_ids = {"mem_a", "mem_b", "mem_archived"} if corpus == "sparse" else set()
    assert requested_ids == [None if corpus == "shared" else expected_ids]
    filtered = [
        tuple(row)
        for row in store.conn.execute("SELECT * FROM memory_links ORDER BY source_id, target_id")
    ]

    def full_load(store: ScopeStore, **kwargs: Any) -> Any:
        kwargs.pop("ids", None)
        kwargs.pop("entities_by_id", None)
        return original(store, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(memory_links, "_fresh_vector_rows", full_load)
        memory_links.recompute_automatic_links(store, refresh_embeddings=False)
    assert filtered == [
        tuple(row)
        for row in store.conn.execute("SELECT * FROM memory_links ORDER BY source_id, target_id")
    ]
    assert len(filtered) == (0 if corpus == "empty" else 2)
    assert_memory_invariants(engine)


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


@pytest.mark.parametrize("raw", ["", "[]", "[ ]", "null", "{}", "invalid"])
def test_explicit_link_prefilter_empty_and_invalid_lists(tmp_path: Path, raw: Any) -> None:
    store = _store(tmp_path, {})
    assert replace_explicit_links(store) == 0
    _add(store, _record("mem_empty", "Empty"))
    with store.conn:
        store.conn.execute("UPDATE memories SET links = ?, evolution = ?", (raw, raw))
    assert replace_explicit_links(store) == 0
    assert _edge_rows(store) == []


def test_explicit_link_inserts_use_available_parameter_budget(tmp_path: Path) -> None:
    store = _store(tmp_path, {})
    links = [{"target": f"mem_{i:03d}", "relation": "supports"} for i in range(220)]
    _add(store, _record("mem_source", "Source fact", links=links))
    store.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 18 * 125)

    with store.count_queries(max_queries=4, max_n_plus_one=2) as counter:
        assert replace_explicit_links(store) == len(links)

    assert sum(sql.startswith("INSERT INTO memory_links") for sql in counter.statements) == 2
    assert {row[1] for row in _edge_rows(store, origins=("explicit",))} == {
        link["target"] for link in links
    }


# ---------------------------------------------------------------------------
# Real CLI and MCP flow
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


def test_real_cli_and_mcp_rebuild_preserve_links_and_canonical_bytes(
    wire: dict[str, Any],
) -> None:
    first = _cli_json(
        wire,
        "add",
        "Alpha pytest workflow guidance",
        "--confidence",
        "agent-inferred",
        "--entity",
        "topic:alpha",
    )
    second = _cli_json(
        wire,
        "add",
        "Alpha pytest workflow guidance extended",
        "--confidence",
        "agent-inferred",
        "--entity",
        "topic:alpha",
    )
    canonical_path = wire["am"] / first["rel_path"]
    before = canonical_path.read_bytes()

    sync = _cli_json(wire, "sync")
    assert {"added", "updated", "removed"} <= set(sync["project"])
    assert canonical_path.read_bytes() == before

    db = sqlite3.connect(str(wire["am"] / "memory.db"))
    db.row_factory = sqlite3.Row
    rows = db.execute(
        "SELECT source_id, target_id, origin, score, backend, space_key, dangling "
        "FROM memory_links WHERE origin = 'automatic' ORDER BY source_id, target_id"
    ).fetchall()
    assert rows, "expected an automatic neighbor from the offline hash provider"
    assert all(row["backend"] == "hash" for row in rows)
    assert all(row["space_key"] for row in rows)
    assert all(0.65 <= float(row["score"]) <= 1.0 + 1e-9 for row in rows)
    assert {row["source_id"] for row in rows} >= {first["id"]}
    assert {row["target_id"] for row in rows} >= {second["id"]}

    # A hand-authored explicit link survives the CLI rebuild.
    text = canonical_path.read_text(encoding="utf-8")
    from agent_memory.models import MemoryRecord as Record

    record = Record.from_markdown(text, rel_path=first["rel_path"])
    record.links = [{"target": second["id"], "relation": "supports"}]
    canonical_path.write_text(record.to_markdown(), encoding="utf-8")
    _cli_json(wire, "sync", "--rebuild")
    explicit = db.execute(
        "SELECT relation, dangling FROM memory_links "
        "WHERE source_id = ? AND target_id = ? AND origin = 'explicit'",
        (first["id"], second["id"]),
    ).fetchall()
    db.close()
    assert [tuple(row) for row in explicit] == [("supports", 0)]

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def _search() -> str:
        params = StdioServerParameters(
            command=str(MCP_SERVER),
            env=wire["env"],
            cwd=str(wire["cwd"]),
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(
                    "memory_search", {"query": "Alpha pytest", "limit": 5}
                )
                assert not result.is_error
                return result.content[0].text

    text = asyncio.run(_search())
    assert first["id"] in text
    assert second["id"] in text
    assert "Alpha pytest workflow guidance" in text
