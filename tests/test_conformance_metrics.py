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
    aggregate_by_category,
    latency_summary,
    percentile,
    score_query,
)
from conformance.retrieval import FixtureError, load_fixture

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


def test_no_relevant_result_scores_zero_quality() -> None:
    outcome = _score(["X", "Y"], ["A", "B"])
    assert outcome.recall_at[5] == 0.0
    assert outcome.precision_at[5] == 0.0
    assert outcome.mrr_at_10 == 0.0
    assert outcome.ndcg_at_10 == 0.0
    assert outcome.hit_at[5] == 0.0


def test_missing_slots_count_as_misses_for_precision() -> None:
    outcome = _score(["A"], ["A"])
    assert outcome.precision_at[5] == pytest.approx(0.2)
    assert outcome.precision_at[10] == pytest.approx(0.1)
    assert outcome.recall_at[5] == pytest.approx(1.0)


def test_duplicate_hits_do_not_increase_recall() -> None:
    outcome = _score(["A", "A", "A"], ["A", "B"])
    assert outcome.recall_at[5] == pytest.approx(0.5)
    assert outcome.precision_at[5] == pytest.approx(0.2)
    assert outcome.mrr_at_10 == pytest.approx(1.0)
    expected_dcg = 1 / math.log2(2)
    expected_idcg = 1 / math.log2(2) + 1 / math.log2(3)
    assert outcome.ndcg_at_10 == pytest.approx(expected_dcg / expected_idcg)


def test_empty_gold_is_excluded_from_positive_query_averages() -> None:
    answerable = _score(["A"], ["A"])
    unanswerable = _score(["A"], [])
    summary = aggregate([answerable, unanswerable])
    assert summary["answerable_queries"] == 1
    assert summary["unanswerable_queries"] == 1
    assert summary["recall_at"]["5"] == pytest.approx(1.0)
    assert summary["mrr_at_10"] == pytest.approx(1.0)
    assert summary["unanswerable"]["empty_result_rate"] == 0.0
    assert summary["unanswerable"]["mean_returned_results"] == pytest.approx(1.0)


def test_unanswerable_query_that_returns_nothing_is_an_abstention() -> None:
    summary = aggregate([_score([], [])])
    assert summary["unanswerable"]["empty_result_rate"] == pytest.approx(1.0)
    assert summary["unanswerable"]["max_returned_results"] == 0


def test_per_category_aggregation_separates_the_categories() -> None:
    lexical = score_query("q1", "lexical", "query", ["A"], ["A"])
    paraphrase = score_query("q2", "paraphrase", "query", ["X"], ["A"])
    by_category = aggregate_by_category([lexical, paraphrase])
    assert set(by_category) == {"lexical", "paraphrase"}
    assert by_category["lexical"]["recall_at"]["5"] == pytest.approx(1.0)
    assert by_category["paraphrase"]["recall_at"]["5"] == pytest.approx(0.0)


def test_percentile_uses_nearest_rank() -> None:
    values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
    assert percentile(values, 0.5) == 5.0
    assert percentile(values, 0.95) == 10.0
    assert percentile([], 0.5) == 0.0
    assert percentile([4.0], 0.95) == 4.0


def test_latency_summary_reports_the_requested_count() -> None:
    summary = latency_summary([1.0, 2.0, 3.0])
    assert summary["count"] == 3
    assert summary["min_ms"] == 1.0
    assert summary["max_ms"] == 3.0
    assert summary["p50_ms"] == 2.0
    assert summary["p95_ms"] == 3.0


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


def test_fixture_ids_are_unique() -> None:
    fixture = load_fixture(FIXTURE_PATH)
    ids = [record.id for record in fixture.records]
    assert len(ids) == len(set(ids))
    query_ids = [query.id for query in fixture.queries]
    assert len(query_ids) == len(set(query_ids))


def test_empty_corpus_is_rejected(tmp_path: Path) -> None:
    import json

    empty = tmp_path / "empty.json"
    empty.write_text(
        json.dumps({"schema_version": 1, "records": [], "queries": []}), encoding="utf-8"
    )
    with pytest.raises(FixtureError):
        load_fixture(empty)


def test_fixture_with_a_blank_record_is_rejected(tmp_path: Path) -> None:
    import json

    blank = tmp_path / "blank.json"
    blank.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "records": [{"id": "a", "content": "   "}],
                "queries": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(FixtureError):
        load_fixture(blank)
