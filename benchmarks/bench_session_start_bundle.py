#!/usr/bin/env python3
"""Median ``build_session_start_bundle`` latency over isolated project + global stores.

Run from the repository root:
    .venv/bin/python -m benchmarks.bench_session_start_bundle --records 1000

``--records`` sets the size of each scope. Rows are bulk-loaded through SQL
(``upsert_record`` costs ~40 ms per record) with a fixed seed, so every
revision benchmarks the same corpus. The corpus mixes types, staged, archived,
superseded and expired (TTL and ``expires_at``) records, promotion clones,
second-precision ``created_at`` ties, ignored recall events inside and outside
the two-session window and global preferences. The printed ``bundle_sha256``
digests the full bundle for each scenario, so equal digests across revisions
mean the output is identical.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import statistics
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent_memory.models import SessionWorkingState
from agent_memory.retrieval import build_session_start_bundle
from agent_memory.store import ScopeStore

BASE = datetime(2025, 6, 1, tzinfo=UTC)
TOUCHED = ["src/agent_memory/retrieval.py", "docs/ARCHITECTURE.md"]


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _row(scope: str, index: int, rng: random.Random) -> dict[str, Any]:
    roll = rng.random()
    kind = "episodic" if roll < 0.2 else "procedural" if roll < 0.3 else "semantic"
    roll = rng.random()
    status = (
        "verified"
        if roll < 0.7
        else "provisional"
        if roll < 0.8
        else "staged"
        if roll < 0.88
        else "archived"
        if roll < 0.95
        else "verified"
    )
    memory_id = f"mem_{scope}_{index:05d}"
    topic = rng.choice(["retrieval", "deploy", "auth", "testing", "docs", "cli"])
    summary = f"{scope} {topic} note {index}"
    if rng.random() < 0.1:
        summary = f"We prefer {topic} conventions for {scope} item {index}"
    if rng.random() < 0.05:
        summary += f" touching {rng.choice(TOUCHED)}"
    body = " ".join(
        f"{topic} detail {index}-{word} explains the {rng.choice(['why', 'how', 'when'])}."
        for word in range(12)
    )
    ttl = "permanent"
    expires_at = None
    roll = rng.random()
    if roll < 0.05:
        ttl = "session"
    elif roll < 0.08:
        ttl = "7d"
    elif roll < 0.11:
        expires_at = _iso(BASE - timedelta(days=1))
    elif roll < 0.14:
        expires_at = "2099-01-01T00:00:00Z"
    superseded_by = f"mem_{scope}_{index + 1:05d}" if roll > 0.95 else None
    supersedes = f"mem_{scope}_{index - 1:05d}" if 0.92 < roll <= 0.95 and index else None
    created = BASE + timedelta(seconds=index // 3)
    source = {
        "agent": "bench",
        "session_id": f"ses_{index % 17}",
        "turn": index,
        "confidence": "user-stated",
        "trust": "trusted",
    }
    return {
        "id": memory_id,
        "type": kind,
        "level": "L3" if supersedes else "L2",
        "status": status,
        "scope": scope,
        "summary": summary,
        "body": body,
        "entities": json.dumps([f"topic:{topic}", f"file:{rng.choice(TOUCHED)}"]),
        "categories": json.dumps([f"area/{topic}"]),
        "metadata": json.dumps({"origin": "bench", "index": index}),
        "expires_at": expires_at,
        "source": json.dumps(source),
        "rel_path": f"memories/semantic/{memory_id}.md",
        "created_at": _iso(created),
        "recall_count": rng.randint(0, 20),
        "supersedes": supersedes,
        "superseded_by": superseded_by,
        "ttl_policy": ttl,
        "extra_provenance": json.dumps([{**source, "turn": index + 1}]),
        "revisions": json.dumps(
            [
                {"version": 1, "summary": summary, "body": body, "valid_from": _iso(created)},
                {"version": 2, "summary": summary, "body": body, "valid_from": _iso(created)},
            ]
        ),
        "links": json.dumps([{"target": f"mem_{scope}_{max(index - 7, 0):05d}"}]),
        "updated_at": _iso(created),
    }


def seed(store: ScopeStore, scope: str, records: int, rng: random.Random) -> None:
    rows = [_row(scope, index, rng) for index in range(records)]
    columns = list(rows[0])
    placeholders = ", ".join("?" for _ in columns)
    with store.conn:
        store.conn.executemany(
            f"INSERT INTO memories({', '.join(columns)}) VALUES ({placeholders})",
            [tuple(row[column] for column in columns) for row in rows],
        )
        events = []
        for session in ("ses_old", "ses_mid", "ses_new"):
            for row in rng.sample(rows, k=max(3, records // 50)):
                label = rng.choice(["ignored", "ignored", "used"])
                events.append((session, row["id"], label, None, _iso(BASE)))
        store.conn.executemany(
            "INSERT INTO recall_events(session_id, memory_id, label, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            events,
        )
    store.write_core_md(f"# Core memory\n\n- {scope} core convention\n")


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
    parser.add_argument("--records", type=int, default=1000)
    parser.add_argument("--runs", type=int, default=31)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="bench-bundle-") as directory:
        root = Path(directory)
        os.environ["AGENT_MEMORY_PROJECT_DIR"] = str(root / "repo" / ".agent-memory")
        os.environ["AGENT_MEMORY_GLOBAL_DIR"] = str(root / "global")
        project = ScopeStore(root / "repo" / ".agent-memory", scope="project", is_project=True)
        global_store = ScopeStore(root / "global", scope="global")
        try:
            rng = random.Random(args.seed)
            seed(project, "project", args.records, rng)
            seed(global_store, "global", args.records, rng)
            project.save_working_state(
                SessionWorkingState(session_id="ses_new", plan="bench", open_loops=["Loop A"])
            )
            scenarios: dict[str, Callable[[], dict[str, Any]]] = {
                "touched_files": lambda: build_session_start_bundle(
                    project, global_store, touched_files=TOUCHED, task_hint="bench"
                ),
                "no_files": lambda: build_session_start_bundle(project, global_store),
                "tight_budget": lambda: build_session_start_bundle(
                    project, global_store, touched_files=TOUCHED, max_tokens=60
                ),
            }
            print(f"records_per_scope={args.records} runs={args.runs} warmups=3 seed={args.seed}")
            for name, scenario in scenarios.items():
                digest = hashlib.sha256(
                    json.dumps(scenario(), sort_keys=True).encode("utf-8")
                ).hexdigest()[:16]
                print(f"{name}: {median_ms(scenario, args.runs):.3f} ms bundle_sha256={digest}")
        finally:
            project.close()
            global_store.close()


if __name__ == "__main__":
    main()
