#!/usr/bin/env python3
"""Incremental link-refresh latency and graph identity in isolated hash-backed stores.

Run from the repository root: .venv/bin/python -m benchmarks.bench_incremental_link_refresh
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import statistics
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from agent_memory import memory_links
from agent_memory.embeddings import HashEmbeddingProvider
from agent_memory.models import MemoryRecord, MemorySource
from agent_memory.retrieval import hybrid_search
from agent_memory.store import ScopeStore


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def benchmark(size: int, edits: int, search_runs: int) -> None:
    with tempfile.TemporaryDirectory(prefix="bench-incremental-links-") as directory:
        root = Path(directory)
        with (
            patch.dict(
                os.environ,
                {
                    "AGENT_MEMORY_PROJECT_DIR": str(root / "project"),
                    "AGENT_MEMORY_GLOBAL_DIR": str(root / "global"),
                },
            ),
            patch.object(memory_links, "utc_now_iso", return_value="2024-01-01T00:00:00Z"),
        ):
            store = ScopeStore(root / "project", embedding_provider=HashEmbeddingProvider())
            try:
                run_benchmark(store, size, edits, search_runs)
            finally:
                store.close()


def run_benchmark(store: ScopeStore, size: int, edits: int, search_runs: int) -> None:
    body = "Reuse database connections to reduce request latency and improve throughput."
    for index in range(size):
        record = MemoryRecord(
            id=f"mem_{index:05}",
            type="semantic",
            scope="project",
            summary=f"Database connection pool tuning group {index // 10}",
            body=body,
            entities=[f"  Topic:Group {index // 10}  "],
            source=MemorySource(session_id="bench"),
            created_at="2024-01-01T00:00:00Z",
        )
        path = store.scope_dir / store.target_rel_path(record)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(record.to_markdown(), encoding="utf-8")

    print(f"records={size} edits={edits} search_runs={search_runs} warmups=1 provider=hash")
    start = time.perf_counter()
    store.sync()
    print(f"full_sync: {(time.perf_counter() - start) * 1000:.3f} ms")
    samples = []
    for edit in range(edits):
        record = store.get_record("mem_00000")
        assert record is not None
        record.body = f"{body} Revision {edit}."
        record.links = [
            {"target": "mem_00001", "relation": "supports"},
            {"target": "mem_missing", "relation": "related"},
        ]
        (store.scope_dir / record.rel_path).write_text(record.to_markdown(), encoding="utf-8")
        start = time.perf_counter()
        stats = store.sync()
        samples.append((time.perf_counter() - start) * 1000)
        assert stats["updated"] == 1, stats
        rows = [
            tuple(row)
            for row in store.conn.execute(
                "SELECT * FROM memory_links ORDER BY source_id, target_id, relation, origin"
            )
        ]
        dump = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        print(f"edit={edit + 1} rows={len(rows)} sha256={hashlib.sha256(dump).hexdigest()}")
    print(f"incremental_median: {statistics.median(samples):.3f} ms")
    print(f"incremental_runs_ms: {', '.join(f'{sample:.3f}' for sample in samples)}")

    search_samples = []
    for index in range(search_runs + 1):
        start = time.perf_counter()
        hybrid_search(
            f"database connection pool tuning group {index % 10}",
            [store],
            embedding_provider=store.embedding_provider,
        )
        elapsed = (time.perf_counter() - start) * 1000
        if index:
            search_samples.append(elapsed)
    print(f"search_p50: {statistics.median(search_samples):.3f} ms")
    print(f"search_p95: {sorted(search_samples)[math.ceil(search_runs * 0.95) - 1]:.3f} ms")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=positive_int, default=[1000, 5000])
    parser.add_argument("--edits", type=positive_int, default=6)
    parser.add_argument("--search-runs", type=positive_int, default=30)
    args = parser.parse_args()
    for size in args.sizes:
        benchmark(size, args.edits, args.search_runs)


if __name__ == "__main__":
    main()
