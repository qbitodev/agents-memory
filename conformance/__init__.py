"""Cross-project conformance suite for memory implementations.

The suite runs one shared set of behavioral cases and one shared retrieval
benchmark against every implementation under comparison, so "which project
does what" becomes a measurement instead of a claim. Run it with::

    python -m conformance --adapter agent-memory
    python -m conformance --all --report benchmarks/results/memory_comparison.json

This package is a development tool: it is not part of the production wheel
and it never changes the behaviour of the memory engine.
"""

from __future__ import annotations

from .catalog import CATALOG, EXECUTABLE_ADAPTERS, CatalogEntry
from .executors import CaseOutcome, EngineExecutor, WorkerExecutor
from .metrics import (
    QueryOutcome,
    aggregate,
    aggregate_by_category,
    latency_summary,
    percentile,
    score_query,
)
from .protocol import (
    CAPABILITIES,
    AdapterResult,
    AdapterUnavailableError,
    CaseResult,
    Hit,
    MemoryAdapter,
    UnsupportedOperationError,
)
from .retrieval import (
    Fixture,
    FixtureError,
    RetrievalContractError,
    load_fixture,
    run_retrieval,
)
from .runner import build_report, measure_retrieval, render_json, render_markdown, run_case_set
from .spec import CASES, Case, case_names, select_cases

__all__ = [
    "AdapterResult",
    "AdapterUnavailableError",
    "CASES",
    "CATALOG",
    "CAPABILITIES",
    "Case",
    "CaseOutcome",
    "CaseResult",
    "CatalogEntry",
    "EngineExecutor",
    "EXECUTABLE_ADAPTERS",
    "Fixture",
    "FixtureError",
    "Hit",
    "MemoryAdapter",
    "QueryOutcome",
    "RetrievalContractError",
    "UnsupportedOperationError",
    "WorkerExecutor",
    "aggregate",
    "aggregate_by_category",
    "build_report",
    "case_names",
    "latency_summary",
    "load_fixture",
    "percentile",
    "render_json",
    "render_markdown",
    "run_case_set",
    "measure_retrieval",
    "run_retrieval",
    "score_query",
    "select_cases",
]
