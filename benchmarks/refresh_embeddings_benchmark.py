#!/usr/bin/env python3
"""Time ``ScopeStore.refresh_embeddings`` over unchanged scopes of several sizes.

Each size runs in its own interpreter so process-wide caches start cold. It
bulk-loads indexed records with fresh vectors into a throwaway scope, runs one
cold pass (its retained allocations are reported), then times ``--scans``
unchanged passes, the work every sync repeats when nothing changed.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from agent_memory.embedding_preparation import (  # noqa: E402
    document_embedding_text,
    prepare_document_embedding,
)
from agent_memory.models import MemoryRecord  # noqa: E402
from agent_memory.store import ScopeStore  # noqa: E402

NOW = "2026-01-15T10:00:00Z"


def build_store(root: Path, size: int) -> ScopeStore:
    """Bulk-load ``size`` records with current vectors, as a synced scope holds them."""
    store = ScopeStore(root / "scope", scope="project", is_project=True)
    with store.conn:
        for index in range(size):
            record = MemoryRecord(
                id=f"mem_{index:06d}",
                type="semantic",
                summary=f"Fact {index}: service {index % 97} listens on port {1000 + index}",
                body=f"Context for record {index}. " * 8,
                status="verified",
            )
            prepared = prepare_document_embedding(
                store.embedding_provider, document_embedding_text(record)
            )
            assert prepared is not None
            store.conn.execute(
                "INSERT INTO memories(id, type, level, status, scope, summary, body, "
                "rel_path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.id,
                    record.type,
                    record.level,
                    record.status,
                    record.scope,
                    record.summary,
                    record.body,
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
    return store


def measure(size: int, scans: int, repeats: int) -> tuple[float, int]:
    """Return the median wall time of ``scans`` unchanged passes and cold-pass KiB."""
    with tempfile.TemporaryDirectory() as tmp:
        store = build_store(Path(tmp), size)
        try:
            tracemalloc.start()
            store.refresh_embeddings()
            retained_kib = tracemalloc.get_traced_memory()[0] // 1024
            tracemalloc.stop()
            totals: list[float] = []
            for _ in range(repeats):
                start = time.perf_counter()
                for _ in range(scans):
                    if store.refresh_embeddings():
                        raise RuntimeError("unchanged pass regenerated a vector")
                totals.append((time.perf_counter() - start) * 1000)
        finally:
            store.close()
    return statistics.median(totals), retained_kib


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default="1000,4000,5000,10000,20000")
    parser.add_argument("--scans", type=int, default=16)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--size", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.size is not None:
        total_ms, retained_kib = measure(args.size, args.scans, args.repeats)
        print(
            f"| {args.size:,} | {total_ms:,.0f} | {total_ms / args.scans:.1f} | {retained_kib:,} |"
        )
        return
    print(f"| records | {args.scans} unchanged passes (ms) | per pass (ms) | cold-pass KiB |")
    print("|---:|---:|---:|---:|", flush=True)
    for size in args.sizes.split(","):
        subprocess.run(
            [
                sys.executable,
                __file__,
                f"--size={size}",
                f"--scans={args.scans}",
                f"--repeats={args.repeats}",
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
