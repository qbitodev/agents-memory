#!/usr/bin/env python3
"""Warm sync medians, one fresh interpreter per size and skill/control case.

Run with PYTHONPATH pointing at the revision's src directory to compare worktrees.
"""

from __future__ import annotations

import argparse
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from agent_memory.models import MemoryRecord
from agent_memory.store import ScopeStore


def measure(size: int, skills: bool, runs: int) -> float:
    with tempfile.TemporaryDirectory(prefix="skill-reconcile-") as directory:
        root = Path(directory)
        os.environ["AGENT_MEMORY_PROJECT_DIR"] = str(root / "project")
        os.environ["AGENT_MEMORY_GLOBAL_DIR"] = str(root / "global")
        store = ScopeStore(root / "project", scope="project", is_project=True)
        try:
            with store.conn:
                for index in range(size):
                    record = MemoryRecord(
                        id=f"mem_bench_{index}",
                        type="procedural" if skills and index % 3 == 0 else "semantic",
                        summary=f"Repository convention {index}",
                        body=f"Inspect component {index} before deploying. " * 8,
                        entities=[f"component:{index}"],
                        status="verified",
                        trigger={"tool": "bash"} if skills and index % 3 == 0 else None,
                    )
                    record.rel_path = store.target_rel_path(record)
                    path = store.scope_dir / record.rel_path
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(record.to_markdown(), encoding="utf-8")
                    # Populate the derived tables in one transaction, without per-record upserts.
                    store._replace_db_row(record)
                    store._replace_fts_row(record)
                    store._replace_file_index_row(record, path)
            store.sync()
            for _ in range(3):
                store.sync()
            samples = []
            for _ in range(runs):
                start = time.perf_counter()
                store.sync()
                samples.append((time.perf_counter() - start) * 1000)
            return statistics.median(samples)
        finally:
            store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=15)
    parser.add_argument("--size", type=int)
    parser.add_argument("--control", action="store_true")
    args = parser.parse_args()
    if args.size is not None and args.size <= 0:
        parser.error("--size must be positive")
    if args.size is not None:
        result = measure(args.size, not args.control, args.runs)
        print(f"{args.size} {'no-skills' if args.control else 'one-third-skills'} {result:.3f} ms")
    else:
        for size in (1000, 5000):
            for control in (False, True):
                subprocess.run(
                    [sys.executable, __file__, f"--size={size}", f"--runs={args.runs}"]
                    + (["--control"] if control else []),
                    check=True,
                )


if __name__ == "__main__":
    main()
