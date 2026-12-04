#!/usr/bin/env python3
"""Measure read-only doctor on a clean vault with one shared transcript.

From each revision's root, set PYTHONPATH=src and run this same script with
--size 1000 or --size 5000, with and without --no-anchors. Each invocation is
a fresh process for one case. Vault creation and one warmup are not timed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from agent_memory.config import MemoryConfig
from agent_memory.doctor import run_doctor
from agent_memory.embedding_preparation import document_embedding_text, prepare_document_embedding
from agent_memory.embeddings import HashEmbeddingProvider
from agent_memory.models import MemoryRecord, MemorySource
from agent_memory.store import ScopeStore

STAMP = "2026-01-15T10:00:00Z"
TRANSCRIPT_TURNS = 300


def build_vault(project: Path, size: int, anchored: bool, provider: HashEmbeddingProvider) -> None:
    with ScopeStore(project, embedding_provider=provider) as store, store.conn:
        store.conn.execute("BEGIN")
        for index in range(size):
            turn = index % TRANSCRIPT_TURNS + 1
            record = MemoryRecord(
                id=f"mem_bench_{index:06d}",
                type="semantic",
                scope="project",
                status="verified",
                summary=f"Cache policy for component {index}",
                body=f"Use bounded cache storage for component {index}.",
                source=MemorySource(
                    agent="benchmark",
                    session_id="ses_shared",
                    transcript_anchor=f"turn {turn}" if anchored else None,
                ),
                created_at=STAMP,
            )
            rel_path = f"memories/semantic/{record.id}.md"
            path = project / rel_path
            data = record.to_markdown().encode("utf-8")
            path.write_bytes(data)
            store.conn.execute(
                "INSERT INTO memories(id, type, level, status, scope, summary, body, source, "
                "rel_path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.id,
                    record.type,
                    record.level,
                    record.status,
                    record.scope,
                    record.summary,
                    record.body,
                    json.dumps(record.source.to_dict()),
                    rel_path,
                    STAMP,
                    STAMP,
                ),
            )
            store.conn.execute(
                "INSERT INTO file_index(rel_path, mtime_ns, sha256, memory_id) VALUES (?, ?, ?, ?)",
                (rel_path, path.stat().st_mtime_ns, hashlib.sha256(data).hexdigest(), record.id),
            )
            store.conn.execute(
                "INSERT INTO memories_fts(id, summary, body, entities, rel_path) "
                "VALUES (?, ?, ?, ?, ?)",
                (record.id, record.summary, record.body, "", rel_path),
            )
            prepared = prepare_document_embedding(provider, document_embedding_text(record))
            assert prepared is not None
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
                    STAMP,
                ),
            )
        space = provider.embedding_space()
        store.conn.execute(
            "INSERT INTO memory_link_state(id, pending, space_key) VALUES (1, 0, ?)",
            (space.key,),
        )
    transcript = project / "transcripts" / "ses_shared.jsonl"
    with transcript.open("w", encoding="utf-8") as output:
        for turn in range(1, TRANSCRIPT_TURNS + 1):
            output.write(
                json.dumps(
                    {
                        "turn": turn,
                        "role": "user" if turn % 2 else "assistant",
                        "content": f"Review bounded cache settings for component {turn}. " * 3,
                    }
                )
                + "\n"
            )


def benchmark(size: int, anchored: bool, runs: int) -> None:
    with tempfile.TemporaryDirectory(prefix="bench-doctor-transcripts-") as directory:
        root = Path(directory)
        project = root / "project"
        config = MemoryConfig(
            project_dir=project, global_dir=root / "global", project_name="benchmark"
        )
        provider = HashEmbeddingProvider()
        build_vault(project, size, anchored, provider)
        samples: list[float] = []
        digests: set[str] = set()
        with patch("agent_memory.doctor.get_embedding_provider", return_value=provider):
            for run in range(runs + 1):
                start = time.perf_counter()
                report = run_doctor(config=config)
                if run:
                    samples.append((time.perf_counter() - start) * 1000)
                if report["health"] != "ok":
                    raise RuntimeError(f"expected a clean vault: {report['findings']}")
                del report["scope_dir"]
                digests.add(hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest())
        if len(digests) != 1:
            raise RuntimeError("doctor returned different reports between runs")
        mode = "shared transcript" if anchored else "no anchors"
        print(f"| {size} | {mode} | {statistics.median(samples):.1f} | {digests.pop()} |")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, required=True)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--no-anchors", action="store_true")
    args = parser.parse_args()
    if args.size < 1 or args.runs < 1:
        parser.error("--size and --runs must be positive")
    benchmark(args.size, not args.no_anchors, args.runs)


if __name__ == "__main__":
    main()
