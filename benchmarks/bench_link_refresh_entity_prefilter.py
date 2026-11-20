#!/usr/bin/env python3
"""Direct upserts in SQL-loaded scopes; each corpus/size gets a fresh process.

Run with PYTHONPATH=src and the desired revision as the working directory.
The shared control uses groups of ten (all records have shared entities), not
one unbounded group whose quadratic pair scoring would obscure vector loading.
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
from pathlib import Path
from unittest.mock import patch

from agent_memory.embedding_preparation import document_embedding_text, prepare_document_embedding
from agent_memory.embeddings import HashEmbeddingProvider
from agent_memory.models import MemoryRecord
from agent_memory.store import ScopeStore

NOW = "2024-01-01T00:00:00Z"
BODY = "Reuse database connections to reduce request latency and improve throughput. " * 16


def build_store(root: Path, size: int, corpus: str) -> ScopeStore:
    store = ScopeStore(root / "project", embedding_provider=HashEmbeddingProvider())
    with store.conn:
        for index in range(size):
            shared = corpus == "shared" or (corpus == "mixed" and index < size // 2)
            group = index // 10 if shared or index < 20 else index
            record = MemoryRecord(
                id=f"mem_{index:06d}",
                type="semantic",
                summary=f"Connection pool tuning group {group}",
                body=BODY,
                entities=[f"Topic:Group {group}"],
                created_at=NOW,
            )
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
                    f"memories/semantic/{record.id}.md",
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
    return store


def measure(size: int, corpus: str, repeats: int) -> None:
    with tempfile.TemporaryDirectory(prefix="bench-link-prefilter-") as directory:
        root = Path(directory)
        with patch.dict(
            os.environ,
            {
                "AGENT_MEMORY_PROJECT_DIR": str(root / "project"),
                "AGENT_MEMORY_GLOBAL_DIR": str(root / "global"),
            },
        ):
            store = build_store(root, size, corpus)
            try:
                samples = []
                for iteration in range(repeats + 1):
                    record = store.get_record("mem_000000")
                    assert record is not None
                    record.body = f"{BODY} Revision {iteration}."
                    record.links = [{"target": "mem_000001", "relation": "supports"}]
                    start = time.perf_counter()
                    store.upsert_record(record)
                    elapsed = (time.perf_counter() - start) * 1000
                    if iteration:
                        samples.append(elapsed)
                rows = []
                for row in store.conn.execute(
                    "SELECT * FROM memory_links ORDER BY source_id, target_id, relation, origin"
                ):
                    normalized = dict(row)
                    for key in ("valid_from", "valid_to", "updated_at"):
                        if normalized[key] is not None:
                            normalized[key] = "<timestamp>"
                    rows.append(normalized)
                digest = hashlib.sha256(
                    json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
                print(
                    json.dumps(
                        {
                            "corpus": corpus,
                            "size": size,
                            "median_ms": round(statistics.median(samples), 3),
                            "samples_ms": [round(sample, 3) for sample in samples],
                            "link_rows": len(rows),
                            "sha256": digest,
                        }
                    ),
                    flush=True,
                )
            finally:
                store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[1000, 5000])
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--size", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--corpus", choices=["sparse", "shared", "mixed"], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.repeats < 1 or any(size < 20 for size in args.sizes):
        parser.error("repeats must be positive and sizes must be at least 20")
    if args.size is not None:
        measure(args.size, args.corpus, args.repeats)
        return
    for corpus in ("sparse", "shared", "mixed"):
        for size in args.sizes:
            subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--size",
                    str(size),
                    "--corpus",
                    corpus,
                    "--repeats",
                    str(args.repeats),
                ],
                check=True,
            )


if __name__ == "__main__":
    main()
