#!/usr/bin/env python3
"""Median sync/search/core ownership latency in an isolated 1,000-record store.

Run from the repository root: .venv/bin/python -m benchmarks.bench_core_ownership
"""

from __future__ import annotations

import argparse
import os
import statistics
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from agent_memory.core_ownership import reconcile_core_ownership, render_owned_bullet
from agent_memory.models import MemoryRecord
from agent_memory.retrieval import hybrid_search
from agent_memory.store import ScopeStore


def median_ms(operation: Callable[[], object], runs: int) -> float:
    for _ in range(3):
        operation()
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        operation()
        samples.append((time.perf_counter() - start) * 1000)
    return statistics.median(samples)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=51)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="bench-core-") as directory:
        root = Path(directory)
        os.environ["AGENT_MEMORY_PROJECT_DIR"] = str(root / "project")
        os.environ["AGENT_MEMORY_GLOBAL_DIR"] = str(root / "global")
        store = ScopeStore(root / "project")
        try:
            records = [
                MemoryRecord(
                    id=f"mem_bench_{index}",
                    type="semantic",
                    summary=f"Repository convention number {index}",
                    body=f"Use component number {index} for the corresponding feature.",
                    status="verified",
                )
                for index in range(1000)
            ]
            for record in records:
                path = store.scope_dir / store.target_rel_path(record)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(record.to_markdown(), encoding="utf-8")
            store.write_core_md("# Core memory\n\n- Human-authored convention\n")
            store.sync()
            operations: dict[str, Callable[[], object]] = {
                "unchanged_sync": store.sync,
                "warm_search": lambda: hybrid_search(
                    query="Repository convention 42", stores=[store], limit=5
                ),
                "reconcile_no_markers": lambda: reconcile_core_ownership(store),
                "upsert_existing": lambda: store.upsert_record(records[-1]),
            }
            print(f"records=1000 runs={args.runs} warmups=3 provider=hash")
            for name, operation in operations.items():
                print(f"{name}: {median_ms(operation, args.runs):.3f} ms")
            store.write_core_md(
                "# Core memory\n\n"
                + "\n".join(render_owned_bullet(r.summary, r.id) for r in records[:3])
                + "\n"
            )
            store.sync()
            print(f"sync_three_markers: {median_ms(store.sync, args.runs):.3f} ms")
        finally:
            store.close()


if __name__ == "__main__":
    main()
