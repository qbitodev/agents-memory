#!/usr/bin/env python3
"""SQL-loaded authored-link rebuild benchmark; each size runs in a fresh process.

Run: .venv/bin/python benchmarks/bench_link_rebuild.py --runs 11
The control repeats only the unchanged DELETE/insert phase with precomputed edges.
Hashes include insertion order and all columns except updated_at; the clock is fixed
so valid_from is reproducible too. All stores are disposable temporary directories.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from agent_memory import memory_links
from agent_memory.store import ScopeStore


def median_ms(operation: Callable[[], object], runs: int) -> float:
    operation()
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        operation()
        samples.append((time.perf_counter() - start) * 1000)
    return statistics.median(samples)


def benchmark(size: int, runs: int) -> None:
    with tempfile.TemporaryDirectory(prefix="bench-link-rebuild-") as directory:
        store = ScopeStore(Path(directory))
        try:
            stamp = "2024-01-01T00:00:00Z"
            memory_links.utc_now_iso = lambda: stamp
            with store.conn:
                store.conn.executemany(
                    "INSERT INTO memories "
                    "(id, type, level, status, scope, summary, body, rel_path, "
                    "created_at, updated_at, links) "
                    "VALUES (?, 'semantic', 'L2', 'verified', 'project', ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            f"mem_{index:05d}",
                            f"Repository convention {index}",
                            "A link-free body describing a repository convention.",
                            f"memories/semantic/mem_{index:05d}.md",
                            stamp,
                            stamp,
                            json.dumps([f"mem_{(index + 1) % size:05d}"])
                            if index % 20 == 0
                            else "[]",
                        )
                        for index in range(size)
                    ],
                )
            rows = store.conn.execute("SELECT * FROM memories").fetchall()
            known_ids = {row["id"] for row in rows}
            edges = memory_links._merge_edges(
                edge
                for row in rows
                for edge in memory_links.authored_edges(store._row_to_record(row), known_ids)
            )

            def control() -> None:
                with store.conn:
                    store.conn.execute("DELETE FROM memory_links WHERE origin = ?", ("explicit",))
                memory_links._insert_edges(store, edges)

            rebuild = median_ms(lambda: memory_links.replace_explicit_links(store), runs)
            result = [
                tuple(row)[:-1]
                for row in store.conn.execute("SELECT * FROM memory_links ORDER BY rowid")
            ]
            assert result == [edge.as_row(stamp)[:-1] for edge in edges]
            digest = hashlib.sha256(json.dumps(result, separators=(",", ":")).encode()).hexdigest()
            control_time = median_ms(control, runs)
            print(f"| {size} | {len(edges)} | {rebuild:.3f} | {control_time:.3f} | {digest} |")
        finally:
            store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=11)
    parser.add_argument("--size", type=int, choices=(1000, 5000))
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    if args.size:
        benchmark(args.size, args.runs)
        return
    print(f"Median milliseconds; {args.runs} runs, one warmup; 5% authored-link sources.")
    print("| Records | Edges | Rebuild ms | DELETE/insert control ms | SHA256 |")
    print("| --- | --- | --- | --- | --- |")
    for size in (1000, 5000):
        subprocess.run(
            [sys.executable, __file__, "--size", str(size), "--runs", str(args.runs)],
            check=True,
        )


if __name__ == "__main__":
    main()
