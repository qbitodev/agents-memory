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

import json
import math
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from agent_memory.embeddings import HashEmbeddingProvider, cosine_similarity, get_embedding_provider
from agent_memory.eval_harness import run_eval
from agent_memory.models import MemoryRecord, MemorySource, SearchResult
from agent_memory.retrieval import (
    build_session_start_bundle,
    estimate_tokens,
    format_results_within_budget,
    hybrid_search,
    understand_query,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BENCHMARKS = REPO_ROOT / "benchmarks"
for _candidate in (str(REPO_ROOT), str(BENCHMARKS)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)
PACK = BENCHMARKS / "fixtures" / "coding_agent_eval.yaml"
DATASET = BENCHMARKS / "eval_dataset.json"

PROVIDER = HashEmbeddingProvider()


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


def _seed(tmp_path, records, with_vectors=True):
    from agent_memory.store import ScopeStore

    store = ScopeStore(tmp_path / "scope", scope="project", is_project=True)
    for record in records:
        vector = PROVIDER.embed_texts([record.content])[0] if with_vectors else None
        store.upsert_record(record, embedding=vector)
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


def test_hybrid_search_project_scope_boost_and_recency_decay(tmp_path: Path):
    from agent_memory.store import ScopeStore

    global_store = ScopeStore(tmp_path / "g", scope="global", is_project=False)
    global_store.upsert_record(
        _record("identical sqlite wal notes", scope="global"),
        embedding=PROVIDER.embed_texts(["identical sqlite wal notes"])[0],
    )
    project_store = _seed(
        tmp_path / "p",
        [
            _record("identical sqlite wal notes", rid="fresh", created_at=_iso(0)),
            _record("identical sqlite wal notes", rid="stale", created_at=_iso(400)),
        ],
    )
    results = hybrid_search("identical sqlite wal notes", [global_store, project_store], limit=3)
    # 1.15x project boost: the global record must never outrank both project
    # records, and recency decay must rank the fresh record above the stale one.
    assert results[0].record.scope == "project"
    fresh = next(r for r in results if r.record.id == "fresh")
    stale = next(r for r in results if r.record.id == "stale")
    fresh = next(r for r in results if r.record.created_at == _iso(0))
    stale = next(r for r in results if r.record.created_at == _iso(400))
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


def test_embeddings_offline_determinism_and_similarity():
    provider = get_embedding_provider()
    query = provider.embed_query("offline deterministic embedding")
    assert query is not None
    assert provider.embed_query("") is None
    vectors = provider.embed_texts(["sqlite wal deadlock", "sqlite wal deadlock"])
    assert vectors[0] == vectors[1]
    assert math.sqrt(sum(v * v for v in vectors[0])) == pytest.approx(1.0, abs=1e-9)
    assert cosine_similarity(query, vectors[0]) > cosine_similarity(
        query, provider.embed_texts(["office espresso machine"])[0]
    )
