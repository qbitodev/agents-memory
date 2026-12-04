"""Opt-in abstention: drop search results that do not cover the query's terms.

RRF scores are rank-based, so an absolute score threshold says nothing about
relevance. Abstention instead measures *query coverage*: the fraction of the
query's normalized terms and entities that also appear in a result's content,
entities or tags. A caller that sets ``min_coverage`` receives only results at
or above that fraction; an empty list is the explicit "nothing relevant" answer.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from agent_memory._store_queries import _STOP_WORDS, tokenize_entities_and_terms
from agent_memory.models import MemoryRecord, SearchResult

PREFIX_CHARS = 5


def _key(term: str) -> str:
    term = term.lower()
    return term[:PREFIX_CHARS] if len(term) >= PREFIX_CHARS else term


def _keys(values: Iterable[str]) -> set[str]:
    return {_key(value) for value in values if value}


def _text_keys(text: str) -> set[str]:
    """Entities plus every non-stopword alphanumeric token (short ones like ``CI`` included)."""
    entities, _ = tokenize_entities_and_terms(text)
    words = (w.lower() for w in re.findall(r"[A-Za-z0-9_]+", text))
    return {e.lower() for e in entities} | _keys(w for w in words if w not in _STOP_WORDS)


def validate_min_coverage(min_coverage: float | None) -> float | None:
    """Return ``min_coverage`` unchanged, or raise ``ValueError`` outside ``[0, 1]``."""
    if min_coverage is None:
        return None
    value = float(min_coverage)
    if not 0.0 <= value <= 1.0:
        raise ValueError("min_coverage must be between 0 and 1")
    return value


def query_coverage(query: str, record: MemoryRecord) -> float:
    """Fraction of the query's terms and entities found in ``record`` (1.0 for empty queries)."""
    wanted = _text_keys(query)
    if not wanted:
        return 1.0
    have = _text_keys(record.content) | _text_keys(" ".join(record.entities))
    have |= {entity.lower() for entity in record.entities}
    return len(wanted & have) / len(wanted)


def apply_abstention(
    results: list[SearchResult], query: str, min_coverage: float | None
) -> list[SearchResult]:
    """Keep results whose query coverage is at least ``min_coverage`` (no-op when ``None``)."""
    threshold = validate_min_coverage(min_coverage)
    if threshold is None:
        return results
    return [result for result in results if query_coverage(query, result.record) >= threshold]
