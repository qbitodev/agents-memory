"""The shared retrieval benchmark: one fixture corpus, one measurement.

Every engine under comparison receives the *same* records in the *same* order
through its own public add API, and the *same* queries. The scenario is
deliberately dumb: it inserts, flushes, queries, and reports. It never tunes a
peer for a query, never fuzzy-matches expected text, and never treats a shared
memory type as relevance — relevance comes from explicit gold ids only.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .metrics import (
    QueryOutcome,
    aggregate,
    aggregate_by_category,
    latency_summary,
    score_query,
)
from .protocol import MemoryAdapter

#: The number of results requested per query.
DEFAULT_TOP_K = 10

#: The number of warm passes measured after the cold pass.
DEFAULT_WARM_PASSES = 5

#: The query categories every fixture must cover.
REQUIRED_CATEGORIES: frozenset[str] = frozenset(
    {"lexical", "paraphrase", "multi_evidence", "unanswerable"}
)


class FixtureError(ValueError):
    """The fixture file is malformed and must not be used to create a store."""


class RetrievalContractError(RuntimeError):
    """An adapter broke the retrieval contract (for example: an unknown id)."""


@dataclass(frozen=True)
class FixtureRecord:
    """One corpus record."""

    id: str
    content: str


@dataclass(frozen=True)
class FixtureQuery:
    """One benchmark query with its explicit gold set."""

    id: str
    category: str
    query: str
    relevant_ids: tuple[str, ...]


@dataclass(frozen=True)
class Fixture:
    """A validated benchmark corpus."""

    path: Path
    sha256: str
    name: str
    records: tuple[FixtureRecord, ...]
    queries: tuple[FixtureQuery, ...]


@dataclass
class RetrievalResult:
    """The measured outcome of one retrieval scenario against one adapter."""

    adapter: str
    project: str
    fixture_name: str
    fixture_sha256: str
    id_map: dict[str, str] = field(default_factory=dict)
    outcomes: list[QueryOutcome] = field(default_factory=list)
    insertion_seconds: float = 0.0
    index_seconds: float = 0.0
    cold_latency: dict[str, Any] = field(default_factory=dict)
    warm_latency: dict[str, Any] = field(default_factory=dict)
    warm_passes: int = DEFAULT_WARM_PASSES
    top_k: int = DEFAULT_TOP_K
    mode: str = ""

    @property
    def summary(self) -> dict[str, Any]:
        return aggregate(self.outcomes)

    @property
    def by_category(self) -> dict[str, Any]:
        return aggregate_by_category(self.outcomes)

    def as_dict(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter,
            "project": self.project,
            "mode": self.mode,
            "fixture": {
                "name": self.fixture_name,
                "sha256": self.fixture_sha256,
                "records": len(self.id_map),
            },
            "top_k": self.top_k,
            "warm_passes": self.warm_passes,
            "insertion_seconds": self.insertion_seconds,
            "index_seconds": self.index_seconds,
            "summary": self.summary,
            "by_category": self.by_category,
            "latency": {
                "cold": self.cold_latency,
                "warm": self.warm_latency,
                "note": (
                    "Latency is measured inside the engine's own worker process; it "
                    "excludes process startup and IPC. The Xerj numbers are "
                    "loopback-client latency against an HTTP server, not in-process "
                    "engine time."
                ),
            },
            "queries": [outcome.as_dict() for outcome in self.outcomes],
        }


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise FixtureError(message)


def load_fixture(path: Path) -> Fixture:
    """Load and validate a benchmark fixture.

    Every structural problem raises :class:`FixtureError` *before* any store is
    created, so a malformed corpus can never half-populate an engine.
    """
    path = Path(path)
    _require(path.is_file(), f"fixture file not found: {path}")
    raw = path.read_bytes()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FixtureError(f"fixture is not valid JSON: {exc}") from exc

    _require(isinstance(payload, dict), "fixture must be a JSON object")
    _require(
        payload.get("schema_version") == 1,
        f"unsupported fixture schema_version: {payload.get('schema_version')!r}",
    )

    raw_records = payload.get("records")
    _require(
        isinstance(raw_records, list) and raw_records, "fixture needs a non-empty records list"
    )
    records: list[FixtureRecord] = []
    seen_record_ids: set[str] = set()
    for index, entry in enumerate(raw_records):
        _require(isinstance(entry, dict), f"record #{index} must be an object")
        record_id = entry.get("id")
        content = entry.get("content")
        _require(
            isinstance(record_id, str) and record_id.strip(),
            f"record #{index} needs a non-empty string id",
        )
        _require(
            isinstance(content, str) and content.strip(),
            f"record {record_id!r} needs non-empty content",
        )
        _require(record_id not in seen_record_ids, f"duplicate record id: {record_id!r}")
        seen_record_ids.add(record_id)
        records.append(FixtureRecord(id=record_id, content=content))

    raw_queries = payload.get("queries")
    _require(
        isinstance(raw_queries, list) and raw_queries, "fixture needs a non-empty queries list"
    )
    queries: list[FixtureQuery] = []
    seen_query_ids: set[str] = set()
    categories: set[str] = set()
    for index, entry in enumerate(raw_queries):
        _require(isinstance(entry, dict), f"query #{index} must be an object")
        query_id = entry.get("id")
        category = entry.get("category")
        query = entry.get("query")
        relevant = entry.get("relevant_ids")
        _require(
            isinstance(query_id, str) and query_id.strip(),
            f"query #{index} needs a non-empty string id",
        )
        _require(query_id not in seen_query_ids, f"duplicate query id: {query_id!r}")
        seen_query_ids.add(query_id)
        _require(
            isinstance(category, str) and category.strip(),
            f"query {query_id!r} needs a non-empty category",
        )
        _require(
            isinstance(query, str) and query.strip(),
            f"query {query_id!r} needs non-empty query text",
        )
        _require(isinstance(relevant, list), f"query {query_id!r} needs a relevant_ids list")
        for gold in relevant:
            _require(
                isinstance(gold, str) and gold in seen_record_ids,
                f"query {query_id!r} references an unknown record id: {gold!r}",
            )
        categories.add(category)
        queries.append(
            FixtureQuery(
                id=query_id,
                category=category,
                query=query,
                relevant_ids=tuple(relevant),
            )
        )

    missing = REQUIRED_CATEGORIES - categories
    _require(not missing, f"fixture is missing query categories: {sorted(missing)}")

    return Fixture(
        path=path,
        sha256=hashlib.sha256(raw).hexdigest(),
        name=str(payload.get("name") or path.stem),
        records=tuple(records),
        queries=tuple(queries),
    )


def _ranked_fixture_ids(
    hits: Sequence[Any],
    id_map: dict[str, str],
) -> list[str]:
    """Map adapter hits back to fixture ids, rejecting unknown ids."""
    ranked: list[str] = []
    for hit in hits:
        if hit.id not in id_map:
            raise RetrievalContractError(f"adapter returned an id that was never added: {hit.id!r}")
        ranked.append(id_map[hit.id])
    return ranked


def run_retrieval(
    adapter: MemoryAdapter,
    fixture: Fixture,
    *,
    top_k: int = DEFAULT_TOP_K,
    warm_passes: int = DEFAULT_WARM_PASSES,
    mode: str = "",
) -> RetrievalResult:
    """Insert the corpus, query it, and score the ranked results."""
    result = RetrievalResult(
        adapter=adapter.name,
        project=adapter.project,
        fixture_name=fixture.name,
        fixture_sha256=fixture.sha256,
        top_k=top_k,
        warm_passes=warm_passes,
        mode=mode,
    )

    started = time.perf_counter()
    for record in fixture.records:
        memory_id = adapter.add(record.content)
        if not memory_id:
            raise RetrievalContractError(f"add() returned an empty id for {record.id}")
        result.id_map[memory_id] = record.id
    result.insertion_seconds = time.perf_counter() - started

    started = time.perf_counter()
    adapter.flush()
    result.index_seconds = time.perf_counter() - started

    cold_durations: list[float] = []
    for query in fixture.queries:
        started = time.perf_counter()
        hits = adapter.search(query.query, limit=top_k)
        cold_durations.append((time.perf_counter() - started) * 1000.0)
        ranked = _ranked_fixture_ids(hits, result.id_map)
        result.outcomes.append(
            score_query(query.id, query.category, query.query, ranked, query.relevant_ids)
        )
    result.cold_latency = latency_summary(cold_durations)

    warm_durations: list[float] = []
    for _ in range(warm_passes):
        for query in fixture.queries:
            started = time.perf_counter()
            adapter.search(query.query, limit=top_k)
            warm_durations.append((time.perf_counter() - started) * 1000.0)
    result.warm_latency = latency_summary(warm_durations)
    return result
