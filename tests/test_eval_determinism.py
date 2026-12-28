"""The eval harness must measure the same corpus on every run (flat, class-free).

Seeding used ``datetime.now()`` and ranking used the wall clock, so each run
measured a slightly different corpus age and the published scorecard was not
bit-reproducible. Both sides now use ``EVAL_REFERENCE_NOW``.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from agent_memory.embeddings import HashEmbeddingProvider
from agent_memory.eval_harness import (
    EVAL_REFERENCE_NOW,
    FIXTURE_RECORDS,
    make_eval_store,
    run_eval,
)


def test_eval_corpus_is_seeded_against_the_fixed_reference(tmp_path: Path):
    store = make_eval_store(tmp_path / "scope", HashEmbeddingProvider())
    try:
        records = {record.id: record for record in store.list_records()}
    finally:
        store.close()

    seeded = FIXTURE_RECORDS[0]
    days_ago = int(seeded.get("days_ago", 0))
    expected = (EVAL_REFERENCE_NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S")
    assert records["fx_000"].created_at.startswith(expected)


def test_two_runs_rank_every_turn_identically():
    first = run_eval()
    second = run_eval()
    assert [turn["top_ids"] for turn in first["turns"]] == [
        turn["top_ids"] for turn in second["turns"]
    ]
    for key in (
        "recall_at_5_semantic",
        "recall_at_5_episodic",
        "recall_at_5_procedural",
        "precision_at_5",
        "mrr_at_5",
    ):
        assert first[key] == second[key], key
