#!/usr/bin/env python3
"""Latency and output digest of ``ScopeStore.search_vectors`` on seeded stores.

Seeds 1,000 and 5,000 verified records (every 25th repeats its predecessor's
text, so tied cosine scores occur) into throwaway scopes with the deterministic
hash provider, each size in its own interpreter so process-wide caches start
cold. Prints median per-query latency for warm and cold-cache vector search
(vector cache cleared before each query), full ``hybrid_search`` and an
unchanged FTS control, plus a digest of every
returned (id, score, record Markdown) in rank order so runs on different
revisions can be compared for identical results, ties included.

Run from the repository root: .venv/bin/python -m benchmarks.bench_vector_search
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from agent_memory.models import MemoryRecord, MemoryType
from agent_memory.retrieval import hybrid_search
from agent_memory.store import ScopeStore

SIZES = (1000, 5000)
QUERIES = 20
LIMIT = 30
TYPES: tuple[MemoryType, ...] = ("semantic", "episodic", "procedural")
WORDS = (
    "sqlite wal index cache retry queue worker deploy schema migration lock token "
    "parser render session hook config build test lint release vector graph search"
).split()


def _phrase(rng: random.Random, words: int) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(words))


def _seed(scope_dir: Path, size: int) -> list[str]:
    rng = random.Random(7)
    records: list[MemoryRecord] = []
    for index in range(size):
        if index % 25 == 24:
            twin = records[-1]
            summary, body, entities = twin.summary, twin.body, list(twin.entities)
        else:
            summary = f"{_phrase(rng, 5)} {index}"
            body = _phrase(rng, 12)
            entities = [rng.choice(WORDS), rng.choice(WORDS)]
        records.append(
            MemoryRecord(
                id=f"mem_bench_{index:05d}",
                type=TYPES[index % len(TYPES)],
                summary=summary,
                body=body,
                entities=entities,
                status="verified",
                created_at="2026-01-15T10:00:00Z",
            )
        )
    store = ScopeStore(scope_dir)
    try:
        for record in records:
            path = store.scope_dir / store.target_rel_path(record)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(record.to_markdown(), encoding="utf-8")
        store.sync()
    finally:
        store.close()
    queries = [records[index].summary for index in range(23, size, size // QUERIES)]
    return queries[:QUERIES]


def _median_ms(runs: int, work: Callable[[], None]) -> float:
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        work()
        samples.append((time.perf_counter() - start) * 1000 / QUERIES)
    return statistics.median(samples)


def _measure(size: int, runs: int) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="bench-vectors-") as directory:
        root = Path(directory)
        os.environ["AGENT_MEMORY_PROJECT_DIR"] = str(root / "project")
        os.environ["AGENT_MEMORY_GLOBAL_DIR"] = str(root / "global")
        queries = _seed(root / "scope", size)
        store = ScopeStore(root / "scope")
        try:
            provider = store.embedding_provider
            vectors = [provider.embed_query(text) or [] for text in queries]
            space = store.current_embedding_space()

            def vector_search() -> None:
                for vector in vectors:
                    store.search_vectors(vector, limit=LIMIT, space=space)

            def cold_vector_search() -> None:
                for vector in vectors:
                    store._vector_cache.clear()
                    store.search_vectors(vector, limit=LIMIT, space=space)

            def hybrid() -> None:
                for text in queries:
                    hybrid_search(text, [store], embedding_provider=provider, limit=10)

            def fts() -> None:
                for text in queries:
                    store.search_fts(text, limit=LIMIT)

            ranked = [store.search_vectors(v, limit=LIMIT, space=space) for v in vectors]
            ties = sum(
                1
                for hits in ranked
                for (_, a), (_, b) in zip(hits, hits[1:], strict=False)
                if a == b
            )
            digest = hashlib.sha256(
                json.dumps(
                    [[(r.id, repr(s), r.to_markdown()) for r, s in hits] for hits in ranked]
                ).encode()
            ).hexdigest()[:16]
            return {
                "records": size,
                "vector_warm_ms": _median_ms(runs, vector_search),
                "vector_cold_ms": _median_ms(runs, cold_vector_search),
                "hybrid_warm_ms": _median_ms(runs, hybrid),
                "fts_control_ms": _median_ms(runs, fts),
                "tied_adjacent_pairs": ties,
                "results_digest": digest,
            }
        finally:
            store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=7)
    parser.add_argument("--size", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.size is not None:
        print(json.dumps(_measure(args.size, args.runs)))
        return
    print(f"queries={QUERIES} limit={LIMIT} runs={args.runs} provider=hash (ms per query, median)")
    for size in SIZES:
        out = subprocess.run(
            [sys.executable, "-m", "benchmarks.bench_vector_search", "--size", str(size)]
            + ["--runs", str(args.runs)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        row = json.loads(out)
        print(
            " ".join(f"{k}={v:.2f}" if isinstance(v, float) else f"{k}={v}" for k, v in row.items())
        )


if __name__ == "__main__":
    main()
