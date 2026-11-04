"""Retrieval metrics for the shared cross-project benchmark.

The definitions here are the standard ones, spelled out so a reader can check
a number by hand:

``Hit@k``
    Fraction of answerable queries whose top-``k`` list contains at least one
    relevant id.
``Recall@k``
    ``distinct relevant ids found in the top k`` divided by ``the query's
    total number of relevant ids``. The denominator is the gold set size, not
    ``k``: a missing slot can never increase recall.
``Precision@k``
    ``distinct relevant ids found in the top k`` divided by ``k`` — the
    denominator is fixed, so a short result list counts its missing slots as
    misses.
``MRR@10``
    Reciprocal rank of the first relevant hit, truncated at rank 10.
``nDCG@10``
    Binary gain: ``1/log2(rank+1)`` for a relevant hit at 1-based rank ``r``,
    ideal ordering ``1/log2(i+1)`` for ``i = 1..min(10, gold_count)``.

A repeated id in one result list is relevant only at its first occurrence:
later occurrences keep their rank slot but add no gain and never raise recall.

Answerable and unanswerable queries are never averaged together. Unanswerable
queries (empty gold set) are reported separately as an abstention measurement.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

#: Cut-offs reported for every answerable query.
CUTOFFS: tuple[int, ...] = (1, 5, 10)

#: The cut-off used for MRR and nDCG.
RANKING_CUTOFF = 10


@dataclass(frozen=True)
class QueryOutcome:
    """Scored result for one query against one engine."""

    query_id: str
    category: str
    query: str
    relevant_ids: tuple[str, ...]
    ranked_ids: tuple[str, ...]
    hit_at: dict[int, float] = field(default_factory=dict)
    recall_at: dict[int, float] = field(default_factory=dict)
    precision_at: dict[int, float] = field(default_factory=dict)
    mrr_at_10: float = 0.0
    ndcg_at_10: float = 0.0

    @property
    def answerable(self) -> bool:
        return bool(self.relevant_ids)

    def as_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "category": self.category,
            "query": self.query,
            "relevant_ids": list(self.relevant_ids),
            "ranked_ids": list(self.ranked_ids),
            "hit_at": {str(k): v for k, v in self.hit_at.items()},
            "recall_at": {str(k): v for k, v in self.recall_at.items()},
            "precision_at": {str(k): v for k, v in self.precision_at.items()},
            "mrr_at_10": self.mrr_at_10,
            "ndcg_at_10": self.ndcg_at_10,
            "answerable": self.answerable,
        }


def _first_occurrence_relevant(
    ranked_ids: Sequence[str],
    gold: frozenset[str],
    cutoff: int,
) -> list[int]:
    """Return the 0-based ranks that are relevant, honouring first-occurrence."""
    seen: set[str] = set()
    relevant_ranks: list[int] = []
    for index, memory_id in enumerate(ranked_ids[:cutoff]):
        if memory_id in gold and memory_id not in seen:
            relevant_ranks.append(index)
        seen.add(memory_id)
    return relevant_ranks


def score_query(
    query_id: str,
    category: str,
    query: str,
    ranked_ids: Sequence[str],
    relevant_ids: Sequence[str],
    cutoffs: Iterable[int] = CUTOFFS,
) -> QueryOutcome:
    """Score one ranked result list against its gold set."""
    gold = frozenset(relevant_ids)
    cut = tuple(cutoffs)
    hit_at: dict[int, float] = {}
    recall_at: dict[int, float] = {}
    precision_at: dict[int, float] = {}
    for k in cut:
        relevant_ranks = _first_occurrence_relevant(ranked_ids, gold, k)
        found = len({ranked_ids[index] for index in relevant_ranks})
        hit_at[k] = 1.0 if relevant_ranks else 0.0
        recall_at[k] = (found / len(gold)) if gold else 0.0
        precision_at[k] = (found / k) if k else 0.0

    mrr = 0.0
    ndcg = 0.0
    if gold:
        for index, memory_id in enumerate(ranked_ids[:RANKING_CUTOFF], start=1):
            if memory_id in gold:
                mrr = 1.0 / index
                break
        dcg = 0.0
        seen: set[str] = set()
        for index, memory_id in enumerate(ranked_ids[:RANKING_CUTOFF], start=1):
            if memory_id in gold and memory_id not in seen:
                dcg += 1.0 / math.log2(index + 1)
            seen.add(memory_id)
        ideal = sum(1.0 / math.log2(i + 1) for i in range(1, min(RANKING_CUTOFF, len(gold)) + 1))
        ndcg = (dcg / ideal) if ideal else 0.0

    return QueryOutcome(
        query_id=query_id,
        category=category,
        query=query,
        relevant_ids=tuple(relevant_ids),
        ranked_ids=tuple(ranked_ids),
        hit_at=hit_at,
        recall_at=recall_at,
        precision_at=precision_at,
        mrr_at_10=mrr,
        ndcg_at_10=ndcg,
    )


def _mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def aggregate(outcomes: Sequence[QueryOutcome]) -> dict[str, Any]:
    """Aggregate scored queries into the reported metric block.

    Macro averages cover answerable queries only. Unanswerable queries are
    reported as an abstention measurement.
    """
    answerable = [o for o in outcomes if o.answerable]
    unanswerable = [o for o in outcomes if not o.answerable]
    cutoffs = sorted(CUTOFFS)

    summary: dict[str, Any] = {
        "answerable_queries": len(answerable),
        "unanswerable_queries": len(unanswerable),
        "hit_at": {},
        "recall_at": {},
        "precision_at": {},
        "mrr_at_10": _mean([o.mrr_at_10 for o in answerable]),
        "ndcg_at_10": _mean([o.ndcg_at_10 for o in answerable]),
    }
    for k in cutoffs:
        summary["hit_at"][str(k)] = _mean([o.hit_at.get(k, 0.0) for o in answerable])
        summary["recall_at"][str(k)] = _mean([o.recall_at.get(k, 0.0) for o in answerable])
        summary["precision_at"][str(k)] = _mean([o.precision_at.get(k, 0.0) for o in answerable])

    if unanswerable:
        empty = sum(1 for o in unanswerable if not o.ranked_ids)
        returned = [len(o.ranked_ids) for o in unanswerable]
        summary["unanswerable"] = {
            "empty_result_rate": empty / len(unanswerable),
            "mean_returned_results": _mean([float(n) for n in returned]),
            "max_returned_results": max(returned),
        }
    else:
        summary["unanswerable"] = {
            "empty_result_rate": None,
            "mean_returned_results": None,
            "max_returned_results": None,
        }
    return summary


def aggregate_by_category(outcomes: Sequence[QueryOutcome]) -> dict[str, Any]:
    """Aggregate scored queries per query category."""
    categories: dict[str, list[QueryOutcome]] = {}
    for outcome in outcomes:
        categories.setdefault(outcome.category, []).append(outcome)
    return {name: aggregate(items) for name, items in sorted(categories.items())}


def percentile(values: Sequence[float], fraction: float) -> float:
    """Nearest-rank percentile.

    The same calculation is used for every engine so the numbers are
    comparable; no interpolation, no hardware-sensitive smoothing.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    if fraction <= 0:
        return ordered[0]
    if fraction >= 1:
        return ordered[-1]
    rank = math.ceil(fraction * len(ordered))
    index = min(max(rank - 1, 0), len(ordered) - 1)
    return ordered[index]


def latency_summary(durations_ms: Sequence[float]) -> dict[str, Any]:
    """Return the reported latency block for a list of measured durations."""
    return {
        "count": len(durations_ms),
        "p50_ms": percentile(durations_ms, 0.50),
        "p95_ms": percentile(durations_ms, 0.95),
        "min_ms": min(durations_ms) if durations_ms else 0.0,
        "max_ms": max(durations_ms) if durations_ms else 0.0,
        "mean_ms": _mean(list(durations_ms)),
    }
