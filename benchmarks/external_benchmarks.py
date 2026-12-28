#!/usr/bin/env python3
"""Local-fixture and mode/scale benchmarks for Agent Memory.

Exercises three deterministic, zero-network benchmark tracks. The first two are
**local fixtures shaped like** two published memory evaluations; they are written
inline in this file, they are not those datasets, and no number here is
comparable to a published LoCoMo or LongMemEval result.

1. ``locomo-shaped-local-fixture`` — 5 categories, 6 records, 10 queries
   (2 per category), exercising multi-session recall.
2. ``longmemeval-shaped-local-fixture`` — 5 competencies, 6 records, 8 queries
   (2 per category, 1 for information_extraction), exercising ``--as-of`` and
   ``correct``.
3. ``mode-and-scale`` — head-to-head ``native-no-vectors`` vs.
   ``native-hybrid-hash`` on ``memory_comparison.json`` plus write/rebuild/query
   scaling curves.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import platform
import shutil
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
for _candidate in (str(REPO_ROOT), str(REPO_ROOT / "src")):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from conformance.adapters.agent_memory import AgentMemoryAdapter  # noqa: E402
from conformance.metrics import (  # noqa: E402
    QueryOutcome,
    aggregate,
    aggregate_by_category,
    latency_summary,
    score_query,
)
from conformance.retrieval import load_fixture, run_retrieval  # noqa: E402

from agent_memory.config import EmbeddingConfig, MemoryConfig  # noqa: E402
from agent_memory.corrections import amend_record  # noqa: E402
from agent_memory.embeddings import HashEmbeddingProvider  # noqa: E402
from agent_memory.engine import MemoryEngine  # noqa: E402
from agent_memory.models import MemoryRecord, MemorySource  # noqa: E402

COMPARISON_FIXTURE = REPO_ROOT / "benchmarks" / "fixtures" / "memory_comparison.json"


def _open_engine(root: Path, *, vectors_enabled: bool = False) -> MemoryEngine:
    project_dir = root / "project" / ".agent-memory"
    global_dir = root / "global" / ".agent-memory"
    cfg = MemoryConfig(
        global_dir=global_dir,
        project_dir=project_dir,
        project_name="external-bench",
        embedding=EmbeddingConfig(enabled=vectors_enabled),
    )
    return MemoryEngine(cwd=root / "project", config=cfg)


def _close_engine(engine: MemoryEngine | None) -> None:
    if engine is None:
        return
    for store in engine.active_stores():
        with contextlib.suppress(Exception):
            store.close()


def _workdir(tmp_root: Path | None, name: str) -> tuple[Path, bool]:
    if tmp_root is not None:
        target = Path(tmp_root) / name
        target.mkdir(parents=True, exist_ok=True)
        return target, False
    return Path(tempfile.mkdtemp(prefix=f"am-{name}-")), True


def _run_queries(
    engine: MemoryEngine,
    specs: list[tuple[str, str, str, tuple[str, ...]]],
    *,
    limit: int = 10,
) -> tuple[list[QueryOutcome], list[float]]:
    outcomes: list[QueryOutcome] = []
    latencies: list[float] = []
    for query_id, category, query, relevant_ids in specs:
        t0 = time.perf_counter()
        results = engine.search(query, scope="project", limit=limit)
        latencies.append((time.perf_counter() - t0) * 1000.0)
        ranked_ids = [res.record.id for res in results]
        outcomes.append(score_query(query_id, category, query, ranked_ids, relevant_ids))
    return outcomes, latencies


def run_locomo_eval(tmp_root: Path | None = None) -> dict[str, Any]:
    """Run a 5-category LoCoMo-*shaped* local fixture (6 records, 2 queries per category).

    This is not the LoCoMo dataset; the numbers are not comparable to it.
    """
    root, cleanup = _workdir(tmp_root, "locomo")
    engine: MemoryEngine | None = None
    try:
        engine = _open_engine(root, vectors_enabled=False)
        s1 = engine.add(
            "Alice moved the billing worker deployment from us-east-1 to eu-central-1 in January 2026.",
            type="episodic",
            entities=["topic:billing-worker", "topic:alice"],
            session_id="locomo_ses_01",
            turn=1,
        )
        s2 = engine.add(
            "Bob configured the Redis Sentinel failover quorum to 3 nodes for session caching.",
            type="semantic",
            entities=["topic:redis-sentinel", "topic:bob"],
            session_id="locomo_ses_01",
            turn=4,
        )
        s3 = engine.add(
            f"The billing worker outage on 2026-02-14 was caused by an expired mTLS certificate (linked to [[{s1.id}]]).",
            type="episodic",
            entities=["topic:billing-worker", "error:mtls-expired"],
            session_id="locomo_ses_02",
            turn=2,
        )
        s4 = engine.add(
            "We chose PostgreSQL 16 logical replication over Debezium CDC to keep zero-broker operational simplicity.",
            type="semantic",
            entities=["topic:postgres-replication", "topic:architecture"],
            session_id="locomo_ses_03",
            turn=3,
        )
        s5 = engine.add(
            "In the March architecture review, Carol replaced Celery queues with Dramatiq for lower retry latency.",
            type="episodic",
            entities=["topic:task-queue", "topic:carol"],
            session_id="locomo_ses_04",
            turn=5,
        )
        s6 = engine.add(
            f"Follow-up remediation after [[{s3.id}]]: Alice automated mTLS certificate rotation every 14 days via cert-manager.",
            type="procedural",
            entities=["topic:billing-worker", "tool:cert-manager", "topic:alice"],
            session_id="locomo_ses_05",
            turn=1,
        )
        specs: list[tuple[str, str, str, tuple[str, ...]]] = [
            ("loc-sh-1", "single_hop", "Redis Sentinel failover quorum nodes", (s2.id,)),
            ("loc-sh-2", "single_hop", "Carol replaced Celery queues Dramatiq", (s5.id,)),
            (
                "loc-mh-1",
                "multi_hop",
                "billing worker region and certificate rotation remediation",
                (s1.id, s3.id, s6.id),
            ),
            (
                "loc-mh-2",
                "multi_hop",
                "Alice billing worker outage cert-manager",
                (s1.id, s3.id, s6.id),
            ),
            (
                "loc-tmp-1",
                "temporal",
                "billing worker outage 2026-02-14 mTLS certificate",
                (s3.id,),
            ),
            (
                "loc-tmp-2",
                "temporal",
                "January 2026 billing worker eu-central-1 migration",
                (s1.id,),
            ),
            (
                "loc-od-1",
                "open_domain",
                "Why choose PostgreSQL 16 logical replication over Debezium CDC?",
                (s4.id,),
            ),
            (
                "loc-od-2",
                "open_domain",
                "How was the billing worker certificate rotation automated?",
                (s6.id,),
            ),
            ("loc-adv-1", "adversarial", "Quantum lithography fab schedule in Taipei", ()),
            ("loc-adv-2", "adversarial", "Submarine sonar telemetry calibration table", ()),
        ]
        outcomes, latencies = _run_queries(engine, specs)
        return {
            "benchmark": "locomo-shaped-local-fixture",
            "records": 6,
            "summary": aggregate(outcomes),
            "by_category": aggregate_by_category(outcomes),
            "latency": latency_summary(latencies),
            "queries": [o.as_dict() for o in outcomes],
        }
    finally:
        _close_engine(engine)
        if cleanup:
            shutil.rmtree(root, ignore_errors=True)


def run_longmemeval(tmp_root: Path | None = None) -> dict[str, Any]:
    """Run a 5-competency LongMemEval-*shaped* local fixture (6 records, 8 queries).

    This is not the LongMemEval dataset; the numbers are not comparable to it.
    """
    root, cleanup = _workdir(tmp_root, "longmemeval")
    engine: MemoryEngine | None = None
    try:
        engine = _open_engine(root, vectors_enabled=False)
        store = engine.target_store("project")
        assert store is not None

        ie_rec = engine.add(
            "API gateway rate limiter uses sliding window 120 requests per minute per tenant key.",
            type="semantic",
            entities=["topic:rate-limiter"],
            session_id="lme_s1",
        )
        mr_a = engine.add(
            "Checkout payments service delegates card tokenization to vault-proxy service.",
            type="semantic",
            entities=["topic:payments-checkout", "tool:vault-proxy"],
            session_id="lme_s2",
        )
        mr_b = engine.add(
            f"Vault-proxy timeout threshold is 1800ms with 2 retries before circuit break (see [[{mr_a.id}]]).",
            type="semantic",
            entities=["topic:payments-checkout", "tool:vault-proxy"],
            session_id="lme_s3",
        )

        # Temporal reasoning: deterministic historical interval [Jan 10, Mar 1) vs [Mar 1, open).
        tr_rec = store.upsert_record(
            MemoryRecord(
                id="mem_lme_temporal",
                type="semantic",
                summary="Primary artifact bucket sits in legacy-bucket-alpha",
                body="Artifacts were stored in legacy-bucket-alpha during Q1.",
                status="provisional",
                scope="project",
                entities=["topic:artifacts"],
                source=MemorySource(agent="bench", session_id="lme_s4", turn=1),
                created_at="2026-01-10T10:00:00Z",
                effective_from="2026-01-10T10:00:00Z",
            )
        )
        amend_res = amend_record(
            store,
            tr_rec.id,
            summary="Primary artifact bucket sits in prod-bucket-omega",
            body="Migrated artifacts to prod-bucket-omega on March 1.",
            reason="Q1 storage migration",
            now="2026-03-01T10:00:00Z",
        )
        assert amend_res.get("ok") is True

        # Knowledge updates: both amend and supersede via public engine.correct.
        ku_amend = engine.add(
            "Staging database pool max_connections is 25",
            type="semantic",
            confidence="agent-inferred",
            entities=["topic:db-pool"],
            session_id="lme_s5",
        )
        ku_super = engine.add(
            "Search telemetry exporter uses legacy-statsd-daemon on port 8125",
            type="semantic",
            confidence="agent-inferred",
            entities=["topic:telemetry-exporter"],
            session_id="lme_s5",
        )
        pre_update_ts = ku_super.created_at
        time.sleep(0.002)

        amend_out = engine.correct(
            ku_amend.id,
            content="Staging database pool max_connections is 80",
            mode="amend",
            reason="Scaled staging pool",
        )
        assert amend_out.get("ok") is True
        super_out = engine.correct(
            ku_super.id,
            content="Search telemetry exporter uses otel-collector over gRPC 4317",
            mode="supersede",
            reason="Migrated to OpenTelemetry",
        )
        assert super_out.get("ok") is True
        successor_id = str(super_out["id"])

        specs: list[tuple[str, str, str, tuple[str, ...]]] = [
            (
                "lme-ie-1",
                "information_extraction",
                "API gateway rate limiter sliding window tenant key",
                (ie_rec.id,),
            ),
            (
                "lme-mr-1",
                "multi_session_reasoning",
                "payments card tokenization vault-proxy timeout circuit break",
                (mr_a.id, mr_b.id),
            ),
            (
                "lme-ku-1",
                "knowledge_updates",
                "Staging database pool max_connections",
                (ku_amend.id,),
            ),
            ("lme-ku-2", "knowledge_updates", "Search telemetry exporter", (successor_id,)),
            ("lme-abs-1", "abstention", "Zeppelin hydrogen buoyancy ballast specification", ()),
            ("lme-abs-2", "abstention", "Pleistocene permafrost mammoth isotope index", ()),
        ]
        outcomes, latencies = _run_queries(engine, specs)

        # Explicitly score Temporal Reasoning via as_of queries.
        as_of_old = engine.search(
            "artifact bucket", scope="project", as_of="2026-02-01T00:00:00Z", limit=5
        )
        as_of_new = engine.search(
            "artifact bucket", scope="project", as_of="2026-04-01T00:00:00Z", limit=5
        )
        tr_old_ok = (
            bool(as_of_old)
            and "legacy-bucket-alpha" in as_of_old[0].record.content
            and "prod-bucket-omega" not in as_of_old[0].record.content
        )
        tr_new_ok = (
            bool(as_of_new)
            and "prod-bucket-omega" in as_of_new[0].record.content
            and "legacy-bucket-alpha" not in as_of_new[0].record.content
        )
        outcomes.append(
            score_query(
                "lme-tr-old",
                "temporal_reasoning",
                "artifact bucket @ 2026-02-01",
                [r.record.id for r in as_of_old] if tr_old_ok else [],
                (tr_rec.id,),
            )
        )
        outcomes.append(
            score_query(
                "lme-tr-new",
                "temporal_reasoning",
                "artifact bucket @ 2026-04-01",
                [r.record.id for r in as_of_new] if tr_new_ok else [],
                (tr_rec.id,),
            )
        )

        # Verify Knowledge Update invariants (current hides superseded; as_of recovers prior).
        current_super = engine.search("Search telemetry exporter", scope="project", limit=5)
        past_super = engine.search(
            "Search telemetry exporter", scope="project", as_of=pre_update_ts, limit=5
        )
        current_ids = [r.record.id for r in current_super]
        past_ids = [r.record.id for r in past_super]
        ku_amend_hits = engine.search(
            "Staging database pool max_connections", scope="project", limit=5
        )
        amend_ok = (
            bool(ku_amend_hits)
            and "80" in ku_amend_hits[0].record.content
            and "25" not in ku_amend_hits[0].record.content
        )
        supersede_ok = (
            successor_id in current_ids
            and ku_super.id not in current_ids
            and ku_super.id in past_ids
        )

        summary = aggregate(outcomes)
        return {
            "benchmark": "longmemeval-shaped-local-fixture",
            "summary": summary,
            "by_category": aggregate_by_category(outcomes),
            "latency": latency_summary(latencies),
            "competency_checks": {
                "temporal_as_of_passed": tr_old_ok and tr_new_ok,
                "amend_update_passed": amend_ok,
                "supersede_invalidation_passed": supersede_ok,
                "abstention_empty_rate": summary["unanswerable"]["empty_result_rate"],
            },
            "queries": [o.as_dict() for o in outcomes],
        }
    finally:
        _close_engine(engine)
        if cleanup:
            shutil.rmtree(root, ignore_errors=True)


def _force_provider(engine: MemoryEngine, provider: Any) -> None:
    """Point the engine and every store at one explicit embedding provider.

    The provider is otherwise chosen by environment (``fastembed`` when the
    package is importable, the deterministic hash embedder when it is not), so a
    mode label would silently mean different things on different machines.
    """
    engine.embedding_provider = provider
    for store in engine.active_stores():
        store.embedding_provider = provider


def _run_hybrid_comparison(root: Path, *, mode: str, provider: str) -> dict[str, Any]:
    """Run memory_comparison.json through MemoryEngine with one explicit provider.

    ``provider`` is ``hash`` (deterministic offline embedder, dim 384) or
    ``fastembed`` (the shipped dense backend, model downloaded on first use).
    """
    fixture = load_fixture(COMPARISON_FIXTURE)
    engine: MemoryEngine | None = None
    try:
        engine = _open_engine(root / mode, vectors_enabled=True)
        if provider == "hash":
            _force_provider(engine, HashEmbeddingProvider())
        id_map: dict[str, str] = {}
        t_add0 = time.perf_counter()
        for rec in fixture.records:
            saved = engine.add(rec.content, scope="project")
            id_map[saved.id] = rec.id
        insertion_s = time.perf_counter() - t_add0

        t_idx0 = time.perf_counter()
        engine.sync()
        index_s = time.perf_counter() - t_idx0

        cold_ms: list[float] = []
        warm_ms: list[float] = []
        outcomes: list[QueryOutcome] = []
        for q in fixture.queries:
            t0 = time.perf_counter()
            hits = engine.search(q.query, scope="project", limit=10)
            cold_ms.append((time.perf_counter() - t0) * 1000.0)
            ranked = [id_map[h.record.id] for h in hits if h.record.id in id_map]
            outcomes.append(score_query(q.id, q.category, q.query, ranked, q.relevant_ids))

        for _pass in range(3):
            for q in fixture.queries:
                t0 = time.perf_counter()
                engine.search(q.query, scope="project", limit=10)
                warm_ms.append((time.perf_counter() - t0) * 1000.0)

        return {
            "mode": mode,
            "provider": provider,
            "insertion_seconds": round(insertion_s, 4),
            "index_seconds": round(index_s, 4),
            "summary": aggregate(outcomes),
            "by_category": aggregate_by_category(outcomes),
            "latency": {"cold": latency_summary(cold_ms), "warm": latency_summary(warm_ms)},
        }
    finally:
        _close_engine(engine)


def run_mode_and_scale_eval(
    tmp_root: Path | None = None,
    scales: tuple[int, ...] = (50, 200, 1000),
) -> dict[str, Any]:
    """Compare lexical-only vs. hybrid-hash modes and measure scaling curves."""
    root, cleanup = _workdir(tmp_root, "mode-scale")
    try:
        fixture = load_fixture(COMPARISON_FIXTURE)
        adapter = AgentMemoryAdapter(root / "no_vectors")
        lexical_res = run_retrieval(adapter, fixture, top_k=10, warm_passes=3)
        lexical_dict = {
            "mode": lexical_res.mode or adapter.mode,
            "insertion_seconds": round(lexical_res.insertion_seconds, 4),
            "index_seconds": round(lexical_res.index_seconds, 4),
            "summary": lexical_res.summary,
            "by_category": lexical_res.by_category,
            "latency": {"cold": lexical_res.cold_latency, "warm": lexical_res.warm_latency},
        }
        mode_rows = [
            _run_hybrid_comparison(root, mode="native-hybrid-hash", provider="hash"),
        ]
        if importlib.util.find_spec("fastembed") is not None:
            # The dense leg this project actually ships, measured on the same
            # fixture. Skipped (and reported as skipped) without fastembed.
            mode_rows.append(
                _run_hybrid_comparison(root, mode="native-hybrid-fastembed", provider="fastembed")
            )

        scale_rows: list[dict[str, Any]] = []
        for count in scales:
            scale_root = root / f"scale_{count}"
            eng: MemoryEngine | None = None
            try:
                eng = _open_engine(scale_root, vectors_enabled=False)
                t0 = time.perf_counter()
                for idx in range(count):
                    eng.add(
                        f"Service-{idx % 10} operational note {idx}: retry budget and pool limit {100 + idx}.",
                        type="semantic" if idx % 2 == 0 else "episodic",
                        entities=[f"topic:svc-{idx % 10}", "repo:core"],
                        session_id=f"scale_{idx // 10}",
                    )
                add_s = time.perf_counter() - t0
                t_sync = time.perf_counter()
                eng.sync(rebuild=True)
                rebuild_ms = (time.perf_counter() - t_sync) * 1000.0
                q_ms: list[float] = []
                for q_idx in range(10):
                    tq = time.perf_counter()
                    eng.search(
                        f"Service-{q_idx % 10} retry budget pool limit", scope="project", limit=5
                    )
                    q_ms.append((time.perf_counter() - tq) * 1000.0)
                store = eng.target_store("project")
                db_bytes = store.db_path.stat().st_size if store and store.db_path.is_file() else 0
                scale_rows.append(
                    {
                        "records": count,
                        "add_seconds": round(add_s, 4),
                        "records_per_sec": round(count / max(add_s, 1e-6), 2),
                        "rebuild_ms": round(rebuild_ms, 2),
                        "search_latency": latency_summary(q_ms),
                        "db_bytes": db_bytes,
                    }
                )
            finally:
                _close_engine(eng)

        return {
            "benchmark": "mode-and-scale",
            "mode_comparison": [lexical_dict, *mode_rows],
            "scale_curve": scale_rows,
        }
    finally:
        if cleanup:
            shutil.rmtree(root, ignore_errors=True)


def _git_revision() -> str:
    """Best-effort short commit of the checkout, or ``unknown``."""
    import subprocess

    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - no git on PATH
        return "unknown"
    return out.stdout.strip() or "unknown"


def run_all_external_benchmarks(
    tmp_root: Path | None = None,
    scales: tuple[int, ...] = (50, 200, 1000),
) -> dict[str, Any]:
    """Run all three local-fixture/mode/scale benchmark suites and return one payload."""
    return {
        "generated_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "provenance": {
            "git_revision": _git_revision(),
            "python": platform.python_version(),
            "platform": platform.platform(),
        },
        "locomo": run_locomo_eval(tmp_root=tmp_root),
        "longmemeval": run_longmemeval(tmp_root=tmp_root),
        "mode_and_scale": run_mode_and_scale_eval(tmp_root=tmp_root, scales=scales),
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    """Format the multi-suite benchmark output as a readable Markdown report."""
    provenance = report.get("provenance", {})
    lines = [
        "# Local Fixture & Mode/Scale Benchmark Report",
        "",
        f"- Generated: `{report['generated_at']}`",
        f"- Revision: `{provenance.get('git_revision', 'unknown')}` on "
        f"{provenance.get('platform', 'unknown')} (Python {provenance.get('python', 'unknown')})",
        "- The first two suites are **local fixtures shaped like** the LoCoMo and LongMemEval "
        "evaluations: 6 records each, 2 queries per category, written inline in "
        "`benchmarks/external_benchmarks.py`. They are **not** those datasets and no number "
        "here is comparable to a published LoCoMo or LongMemEval result.",
        "- The scale curve is a single-machine curve over generated records; treat its upper "
        "bound as the largest size actually measured.",
        "",
    ]
    for key, title in (
        ("locomo", "LoCoMo-shaped local fixture (5 categories, n = 2 per category)"),
        ("longmemeval", "LongMemEval-shaped local fixture (5 competencies, n = 2 per category)"),
    ):
        suite = report[key]
        s = suite["summary"]
        lines.extend(
            [
                f"## {title}",
                "",
                "| Category | Queries | Hit@1 | Hit@5 | Recall@5 | MRR@10 | nDCG@10 |",
                "|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for cat, m in suite["by_category"].items():
            q_cnt = m["answerable_queries"] or m["unanswerable_queries"]
            if not m["answerable_queries"]:
                # An abstention-only category has no answerable query: it is not a
                # retrieval miss, so it is reported as not applicable rather than 0.000.
                lines.append(f"| {cat} (unanswerable only) | {q_cnt} | — | — | — | — | — |")
                continue
            lines.append(
                f"| {cat} | {q_cnt} | {m['hit_at']['1']:.3f} | {m['hit_at']['5']:.3f} | "
                f"{m['recall_at']['5']:.3f} | {m['mrr_at_10']:.3f} | {m['ndcg_at_10']:.3f} |"
            )
        lines.append(
            f"| **overall (answerable)** | **{s['answerable_queries']}** | **{s['hit_at']['1']:.3f}** | "
            f"**{s['hit_at']['5']:.3f}** | **{s['recall_at']['5']:.3f}** | **{s['mrr_at_10']:.3f}** | **{s['ndcg_at_10']:.3f}** |"
        )
        lines.extend(
            [
                "",
                f"- Unanswerable empty-result rate: `{s['unanswerable']['empty_result_rate']:.3f}`",
            ]
        )
        if "competency_checks" in suite:
            lines.append(f"- Competency checks: `{json.dumps(suite['competency_checks'])}`")
        lines.append("")

    ms = report["mode_and_scale"]
    lines.extend(
        [
            "## Mode Comparison (`memory_comparison.json`)",
            "",
            "| Mode | Hit@1 | Hit@5 | Recall@5 | MRR@10 | nDCG@10 | Warm p50 (ms) | Warm p95 (ms) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for row in ms["mode_comparison"]:
        s = row["summary"]
        w = row["latency"]["warm"]
        lines.append(
            f"| {row['mode']} | {s['hit_at']['1']:.3f} | {s['hit_at']['5']:.3f} | {s['recall_at']['5']:.3f} | "
            f"{s['mrr_at_10']:.3f} | {s['ndcg_at_10']:.3f} | {w['p50_ms']:.2f} | {w['p95_ms']:.2f} |"
        )
    lines.extend(
        [
            "",
            "## Scale Curve",
            "",
            "| Records | Write Time (s) | Throughput (rec/s) | Rebuild (ms) | Search p50 (ms) | Search p95 (ms) | DB Size (KB) |",
            "|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for row in ms["scale_curve"]:
        sl = row["search_latency"]
        lines.append(
            f"| {row['records']} | {row['add_seconds']:.3f} | {row['records_per_sec']:.1f} | "
            f"{row['rebuild_ms']:.1f} | {sl['p50_ms']:.2f} | {sl['p95_ms']:.2f} | {row['db_bytes'] / 1024:.1f} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the LoCoMo/LongMemEval-shaped local fixtures plus the mode & scale benchmarks"
    )
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    parser.add_argument(
        "--report", type=str, default=None, help="Write JSON and companion .md report"
    )
    parser.add_argument(
        "--scales", type=int, nargs="+", default=[50, 200, 1000], help="Scale corpus sizes"
    )
    args = parser.parse_args(argv)

    report = run_all_external_benchmarks(scales=tuple(args.scales))
    md = render_markdown_report(report)
    if args.report:
        out = Path(args.report)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        out.with_suffix(".md").write_text(md, encoding="utf-8")

    print(json.dumps(report, indent=2) if args.json else md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
