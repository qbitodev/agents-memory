#!/usr/bin/env python3
"""Cold CLI add latency, exact link rows, and vector/hybrid rank parity.

Run with PYTHONPATH pointing at the src directory of each revision, using
the same Python 3.12+ interpreter without fastembed for both.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from agent_memory.models import MemoryRecord
from agent_memory.retrieval import hybrid_search
from agent_memory.store import ScopeStore

NOW = "2026-01-01T00:00:00Z"
WORDS = (
    "sqlite wal index cache retry queue worker deploy schema migration lock parser render "
    "session hook config build test lint release vector graph search terminal adapter "
    "batch snapshot memory scope branch transaction entity filesystem embedding"
).split()


def seed(path: Path, size: int, shared: bool) -> list[str]:
    rng = random.Random(7)
    queries = []
    store = ScopeStore(path, is_project=True, scope="project")
    try:
        for group in range((size + 3) // 4):
            summary = " ".join(rng.sample(WORDS, 5))
            body = " ".join(rng.sample(WORDS, 10))
            if group % max(1, size // 32) == 0:
                queries.append(summary)
            for index in range(group * 4, min(group * 4 + 4, size)):
                record = MemoryRecord(
                    id=f"mem_{index:06d}",
                    type="semantic",
                    scope="project",
                    status="verified",
                    summary=summary,
                    body=body,
                    entities=["topic:shared" if shared else f"topic:group-{group}"],
                    created_at=NOW,
                )
                rel = store.target_rel_path(record)
                file = store.scope_dir / rel
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(record.to_markdown(), encoding="utf-8")
                assert store._index_markdown_file(file, rel)
    finally:
        store.close()
    return queries


def digest(data: object) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def outputs(scope: Path, added: str, queries: list[str]) -> dict[str, str | int]:
    def stable_id(memory_id: str) -> str:
        return "<added>" if memory_id == added else memory_id

    store = ScopeStore(scope, is_project=True, scope="project")
    try:
        links = []
        for row in store.conn.execute(
            "SELECT * FROM memory_links ORDER BY source_id, target_id, relation, origin"
        ):
            data = dict(row)
            for key in ("source_id", "target_id"):
                data[key] = stable_id(data[key])
            for key in ("valid_from", "updated_at"):
                del data[key]
            links.append(data)
        vectors, hybrids = [], []
        with patch("agent_memory.retrieval._utc_now", return_value=datetime.fromisoformat(NOW)):
            for query in queries:
                vector = store.embedding_provider.embed_query(query)
                vectors.append(
                    [(stable_id(rec.id), score) for rec, score in store.search_vectors(vector)]
                )
                hybrids.append(
                    [
                        (stable_id(hit.record.id), hit.score)
                        for hit in hybrid_search(
                            query, [store], embedding_provider=store.embedding_provider
                        )
                    ]
                )
        assert links and all(vectors) and all(hybrids)
        return {
            "link_rows": len(links),
            "links_sha256": digest(links),
            "vector_sha256": digest(vectors),
            "hybrid_sha256": digest(hybrids),
        }
    finally:
        store.close()


def measure(size: int, trials: int, shared: bool) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="bench-cosine-pairs-") as directory:
        root = Path(directory)
        queries = seed(root / "seed", size, shared)
        times = []
        expected = None
        for trial in range(trials):
            scope = root / f"trial-{trial}" / "project"
            shutil.copytree(root / "seed", scope)
            env = {
                **os.environ,
                "AGENT_MEMORY_PROJECT_DIR": str(scope),
                "AGENT_MEMORY_GLOBAL_DIR": str(scope.parent / "global"),
                "PYTHONHASHSEED": "0",
            }
            entity = "topic:shared" if shared else "topic:group-0"
            start = time.perf_counter()
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "agent_memory.cli",
                    "--cwd",
                    str(scope.parent),
                    "add",
                    queries[0],
                    "--entity",
                    entity,
                    "--json",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            times.append(round(time.perf_counter() - start, 4))
            record = json.loads(result.stdout)
            assert record["status"] == "verified", record
            observed = outputs(scope, record["id"], queries)
            assert expected is None or expected == observed, (expected, observed)
            expected = observed
        assert expected is not None
        return {
            "records": size,
            "corpus": "shared" if shared else "groups-of-four",
            "median_seconds": statistics.median(times),
            "samples_seconds": times,
            **expected,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 5000])
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--corpus", choices=["shared", "groups-of-four", "both"], default="both")
    args = parser.parse_args()
    if args.trials < 1 or min(args.sizes) < 4:
        parser.error("sizes must be at least 4 and trials at least 1")
    if sys.version_info < (3, 12):
        parser.error("use Python 3.12+ to benchmark the native screening path")
    for size in args.sizes:
        for shared in (True, False):
            if args.corpus == "both" or (args.corpus == "shared") == shared:
                print(json.dumps(measure(size, args.trials, shared)), flush=True)


if __name__ == "__main__":
    main()
