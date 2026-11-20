#!/usr/bin/env python3
"""Compare CLI medians and exact stdout digests across revisions.

Run with PYTHONPATH pointing at the revision's src directory. Each size uses a
fresh process; SQL seeding is excluded from timings. Timings include CLI parsing,
engine construction, retrieval and formatting, but not interpreter startup.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from agent_memory import cli
from agent_memory.embedding_preparation import document_embedding_text, prepare_document_embedding
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord

NOW = "2026-01-15T10:00:00Z"


def measure(size: int, runs: int) -> None:
    with tempfile.TemporaryDirectory(prefix="bench-search-") as directory:
        root = Path(directory)
        os.environ["AGENT_MEMORY_PROJECT_DIR"] = str(root / "project")
        os.environ["AGENT_MEMORY_GLOBAL_DIR"] = str(root / "global")
        engine = MemoryEngine(cwd=root)
        store = engine.project_store
        assert store is not None
        with store.conn:
            for index in range(size):
                record = MemoryRecord(
                    id=f"mem_{index:06d}",
                    type="semantic",
                    scope="project",
                    summary=f"Service {index % 97} search configuration {index}",
                    body=f"Search deployment context for record {index}. " * 8,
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
        for active in engine.active_stores():
            active.close()

        # Close every CLI-created engine, as a real process exit would.
        def make_engine(**kwargs):
            instance = MemoryEngine(**kwargs)
            instance.config.project_name = "Search benchmark"
            engines.append(instance)
            return instance

        for mode in ("legacy", "l0", "l1", "l2", "json"):
            samples = []
            digests = set()
            args = ["--cwd", str(root)]
            if mode == "json":
                args += ["--json"]
            args += ["search", "service search configuration"]
            if mode not in ("legacy", "json"):
                args += ["--tier", mode]
            for trial in range(runs + 1):
                engines: list[MemoryEngine] = []
                output = io.StringIO()
                with (
                    patch.object(cli, "MemoryEngine", make_engine),
                    patch(
                        "agent_memory.retrieval._utc_now",
                        return_value=datetime(2026, 2, 1, tzinfo=UTC),
                    ),
                    contextlib.redirect_stdout(output),
                ):
                    start = time.perf_counter()
                    assert cli.main(args) == 0
                    elapsed = (time.perf_counter() - start) * 1000
                for instance in engines:
                    for active in instance.active_stores():
                        active.close()
                digests.add(hashlib.sha256(output.getvalue().encode()).hexdigest())
                if trial:
                    samples.append(elapsed)
            assert len(digests) == 1, "non-deterministic output"
            print(
                json.dumps(
                    {
                        "records": size,
                        "mode": mode,
                        "median_ms": round(statistics.median(samples), 3),
                        "sha256": digests.pop(),
                    }
                ),
                flush=True,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[1000, 5000])
    parser.add_argument("--runs", type=int, default=9)
    parser.add_argument("--worker", type=int)
    args = parser.parse_args()
    if args.worker is not None:
        measure(args.worker, args.runs)
    else:
        for size in args.sizes:
            subprocess.run(
                [sys.executable, __file__, "--worker", str(size), "--runs", str(args.runs)],
                check=True,
            )


if __name__ == "__main__":
    main()
