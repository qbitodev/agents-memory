#!/usr/bin/env python3
"""Duplicate-detection cost of one consolidation batch against a 1,000-record store.

Ingests eight atoms (three restate seeded records, five are new) into a fresh copy
of a seeded store per run, and prints the median latency of the duplicate check and
of the whole batch, how many texts the duplicate check sent to the embedding
provider, and digests of the resulting records, vector fingerprints and entity graph
so runs on different revisions can be compared for identical outputs.

Run from the repository root: .venv/bin/python -m benchmarks.bench_consolidation_dedupe
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import random
import shutil
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from agent_memory import consolidate
from agent_memory.embeddings import HashEmbeddingProvider
from agent_memory.models import CandidateAtom, MemoryRecord, MemoryType
from agent_memory.store import ScopeStore

RECORDS = 1000
TYPES: tuple[MemoryType, ...] = ("semantic", "episodic", "procedural")
WORDS = (
    "sqlite wal index cache retry queue worker deploy schema migration lock token "
    "parser render session hook config build test lint release vector graph search"
).split()


class CountingProvider(HashEmbeddingProvider):
    def __init__(self) -> None:
        super().__init__()
        self.inputs = 0

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.inputs += len(texts)
        return super().embed_texts(texts)


class DuplicateCheckTimer:
    """Accumulates time spent in ``consolidate._find_duplicate`` while installed."""

    def __init__(self) -> None:
        self.seconds = 0.0
        find_duplicate = consolidate._find_duplicate

        @functools.wraps(find_duplicate)
        def timed(*args: Any, **kwargs: Any) -> Any:
            start = time.perf_counter()
            try:
                return find_duplicate(*args, **kwargs)
            finally:
                self.seconds += time.perf_counter() - start

        consolidate._find_duplicate = timed  # type: ignore[assignment]


def _phrase(rng: random.Random, words: int) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(words))


def _seed(scope_dir: Path) -> list[MemoryRecord]:
    rng = random.Random(7)
    records = [
        MemoryRecord(
            id=f"mem_bench_{index:04d}",
            type=TYPES[index % len(TYPES)],
            summary=f"{_phrase(rng, 5)} {index}",
            body=_phrase(rng, 12),
            entities=[rng.choice(WORDS), rng.choice(WORDS)],
            status="verified",
        )
        for index in range(RECORDS)
    ]
    store = ScopeStore(scope_dir)
    try:
        for record in records:
            path = store.scope_dir / store.target_rel_path(record)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(record.to_markdown(), encoding="utf-8")
        store.sync()
    finally:
        store.close()
    return records


def _atoms(records: list[MemoryRecord]) -> list[CandidateAtom]:
    rng = random.Random(11)
    restated = [r for r in records if r.type == "semantic"][:3]
    atoms = [
        CandidateAtom(type="semantic", summary=r.summary, body=r.body, entities=list(r.entities))
        for r in restated
    ]
    atoms += [
        CandidateAtom(type="semantic", summary=f"new {_phrase(rng, 6)}", body=_phrase(rng, 10))
        for _ in range(5)
    ]
    return atoms


def _digest(rows: Any) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:16]


def _outputs(store: ScopeStore, result: dict[str, Any]) -> dict[str, str]:
    records = sorted(
        (r.type, r.summary, r.body, r.level, r.status, r.recall_count, r.version, r.entities)
        for r in store.list_records(include_archived=True)
    )
    with sqlite3.connect(store.scope_dir / "memory.db") as conn:
        fingerprints = sorted(
            row[0] for row in conn.execute("SELECT content_fingerprint FROM vector_embeddings")
        )
        graph = sorted(conn.execute("SELECT entity_a, entity_b, weight FROM entity_graph"))
    decisions = {
        "merged": sorted(result["merged"]),
        "created": len(result["created"]),
        "staged": len(result["staged"]),
        "quarantined": len(result["quarantined"]),
    }
    return {
        "decisions": json.dumps(decisions),
        "records": _digest(records),
        "vector_fingerprints": _digest(fingerprints),
        "entity_graph": _digest(graph),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=7)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="bench-dedupe-") as directory:
        root = Path(directory)
        os.environ["AGENT_MEMORY_PROJECT_DIR"] = str(root / "project")
        os.environ["AGENT_MEMORY_GLOBAL_DIR"] = str(root / "global")
        seeded = root / "seeded"
        atoms = _atoms(_seed(seeded))
        timer = DuplicateCheckTimer()
        batch_samples: list[float] = []
        check_samples: list[float] = []
        outputs: set[str] = set()
        inputs = 0
        for run in range(args.runs):
            scope_dir = root / f"run-{run}"
            shutil.copytree(seeded, scope_dir)
            store = ScopeStore(scope_dir)
            provider = CountingProvider()
            try:
                timer.seconds = 0.0
                start = time.perf_counter()
                result = consolidate.ingest_extracted_atoms(
                    store, f"bench-{run}", atoms, embedding_provider=provider
                )
                batch_samples.append(time.perf_counter() - start)
                check_samples.append(timer.seconds)
                outputs.add(json.dumps(_outputs(store, result), sort_keys=True))
                inputs = provider.inputs
            finally:
                store.close()
        print(f"records={RECORDS} atoms={len(atoms)} runs={args.runs} provider=hash")
        print(f"duplicate_check_median_s: {statistics.median(check_samples):.3f}")
        print(f"batch_median_s: {statistics.median(batch_samples):.3f}")
        print(f"dedupe_embedding_inputs: {inputs}")
        if len(outputs) != 1:
            raise SystemExit("outputs differ between runs")
        for name, value in json.loads(outputs.pop()).items():
            print(f"{name}: {value}")


if __name__ == "__main__":
    main()
