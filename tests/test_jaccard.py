"""Shared Jaccard tokenization and similarity contracts."""

from __future__ import annotations

import pytest

from agent_memory.embeddings import jaccard_from_sets, jaccard_similarity, jaccard_token_set


def test_jaccard_token_set_normalizes_entities() -> None:
    assert jaccard_token_set("Cache CACHE retry_2!", [" Cache ", " QUEUE ", ""]) == frozenset(
        {"cache", "retry_2", "queue"}
    )


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [("", "", 0.0), ("cache", "", 0.0), ("cache", "queue", 0.0), ("cache", "cache", 1.0)],
)
def test_jaccard_empty_disjoint_and_identical(left: str, right: str, expected: float) -> None:
    assert jaccard_from_sets(jaccard_token_set(left, []), jaccard_token_set(right, [])) == expected
    assert jaccard_similarity(left, [], right, []) == expected


def test_jaccard_partial_overlap_with_entities() -> None:
    assert jaccard_similarity("cache retry", [" QUEUE "], "cache", ["queue", "worker"]) == 0.5
