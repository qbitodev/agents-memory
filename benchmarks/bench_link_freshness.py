#!/usr/bin/env python3
"""Median managed-upsert latency in bulk-loaded scopes, one fresh process per size.

Every ``upsert_record`` rebuilds the scope's automatic links, which checks each
record's vector freshness. Records share entities in groups of ten so the link
graph is populated. Also reports two rows the freshness check does not reach
(unchanged ``refresh_embeddings`` pass, authored-link rebuild) and a hash of the
final link graph so before/after runs can be compared for identical output.

Run from the repository root: .venv/bin/python -m benchmarks.bench_link_freshness
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from agent_memory.embedding_preparation import document_embedding_text, prepare_document_embedding
from agent_memory.memory_links import replace_explicit_links
from agent_memory.models import MemoryRecord
from agent_memory.store import ScopeStore

NOW = "2026-01-15T10:00:00Z"
GROUP = 10
LINK_COLUMNS = (
    "source_id, target_id, relation, origin, via, score, backend, model, dimensions, "
    "algorithm, space_key, source_fingerprint, target_fingerprint, dangling"
)


def _record(index: int) -> MemoryRecord:
    return MemoryRecord(
        id=f"mem_{index:06d}",
        type="semantic",
        summary=f"Fact {index}: service {index % 97} listens on port {1000 + index}",
        body=f"Context for record {index}. " * 8,
        status="verified",
        entities=[f"topic:group-{index // GROUP}"],
    )


def build_store(root: Path, size: int) -> ScopeStore:
    """Bulk-load ``size`` indexed records with current vectors, then build the link graph."""
    store = ScopeStore(root / "project", scope="project", is_project=True)
    with store.conn:
        for index in range(size):
            record = _record(index)
            prepared = prepare_document_embedding(
                store.embedding_provider, document_embedding_text(record)
            )
            assert prepared is not None
            store.conn.execute(
                "INSERT INTO memories(id, type, level, status, scope, summary, body, entities, "
                "rel_path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.id,
                    record.type,
                    record.level,
                    record.status,
                    record.scope,
                    record.summary,
                    record.body,
                    json.dumps(record.entities),
                    f"semantic/{record.id}.md",
                    NOW,
                    NOW,
                ),
            )
            store.conn.execute(
                "INSERT INTO vector_embeddings(memory_id, dim, vector_json, space_key, "
                "space_json, content_fingerprint, embedded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record.id,
                    len(prepared.vector),
                    json.dumps(prepared.vector),
                    prepared.space.key,
                    json.dumps(prepared.space.to_dict()),
                    prepared.fingerprint,
                    NOW,
                ),
            )
    store.refresh_memory_links()
    return store


def median_ms(operation: Callable[[int], object], runs: int) -> float:
    operation(-1)
    samples = []
    for run in range(runs):
        start = time.perf_counter()
        operation(run)
        samples.append((time.perf_counter() - start) * 1000)
    return statistics.median(samples)


def graph_digest(store: ScopeStore) -> tuple[int, str]:
    rows = store.conn.execute(
        f"SELECT {LINK_COLUMNS} FROM memory_links ORDER BY origin, source_id, target_id, relation"
    ).fetchall()
    payload = json.dumps([list(row) for row in rows]).encode("utf-8")
    return len(rows), hashlib.sha256(payload).hexdigest()[:12]


def measure(size: int, runs: int) -> str:
    with tempfile.TemporaryDirectory(prefix="bench-link-freshness-") as directory:
        root = Path(directory)
        os.environ["AGENT_MEMORY_PROJECT_DIR"] = str(root / "project")
        os.environ["AGENT_MEMORY_GLOBAL_DIR"] = str(root / "global")
        store = build_store(root, size)
        try:
            probe = _record(0)
            probe.id = "mem_probe"

            def upsert(run: int) -> None:
                probe.body = f"Probe revision {run}."
                store.upsert_record(probe)

            def unchanged_refresh(_run: int) -> None:
                if store.refresh_embeddings():
                    raise RuntimeError("unchanged pass regenerated a vector")

            upsert_ms = median_ms(upsert, runs)
            refresh_ms = median_ms(unchanged_refresh, runs)
            explicit_ms = median_ms(lambda _run: replace_explicit_links(store), runs)
            rows, digest = graph_digest(store)
        finally:
            store.close()
    return (
        f"| {size:,} | {upsert_ms:,.1f} | {refresh_ms:,.1f} | {explicit_ms:,.1f} "
        f"| {rows:,} | `{digest}` |"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default="1000,5000")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--size", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.size is not None:
        print(measure(args.size, args.runs), flush=True)
        return
    print(
        "| records | upsert_record (ms) | unchanged refresh_embeddings (ms) "
        "| replace_explicit_links, control (ms) | link rows | link graph sha256 |"
    )
    print("|---:|---:|---:|---:|---:|---|", flush=True)
    for size in args.sizes.split(","):
        subprocess.run(
            [
                sys.executable,
                "-m",
                "benchmarks.bench_link_freshness",
                f"--size={size}",
                f"--runs={args.runs}",
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
