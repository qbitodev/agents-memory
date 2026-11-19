#!/usr/bin/env python3
"""Median Markdown rebuild, new-file sync, and warm hybrid-search latency.

Run from the repository root: .venv/bin/python -m benchmarks.bench_markdown_indexing
Sync adds N records to N existing records; search runs over the resulting 2N.
Corpus generation and optional dumps are outside the timed regions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import tempfile
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from unittest.mock import patch

from agent_memory.models import MemoryRecord, MemorySource
from agent_memory.retrieval import hybrid_search
from agent_memory.store import ScopeStore

STAMP = "2026-01-01T00:00:00+00:00"
MTIME_NS = 1700000000000000000


def write_records(store: ScopeStore, start: int, count: int) -> None:
    for index in range(start, start + count):
        record = MemoryRecord(
            id=f"mem_bench_{index:05d}",
            type="semantic",
            summary=f"Cache policy {index}",
            body=f"Use bounded cache storage for component {index}.",
            entities=[f"topic:component{index}"],
            created_at=STAMP,
            source=MemorySource(agent="benchmark", session_id="fixed", turn=1),
            links=[{"target": f"mem_bench_{index - 1:05d}", "relation": "related"}]
            if index
            else [],
        )
        path = store.scope_dir / f"memories/semantic/nested folder/{index:05d}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(record.to_markdown(), encoding="utf-8")
        os.utime(path, ns=(MTIME_NS, MTIME_NS))


def elapsed(operation: Callable[[], object]) -> float:
    start = time.perf_counter()
    operation()
    return time.perf_counter() - start


def dump_index(store: ScopeStore, destination: Path) -> None:
    data: dict[str, object] = {}
    for table in ("memories", "file_index", "vector_embeddings", "memory_links"):
        rows = [dict(row) for row in store.conn.execute(f"SELECT * FROM {table}")]
        data[table] = sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))
    data["file_hashes"] = {
        path.relative_to(store.scope_dir).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((store.scope_dir / "memories").rglob("*.md"))
    }
    destination.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def benchmark(size: int, runs: int, dump_dir: Path | None) -> dict[str, float]:
    samples: dict[str, list[float]] = {"rebuild": [], "new_file_sync": [], "warm_search": []}
    for run in range(runs):
        with tempfile.TemporaryDirectory(prefix="bench-markdown-") as directory:
            root = Path(directory)
            with (
                patch.dict(
                    os.environ,
                    {
                        "AGENT_MEMORY_PROJECT_DIR": str(root / "project"),
                        "AGENT_MEMORY_GLOBAL_DIR": str(root / "global"),
                    },
                ),
                patch("agent_memory.store.utc_now_iso", return_value=STAMP),
                patch("agent_memory.memory_links.utc_now_iso", return_value=STAMP),
                patch("agent_memory.embedding_index.utc_now_iso", return_value=STAMP),
            ):
                store = ScopeStore(os.environ["AGENT_MEMORY_PROJECT_DIR"])
                try:
                    write_records(store, 0, size)
                    samples["rebuild"].append(elapsed(partial(store.sync, rebuild=True)))
                    write_records(store, size, size)
                    samples["new_file_sync"].append(elapsed(store.sync))
                    hybrid_search("bounded cache storage", [store], limit=5)
                    samples["warm_search"].append(
                        elapsed(partial(hybrid_search, "bounded cache storage", [store], limit=5))
                    )
                    if dump_dir is not None and run == 0:
                        dump_index(store, dump_dir / f"{size}-dump.json")
                finally:
                    store.close()
    return {name: statistics.median(values) for name, values in samples.items()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 5000])
    parser.add_argument("--dump", type=Path, metavar="DIR")
    args = parser.parse_args()
    if args.runs < 1 or any(size < 1 for size in args.sizes):
        parser.error("--runs and --sizes must be positive")
    if args.dump is not None:
        args.dump.mkdir(parents=True, exist_ok=True)
    print(f"runs={args.runs} provider=hash search_warmups=1 medians_in_seconds", flush=True)
    print(f"{'records':>8} {'rebuild':>12} {'new_file_sync':>14} {'warm_search':>12}", flush=True)
    for size in args.sizes:
        result = benchmark(size, args.runs, args.dump)
        print(
            f"{size:8d} {result['rebuild']:12.3f} {result['new_file_sync']:14.3f} "
            f"{result['warm_search']:12.4f}",
            flush=True,
        )


if __name__ == "__main__":
    main()
