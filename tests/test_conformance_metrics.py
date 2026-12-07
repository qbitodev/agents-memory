"""Oracle tests for the shared retrieval metrics.

The expected numbers are the standard definitions written out by hand, so a
change in the metric code cannot silently redefine what "recall" means.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from conformance.metrics import (
    aggregate,
    score_query,
)
from conformance.retrieval import load_fixture

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = REPO_ROOT / "benchmarks" / "fixtures" / "memory_comparison.json"


def _score(ranked: list[str], gold: list[str]):
    return score_query("q", "lexical", "query", ranked, gold)


def test_gold_two_with_ranking_xab() -> None:
    outcome = _score(["X", "A", "B"], ["A", "B"])
    assert outcome.recall_at[5] == pytest.approx(1.0)
    assert outcome.recall_at[10] == pytest.approx(1.0)
    assert outcome.precision_at[5] == pytest.approx(0.4)
    assert outcome.precision_at[10] == pytest.approx(0.2)
    assert outcome.mrr_at_10 == pytest.approx(0.5)
    expected_ndcg = (1 / math.log2(3) + 1 / math.log2(4)) / (1 + 1 / math.log2(3))
    assert outcome.ndcg_at_10 == pytest.approx(expected_ndcg)
    assert outcome.hit_at[1] == 0.0
    assert outcome.hit_at[5] == 1.0


def test_duplicate_hits_do_not_increase_recall() -> None:
    outcome = _score(["A", "A", "A"], ["A", "B"])
    assert outcome.recall_at[5] == pytest.approx(0.5)
    assert outcome.precision_at[5] == pytest.approx(0.2)
    assert outcome.mrr_at_10 == pytest.approx(1.0)
    expected_dcg = 1 / math.log2(2)
    expected_idcg = 1 / math.log2(2) + 1 / math.log2(3)
    assert outcome.ndcg_at_10 == pytest.approx(expected_dcg / expected_idcg)


def test_unanswerable_query_that_returns_nothing_is_an_abstention() -> None:
    summary = aggregate([_score([], [])])
    assert summary["unanswerable"]["empty_result_rate"] == pytest.approx(1.0)
    assert summary["unanswerable"]["max_returned_results"] == 0


def test_shipped_fixture_is_valid_and_covers_every_category() -> None:
    fixture = load_fixture(FIXTURE_PATH)
    assert fixture.sha256 and len(fixture.sha256) == 64
    assert len(fixture.records) == 40
    assert len(fixture.queries) == 24
    categories = {query.category for query in fixture.queries}
    assert categories == {"lexical", "paraphrase", "multi_evidence", "unanswerable"}
    for record in fixture.records:
        first_line = record.content.splitlines()[0]
        assert len(first_line) <= 200
        assert record.content.strip()
    known = {record.id for record in fixture.records}
    for query in fixture.queries:
        assert set(query.relevant_ids) <= known
