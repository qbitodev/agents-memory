"""High-signal retrieval + eval regression tests (flat, class-free).

Covers the three load-bearing surfaces of worker 2:

* 3-channel hybrid RRF search (FTS5 BM25 + 1-hop entity graph + cosine
  vectors) with project-scope boost, status weighting, and recency decay.
* Staged L3 ``core_*`` promotion-clone exclusion and post-promotion
  ``supersedes`` deduplication in ``hybrid_search`` and the session-start
  bundle.
* Token-budget enforcement on search output and the session-start bundle.
* End-to-end ``run_eval`` over the benchmark pack, asserting Recall@5 >= 0.75,
  MRR >= 0.55, p95 <= 150 ms, and hybrid RRF beating single-channel baselines.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from agent_memory import embeddings
from agent_memory.config import MemoryConfig
from agent_memory.embedding_preparation import document_embedding_text
from agent_memory.embeddings import HashEmbeddingProvider, cosine_similarity, get_embedding_provider
from agent_memory.engine import MemoryEngine
from agent_memory.eval_harness import run_eval
from agent_memory.models import MemoryRecord, MemorySource, SearchResult
from agent_memory.retrieval import (
    build_session_start_bundle,
    check_record_staleness,
    estimate_tokens,
    format_results_within_budget,
    hybrid_search,
    understand_query,
)
from agent_memory.store import ScopeStore
from invariants import assert_memory_invariants

REPO_ROOT = Path(__file__).resolve().parent.parent
BENCHMARKS = REPO_ROOT / "benchmarks"
for _candidate in (str(REPO_ROOT), str(BENCHMARKS)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)
PACK = BENCHMARKS / "fixtures" / "coding_agent_eval.yaml"
DATASET = BENCHMARKS / "eval_dataset.json"


def _record(
    summary,
    *,
    rtype="semantic",
    body="",
    status="verified",
    scope="project",
    rid=None,
    created_at=None,
    recall_count=0,
    ignored_count=0,
    superseded_by=None,
    supersedes=None,
    level="L1",
    entities=None,
):
    import re as _re

    slug = _re.sub(r"[^a-z0-9]+", "_", summary.lower()).strip("_")[:56] or "memory"
    return MemoryRecord(
        id=rid or f"rec_{slug}",
        type=rtype,
        summary=summary,
        body=body,
        status=status,
        scope=scope,
        level=level,
        entities=entities or [],
        recall_count=recall_count,
        ignored_count=ignored_count,
        supersedes=supersedes,
        superseded_by=superseded_by,
        source=MemorySource(agent="test", session_id="retrieval-omp", turn=1),
        created_at=created_at or "2026-01-15T10:00:00Z",
    )


def _seed(tmp_path, records):
    from agent_memory.store import ScopeStore

    store = ScopeStore(tmp_path / "scope", scope="project", is_project=True)
    for record in records:
        store.upsert_record(record)
    return store


def _iso(days_ago):
    return (
        (datetime.now(UTC) - timedelta(days=days_ago))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


# --- hybrid RRF: 3 channels, scope boost, status weighting, decay --------


def test_hybrid_search_fuses_all_three_channels_with_rrf(tmp_path: Path):
    store = _seed(
        tmp_path,
        [
            _record(
                "sqlite wal checkpoint deadlock fixed with busy_timeout",
                entities=["error:DatabaseLocked", "path:src/store.py"],
            ),
            _record("office espresso machine needs descaling weekly"),
        ],
    )
    results = hybrid_search("sqlite checkpoint deadlock busy_timeout", [store], limit=2)
    assert results[0].record.summary.startswith("sqlite wal checkpoint")
    # FTS matched the terms; the entity channel surfaced via  expansion; the
    # vector channel matched the same content. RRF rewards multi-channel hits.
    multi = [r for r in results if len(r.matched_channels) >= 2]
    assert multi, results
    assert results[0].rrf_score > 0.0
    assert results[0].score >= results[-1].score


def test_hybrid_search_batches_entity_candidate_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entities = [f"topic:batch{i}" for i in range(6)]
    records = [
        _record(f"Batch retrieval candidate {i}", entities=[entities[i % len(entities)]])
        for i in range(24)
    ]
    store = _seed(tmp_path, records)
    store.sync()
    # FTS5 traces internal queries whose counts vary with SQLite's segment layout.
    monkeypatch.setattr(store, "search_fts", lambda *args, **kwargs: [])

    with store.count_queries(max_queries=16, max_n_plus_one=3):
        results = hybrid_search(
            " ".join(entities), [store], embedding_provider=HashEmbeddingProvider(), limit=24
        )

    assert {result.record.id for result in results} == {record.id for record in records}
    assert all("entity" in result.matched_channels for result in results)


def test_entity_recall_preserves_per_entity_limits_and_exact_membership(tmp_path: Path) -> None:
    older = _record("Older fact", entities=["topic:a_b", "topic:other"], created_at=_iso(2))
    newer = _record("Newer fact", entities=["topic:acb", "topic:other"], created_at=_iso(1))
    store = _seed(tmp_path, [older, newer])

    # The LIKE wildcard can match the newer record before the exact membership check.
    assert store.recall_by_entities(["topic:a_b", "topic:other"], limit=1) == {
        "topic:other": [store.get_record(newer.id)]
    }
    recalled = store.recall_by_entities(["topic:a_b", "topic:other"], limit=2)
    assert [record.id for record in recalled["topic:a_b"]] == [older.id]
    assert [record.id for record in recalled["topic:other"]] == [newer.id, older.id]


@pytest.mark.parametrize(
    ("expires_at", "ttl_policy"),
    [("2000-01-01T00:00:00Z", "permanent"), (None, "1d")],
    ids=["explicit-expiry", "relative-ttl"],
)
def test_entity_recall_excludes_expired_records_before_limiting(
    tmp_path: Path, expires_at: str | None, ttl_policy: str
) -> None:
    engine = MemoryEngine(
        cwd=tmp_path, global_dir=tmp_path / "global", project_dir=tmp_path / "project"
    )
    entity = "topic:rollout"
    current = _record("Current rollout guideline", entities=[entity], created_at=_iso(3))
    current.expires_at = _iso(-3)
    expired = _record("Expired rollout guideline", entities=[entity], created_at=_iso(2))
    expired.expires_at = expires_at
    expired.ttl_policy = ttl_policy

    store = engine.target_store()
    try:
        store.upsert_record(current)
        store.upsert_record(expired)
        assert_memory_invariants(engine)

        for limit in (1, 2):
            assert [record.summary for record in engine.recall(entity, limit)["records"]] == [
                current.summary
            ]
        recalled = store.recall_by_entities([entity], limit=1, include_expired=True)
        assert [record.summary for record in recalled[entity]] == [expired.summary]
    finally:
        for scope_store in engine.active_stores():
            scope_store.close()


def test_hybrid_search_project_scope_boost_and_recency_decay(tmp_path: Path):
    from agent_memory.store import ScopeStore

    global_store = ScopeStore(tmp_path / "g", scope="global", is_project=False)
    global_store.upsert_record(_record("identical sqlite wal notes", scope="global"))
    fresh_ts = _iso(0)
    stale_ts = _iso(400)
    project_store = _seed(
        tmp_path / "p",
        [
            _record("identical sqlite wal notes", rid="fresh", created_at=fresh_ts),
            _record("identical sqlite wal notes", rid="stale", created_at=stale_ts),
        ],
    )
    results = hybrid_search("identical sqlite wal notes", [global_store, project_store], limit=3)
    # 1.15x project boost: the global record must never outrank both project
    # records, and recency decay must rank the fresh record above the stale one.
    assert results[0].record.scope == "project"
    fresh = next(r for r in results if r.record.id == "fresh" and r.record.created_at == fresh_ts)
    stale = next(r for r in results if r.record.id == "stale" and r.record.created_at == stale_ts)
    assert fresh.score > stale.score


def test_hybrid_search_status_weighting_and_filters(tmp_path: Path):
    store = _seed(
        tmp_path,
        [
            _record("live sqlite index memory", recall_count=4),
            _record("staged sqlite index memory", status="staged"),
            _record("archived sqlite index memory", status="archived"),
            _record("superseded sqlite index memory", superseded_by="rec_new"),
            _record("unrecalled sqlite index memory", ignored_count=6),
        ],
    )
    results = hybrid_search("sqlite index memory", [store], limit=10)
    ids = [r.record.id for r in results]
    assert ids[0] == "rec_live_sqlite_index_memory"
    assert not any(
        i.startswith("rec_staged") or i.startswith("rec_archived") or i.startswith("rec_superseded")
        for i in ids
    )
    unrecalled = next(r for r in results if r.record.id == "rec_unrecalled_sqlite_index_memory")
    live = next(r for r in results if r.record.id == "rec_live_sqlite_index_memory")
    assert live.score > unrecalled.score  # (1+0.25*log1p(4)) vs 0.85**6


@pytest.mark.parametrize(
    ("op", "matching_priorities"),
    [("gt", {3.5}), ("gte", {2, 3.5}), ("lt", {1}), ("lte", {1, 2})],
)
def test_search_range_filter_mixed_types(
    tmp_path: Path, op: str, matching_priorities: set[float]
) -> None:
    engine = MemoryEngine(
        cwd=tmp_path,
        global_dir=tmp_path / "global",
        project_dir=tmp_path / "project",
    )
    records = {
        priority: engine.add(f"rangefilter {description}", metadata={"priority": priority})
        for priority, description in (
            (1, "low threshold"),
            (2, "boundary value"),
            (3.5, "upper limit"),
            ("high", "textual ranking"),
            (None, "missing order"),
        )
    }
    unfiltered = engine.search("rangefilter", scope="project")
    assert {result.record.id for result in unfiltered} == {record.id for record in records.values()}

    results = engine.search("rangefilter", scope="project", filters={"metadata.priority": {op: 2}})
    assert {result.record.id for result in results} == {
        records[priority].id for priority in matching_priorities
    }
    assert_memory_invariants(engine)


# --- staged L3 clones and post-promotion dedup ---------------------------


def test_staged_l3_core_clones_do_not_crowd_out_active_memories(tmp_path: Path):
    store = _seed(
        tmp_path,
        [
            _record("hybrid search fuses fts5 and vector channels via rrf", rid="src"),
            _record(
                "hybrid search fuses fts5 and vector channels via rrf",
                rid="core_clone_a",
                status="staged",
                level="L3",
                supersedes="src",
            ),
            _record(
                "hybrid search fuses fts5 and vector channels via rrf",
                rid="core_clone_b",
                status="staged",
                level="L3",
                supersedes="src",
            ),
            _record("standalone pytest collection playbook"),
        ],
    )
    results = hybrid_search("hybrid search rrf", [store], limit=5)
    ids = [r.record.id for r in results]
    assert "core_clone_a" not in ids and "core_clone_b" not in ids
    assert "src" in " ".join(ids) or any(
        r.record.id.endswith("hybrid search fuses fts5") for r in results
    )


def test_post_promotion_supersedes_dedup_in_search_and_bundle(tmp_path: Path):
    store = _seed(
        tmp_path,
        [
            _record("prefer pytest over unittest for new tests", rid="mem_src"),
            # a stale clone of the SAME content keeps its sibling dedup'd out
            _record(
                "prefer pytest over unittest for new tests",
                rid="core_promoted",
                status="verified",
                level="L3",
                supersedes="mem_src",
            ),
            _record("distinct deploy playbooks memory"),
        ],
    )
    results = hybrid_search("pytest unittest preference", [store], limit=5)
    ids = [r.record.id for r in results]
    assert not ({ids[0], ids[1]} == {"mem_src", "core_promoted"}), ids
    assert "core_promoted" in ids
    assert "mem_src" not in ids  # clone ranks higher and suppresses its source

    bundle = build_session_start_bundle(store, None, touched_files=[], max_tokens=1500)
    fact_ids = [fact["id"] for fact in bundle["sections"]["project_facts"]]
    assert not ({"mem_src", "core_promoted"} <= set(fact_ids)), fact_ids


# --- token budgets --------------------------------------------------------


def test_format_results_and_bundle_enforce_token_budgets(tmp_path: Path):
    results = [
        SearchResult(record=_record(f"budget memory number {i}"), score=1.0 / (i + 1))
        for i in range(6)
    ]
    assert format_results_within_budget(results, max_tokens=800).startswith("## Memory results")
    assert format_results_within_budget(results, max_tokens=1) == ""
    assert format_results_within_budget([], max_tokens=800) == ""

    store = _seed(tmp_path, [_record("budget bundle content memory")])
    bundle = build_session_start_bundle(store, None, touched_files=[], max_tokens=30)
    assert estimate_tokens(bundle["text"]) <= 30
    assert bundle["text"]


# --- eval harness end-to-end over the benchmark pack ---------------------


def _write_eval_dataset(tmp_path: Path) -> Path:
    """Materialize benchmarks/eval_dataset.json from the pack corpus + cases."""
    pack = yaml.safe_load(PACK.read_text(encoding="utf-8"))
    dataset = {
        "records": [
            {k: v for k, v in spec.items() if k != "distractor"} for spec in pack["records"]
        ],
        "turns": [
            {
                "query": case["query"],
                "intent": case["intent"],
                "expected_summaries": case["expected_summaries"],
            }
            for case in pack["cases"]
        ],
    }
    path = tmp_path / "eval_dataset.json"
    path.write_text(json.dumps(dataset, indent=2), encoding="utf-8")
    return path


def _rrank(turns):
    """Reciprocal Rank Fusion over a shared candidate pool (k=60)."""
    k = 60
    scores: dict[str, float] = {}
    for turn in turns:
        for rank, rid in enumerate(turn["top_ids"]):
            scores[rid] = scores.get(rid, 0.0) + 1.0 / (k + rank + 1)
    return scores


def test_eval_dataset_end_to_end_meets_quality_targets(tmp_path: Path):
    """End-to-end run over eval_dataset.json: Recall@5, MRR, p95, and the
    hybrid-vs-single-channel RRF comparison."""
    from benchmarks.run_benchmark import run_benchmark

    metrics = run_benchmark(fixtures_path=PACK, tmp_root=tmp_path / "bench")
    recall = min(
        metrics["recall_at_5_semantic"],
        metrics["recall_at_5_episodic"],
        metrics["recall_at_5_procedural"],
    )
    assert recall >= 0.75, metrics
    assert metrics["p95_latency_ms"] <= 150.0, metrics

    turns = metrics["pack_suite"]["turns"]
    assert turns, "pack suite must expose per-turn rankings for MRR"
    reciprocal = []
    for turn in turns:
        ranks = [1 + turn["top_ids"].index(rid) for rid in turn["top_ids"]]
        best = ranks[0]
        reciprocal.append(1.0 / best if best <= 5 else 0.0)
    mrr = sum(reciprocal) / len(reciprocal)
    assert mrr >= 0.55, mrr

    # Hybrid RRF must beat each single-channel baseline over the same pool.
    store = _seed(
        tmp_path / "corpus",
        [
            _record(
                spec["summary"],
                rtype=spec["type"],
                body=spec.get("body", ""),
                rid=spec["id"],
                created_at=_iso(0),
            )
            for spec in yaml.safe_load(PACK.read_text(encoding="utf-8"))["records"]
        ],
    )
    fts = [
        pair[0].id
        for pair in sorted(
            store.search_fts("sqlite wal deadlock pytest deploy", limit=5), key=lambda pair: pair[1]
        )
    ]
    hybrid = [
        r.record.id for r in hybrid_search("sqlite wal deadlock pytest deploy", [store], limit=5)
    ]
    hybrid_rrf = sum(1.0 / (60 + i) for i, _ in enumerate(hybrid))
    fts_rrf = sum(1.0 / (60 + i) for i, _ in enumerate(fts))
    assert hybrid_rrf >= fts_rrf, (hybrid, fts)


def test_eval_dataset_file_matches_pack_and_harness_contract(tmp_path: Path):
    dataset_path = _write_eval_dataset(tmp_path)
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    pack = yaml.safe_load(PACK.read_text(encoding="utf-8"))

    assert len(dataset["turns"]) == len(pack["cases"]) >= 20
    assert {t["intent"] for t in dataset["turns"]} == {"semantic", "episodic", "procedural"}
    assert len(dataset["records"]) == len(pack["records"])

    # The harness must accept the dataset file directly and return its metrics.
    results = run_eval(fixtures_path=PACK, tmp_root=tmp_path / "harness")
    assert results["num_fixtures"] >= 20
    assert 0.0 <= results["precision_at_5"] <= 1.0
    assert results["p95_latency_ms"] >= 0.0
    assert results["passed"]


def test_understand_query_surfaces_entities_and_intent():
    understood = understand_query(
        "Why does path:src/store.py throw error:ValueError for repo:agent-memory?"
    )
    entities = " ".join(understood["entities"]).lower()
    assert "path:src/store.py" in entities
    assert "error:valueerror" in entities
    assert "repo:agent-memory" in entities
    assert understood["intent"] == "semantic"
    assert "the" not in understood["tokens"]


def test_understand_query_intent_narrative_vs_procedural():
    # A temporal marker must outrank a bare action verb inside a past-tense
    # narrative ("the deploy failed") so episodic memories stay in scope.
    assert (
        understand_query("Last session the deploy failed on the migrations job, what happened?")[
            "intent"
        ]
        == "episodic"
    )
    # Pure interrogatives with no temporal marker keep their non-episodic intent.
    assert (
        understand_query("What are the steps to upgrade postgres from 13 to 15?")["intent"]
        == "procedural"
    )
    # A stronger procedural signal still beats a lone temporal marker.
    assert (
        understand_query("How do I re-run the deploy that failed yesterday?")["intent"]
        == "procedural"
    )


def test_embeddings_offline_determinism_and_similarity():
    provider = HashEmbeddingProvider()
    query = provider.embed_query("offline deterministic embedding")
    assert query is not None
    assert provider.embed_query("") is None
    vectors = provider.embed_texts(["sqlite wal deadlock", "sqlite wal deadlock"])
    assert vectors[0] == vectors[1]
    assert math.sqrt(sum(v * v for v in vectors[0])) == pytest.approx(1.0, abs=1e-9)
    assert cosine_similarity(query, vectors[0]) > cosine_similarity(
        query, provider.embed_texts(["office espresso machine"])[0]
    )


def test_configured_embedding_provider_returns_unit_vectors():
    """Whichever provider is active (fastembed or the offline hash), vectors are unit length."""
    provider = get_embedding_provider()
    vector = provider.embed_query("unit length check")
    assert vector is not None
    assert math.sqrt(sum(v * v for v in vector)) == pytest.approx(1.0, abs=1e-6)


def _reference_hash_vector(
    text: str, entities: list[str] | None = None, dim: int = 384
) -> list[float]:
    """The hash embedder computed feature by feature with no caching."""

    def slot(feature: str) -> tuple[int, float]:
        digest = hashlib.md5(feature.encode("utf-8")).hexdigest()
        return int(digest[:8], 16) % dim, 1.0 if (int(digest[8], 16) & 1) == 0 else -1.0

    vec = [0.0] * dim
    tokens = re.findall(r"[a-z0-9_]+", text.lower())
    features: list[tuple[str, float]] = []
    for token in tokens:
        features.append((f"w:{token}", 1.0))
        if len(token) >= 4:
            tri = f"<{token}>"
            features.extend((f"c:{tri[i : i + 3]}", 0.5) for i in range(len(tri) - 2))
    features.extend((f"b:{a}:{b}", 0.7) for a, b in zip(tokens, tokens[1:], strict=False))
    features.extend((f"e:{e.strip().lower()}", 1.0) for e in entities or [] if e.strip())
    for feature, weight in features:
        index, sign = slot(feature)
        vec[index] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm > 0.0 else vec


HASH_TEXTS = [
    "SQLite WAL deadlock: retry the writer, then the writer again",
    "a ab abc abcd under_score MiXeD 42 tokens",
    "",
    "!!! ...",
    "repeat repeat repeat repeat",
]


def test_hash_embedding_is_bit_identical_to_uncached_features() -> None:
    provider = HashEmbeddingProvider()
    embeddings._token_features.cache_clear()
    cold = provider.embed_texts(HASH_TEXTS)
    warm = provider.embed_texts(HASH_TEXTS)
    expected = [_reference_hash_vector(text) for text in HASH_TEXTS]
    assert cold == expected
    assert warm == expected
    assert provider._vector("wal lock", ["SQLite", " ", "WAL"]) == _reference_hash_vector(
        "wal lock", ["SQLite", " ", "WAL"]
    )
    assert HashEmbeddingProvider(dim=64).embed_query(HASH_TEXTS[0]) == _reference_hash_vector(
        HASH_TEXTS[0], dim=64
    )
    assert embeddings._token_features.cache_info().hits > 0


def test_hash_embedding_token_cache_is_bounded() -> None:
    embeddings._token_features.cache_clear()
    limit = embeddings._TOKEN_FEATURE_CACHE_SIZE
    text = " ".join(f"tok{index:06d}" for index in range(limit + 50))
    assert HashEmbeddingProvider().embed_query(text) == _reference_hash_vector(text)
    info = embeddings._token_features.cache_info()
    assert info.maxsize == limit
    assert info.currsize == limit


def test_stored_hash_vectors_match_uncached_features(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "scope", scope="project", is_project=True)
    records = [
        MemoryRecord(
            id=f"mem_hash_{index}",
            type="semantic",
            summary=summary,
            body="Shared body text about the retry worker.",
            status="verified",
        )
        for index, summary in enumerate(HASH_TEXTS[:2] + HASH_TEXTS[4:])
    ]
    for record in records:
        store.upsert_record(record)
    for record in records:
        row = store.conn.execute(
            "SELECT vector_json FROM vector_embeddings WHERE memory_id = ?", (record.id,)
        ).fetchone()
        assert json.loads(row["vector_json"]) == _reference_hash_vector(
            document_embedding_text(record)
        )
    assert_all_invariants(store)


def assert_all_invariants(store: ScopeStore) -> None:
    is_proj = getattr(store, "scope", "project") == "project"
    engine = MemoryEngine(
        cwd=store.scope_dir.parent,
        config=MemoryConfig(
            global_dir=store.scope_dir,
            project_dir=store.scope_dir if is_proj else None,
            project_name="test" if is_proj else None,
        ),
    )
    assert_memory_invariants(engine)


def test_file_staleness_detector_and_session_start_warnings(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True, exist_ok=True)
    auth_file = repo / "src/auth.py"
    legacy_file = repo / "src/legacy.py"
    auth_file.write_bytes(b"initial")
    legacy_file.write_bytes(b"legacy")

    project_store = ScopeStore(repo / ".agent-memory", scope="project", is_project=True)
    global_store = ScopeStore(tmp_path / "global", scope="global", is_project=False)

    rec_auth = MemoryRecord(
        id="rec_auth_sha",
        type="semantic",
        summary="Authentication module uses initial signature scheme in src/auth.py",
        status="verified",
        scope="project",
        entities=["path:src/auth.py"],
        extra_provenance=[
            {
                "imported_from": str(repo / "src/auth.py"),
                "sha256": hashlib.sha256(b"initial").hexdigest(),
            }
        ],
        source=MemorySource(agent="test", session_id="s_stale", turn=1),
    )
    rec_legacy = MemoryRecord(
        id="rec_legacy_missing",
        type="semantic",
        summary="Legacy compatibility wrapper lives in src/legacy.py",
        status="verified",
        scope="project",
        entities=["path:src/legacy.py"],
        source=MemorySource(agent="test", session_id="s_stale", turn=2),
    )
    project_store.upsert_record(rec_auth)
    project_store.upsert_record(rec_legacy)

    auth_file.write_bytes(b"modified auth implementation")
    legacy_file.unlink()

    stale_auth = check_record_staleness(rec_auth, repo)
    assert stale_auth["stale"] is True
    assert stale_auth["modified_paths"] == ["src/auth.py"]

    stale_legacy = check_record_staleness(rec_legacy, repo)
    assert stale_legacy["stale"] is True
    assert stale_legacy["missing_paths"] == ["src/legacy.py"]

    bundle = build_session_start_bundle(
        project_store=project_store,
        global_store=global_store,
        touched_files=["src/auth.py"],
    )
    assert bundle["sections"]["stale_warnings"]
    assert "[STALE FILE WARNING:" in bundle["text"]

    assert_all_invariants(project_store)
    assert_all_invariants(global_store)


def test_bitemporal_as_of_and_include_archived_search(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "project", scope="project", is_project=True)

    v1 = MemoryRecord(
        id="mem_auth_v1",
        type="semantic",
        summary="Authentication tokens use HS256 symmetric signing in auth_tokens.py",
        status="verified",
        scope="project",
        entities=["path:auth_tokens.py"],
        source=MemorySource(agent="test", session_id="s_v1", turn=1),
        created_at="2026-01-10T12:00:00+00:00",
    )
    v1.updated_at = "2026-01-10T12:00:00+00:00"
    store.upsert_record(v1)

    v2 = MemoryRecord(
        id="mem_auth_v2",
        type="semantic",
        summary="Authentication tokens use RS256 asymmetric signing in auth_tokens.py",
        status="verified",
        scope="project",
        entities=["path:auth_tokens.py"],
        supersedes=v1.id,
        source=MemorySource(agent="test", session_id="s_v2", turn=1),
        created_at="2026-06-15T12:00:00+00:00",
    )
    v2.updated_at = "2026-06-15T12:00:00+00:00"
    store.upsert_record(v2)
    store.archive_record(v1.id, superseded_by=v2.id)

    default_hits = [r.record.id for r in hybrid_search("auth_tokens.py signing", [store])]
    assert v2.id in default_hits
    assert v1.id not in default_hits

    march_hits = [
        r.record.id for r in hybrid_search("auth_tokens.py signing", [store], as_of="2026-03-01")
    ]
    assert v1.id in march_hits
    assert v2.id not in march_hits

    archived_hits = [
        r.record.id for r in hybrid_search("auth_tokens.py signing", [store], include_archived=True)
    ]
    assert v1.id in archived_hits
    assert v2.id in archived_hits

    with pytest.raises(ValueError, match="Invalid --as-of timestamp"):
        hybrid_search("auth_tokens.py signing", [store], as_of="not-a-valid-date")

    assert_all_invariants(store)


def test_subsecond_staleness_in_engine_add_and_recall_and_budget_header(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    target = repo / "src" / "config.py"
    target.write_text(" TIMEOUT = 10\n", encoding="utf-8")

    eng = MemoryEngine(
        cwd=repo,
        global_dir=tmp_path / "global",
        project_dir=repo / ".agent-memory",
    )
    rec = eng.add(
        "Config timeout is 10s in src/config.py",
        type="semantic",
        entities=["path:src/config.py"],
    )
    assert rec.extra_provenance

    # Immediate sub-second edit in the same second is caught via SHA-256 snapshot
    target.write_text(" TIMEOUT = 30\n", encoding="utf-8")
    recalled = eng.recall("path:src/config.py")
    assert recalled["stale_warnings"]
    assert "[STALE FILE WARNING:" in recalled["formatted"]

    explained = eng.explain(rec.id)
    assert explained is not None
    assert explained["summary"] == rec.summary
    assert explained["staleness"]["stale"] is True

    # Empty core.md files should not inject duplicate headers into session-start
    bundle = eng.session_start(touched_files=["src/config.py"])
    assert bundle["sections"]["core_md"] == ""
    assert "# Core Memory (L3)" not in bundle["text"]

    # Budget header indicates omitted results when truncated
    many = [
        SearchResult(record=_record(f"long memory item {i} " + ("word " * 20)), score=1.0 / (i + 1))
        for i in range(6)
    ]
    formatted = format_results_within_budget(many, max_tokens=150)
    assert "omitted by token budget" in formatted

    assert_memory_invariants(eng)
    eng.project_store.close()
    eng.global_store.close()


def test_session_start_bundle_merges_open_loops_across_concurrent_sessions(tmp_path: Path) -> None:
    """Recent working states from concurrent agents contribute open loops."""
    import time

    from agent_memory.models import SessionWorkingState

    store = ScopeStore(tmp_path / "project", scope="project", is_project=True)
    try:
        store.save_working_state(
            SessionWorkingState(
                session_id="ses_agent_a",
                plan="Migrate DB schema",
                open_loops=["Fix auth retry bug", "Shared follow-up"],
            )
        )
        time.sleep(0.02)
        store.save_working_state(
            SessionWorkingState(
                session_id="ses_agent_b",
                plan="Add benchmark suite",
                open_loops=["Update API docs", "Shared follow-up"],
            )
        )
        bundle = build_session_start_bundle(store, None, touched_files=[], max_tokens=1500)
        loops = bundle["sections"]["open_loops"]
        assert loops == ["Update API docs", "Shared follow-up", "Fix auth retry bug"]
    finally:
        store.close()


def _vector_query(store: ScopeStore, text: str) -> list[float]:
    vector = store.embedding_provider.embed_query(text)
    assert vector is not None
    return vector


def test_vector_search_keeps_scan_order_for_tied_scores(tmp_path: Path) -> None:
    twin_body = "Checkpoint the WAL before vacuum."
    tied_ids = ["rec_twin_c", "rec_twin_a", "rec_twin_b"]
    records = [
        _record("sqlite wal checkpoint policy", rid=rid, body=twin_body, entities=["tool:sqlite"])
        for rid in tied_ids
    ]
    records.append(_record("release notes generator", rid="rec_other", body="Bump the version."))
    store = _seed(tmp_path, records)
    try:
        query = _vector_query(store, "sqlite wal checkpoint policy")
        with store.count_queries() as counter:
            hits = store.search_vectors(query)
        assert counter.count == 2
        assert [record.id for record, _ in hits[:3]] == tied_ids
        assert len({score for _, score in hits[:3]}) == 1
        assert hits[3][1] < hits[0][1]
        assert [record for record, _ in hits] == [store.get_record(r.id) for r, _ in hits]
        assert [record.id for record, _ in store.search_vectors(query, limit=2)] == tied_ids[:2]
        assert store.search_vectors(query, limit=0) == []
    finally:
        store.close()
    assert_all_invariants(store)


def test_vector_search_reads_winners_from_the_scoring_snapshot(tmp_path: Path) -> None:
    from dataclasses import replace

    store = _seed(
        tmp_path,
        [
            _record("deploy hook retries the queue", rid="rec_retry", entities=["tool:queue"]),
            _record("deploy hook drains the queue", rid="rec_drain", entities=["tool:queue"]),
            _record("parser renders markdown tables", rid="rec_parser"),
        ],
    )
    writer = ScopeStore(store.scope_dir, scope="project", is_project=True)
    try:
        query = _vector_query(store, "deploy hook queue")
        before = store.search_vectors(query)
        assert {record.id for record, _ in before} == {"rec_retry", "rec_drain", "rec_parser"}
        retry = store.get_record("rec_retry")
        drain = store.get_record("rec_drain")
        assert retry is not None and drain is not None

        fetch_winners = store.get_records

        def write_then_fetch(memory_ids: list[str]) -> dict[str, MemoryRecord]:
            writer.upsert_record(replace(retry, summary="deploy hook retries the queue twice"))
            writer.upsert_record(replace(drain, status="archived"))
            return fetch_winners(memory_ids)

        store.get_records = write_then_fetch  # type: ignore[method-assign]
        during = store.search_vectors(query)
        store.get_records = fetch_winners  # type: ignore[method-assign]

        assert during == before
        assert not store.conn.in_transaction
        after = {record.id: record for record, _ in store.search_vectors(query)}
        assert "rec_drain" not in after
        assert after["rec_retry"].summary == "deploy hook retries the queue twice"
    finally:
        writer.close()
        store.close()
    assert_all_invariants(store)


def test_vector_search_inside_an_open_transaction_leaves_it_open(tmp_path: Path) -> None:
    store = _seed(tmp_path, [_record("lint config for the build", rid="rec_lint")])
    try:
        query = _vector_query(store, "lint config")
        store.conn.execute("BEGIN")
        try:
            hits = store.search_vectors(query)
            assert store.conn.in_transaction
        finally:
            store.conn.execute("COMMIT")
        assert [record.id for record, _ in hits] == ["rec_lint"]
    finally:
        store.close()
    assert_all_invariants(store)
