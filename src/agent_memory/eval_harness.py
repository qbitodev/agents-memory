"""Retrieval quality + latency evaluation harness for Agent Memory.

Runs a built-in default fixture suite of realistic coding-agent turns
spanning semantic, episodic, and procedural intents, or a user-supplied
JSON/YAML fixture file, and reports Recall@5 per intent family, Precision@5,
p95 latency, and a pass verdict.
"""

from __future__ import annotations

import json
import math
import shutil
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from .abstention import apply_abstention, validate_min_coverage
from .config import RetrievalConfig
from .embeddings import EmbeddingProvider, get_embedding_provider
from .models import MemoryRecord, MemorySource
from .retrieval import hybrid_search
from .store import ScopeStore

#: Metrics whose target is a floor (``value >= target``) rather than a ceiling.
FLOOR_METRICS = (
    "recall_at_5_semantic",
    "recall_at_5_episodic",
    "recall_at_5_procedural",
    "precision_at_5",
)


@dataclass(frozen=True)
class EvalTargets:
    """The one definition of the retrieval scorecard targets.

    The design plan states two sets of thresholds (Section 10 and Section 15);
    the stricter of the two is kept, and it lives here alone so the benchmark
    scorecard, ``memory eval`` and the test-suite assertions cannot drift apart.

    The latency budget is a ceiling (``value < target``); the recall and
    precision targets are floors. Latency is hardware-dependent, so a run's
    ``p95_latency_ms`` is only comparable with another run on a similar machine
    — the quality targets, in contrast, are deterministic.
    """

    recall_at_5_semantic: float = 0.85
    recall_at_5_episodic: float = 0.75
    recall_at_5_procedural: float = 0.80
    precision_at_5: float = 0.70
    p95_latency_ms: float = 75.0

    def as_dict(self) -> dict[str, float]:
        """Targets keyed by metric name, in scorecard order."""
        return {
            "recall_at_5_semantic": self.recall_at_5_semantic,
            "recall_at_5_episodic": self.recall_at_5_episodic,
            "recall_at_5_procedural": self.recall_at_5_procedural,
            "precision_at_5": self.precision_at_5,
            "p95_latency_ms": self.p95_latency_ms,
        }

    def met(self, metrics: Mapping[str, Any]) -> dict[str, bool]:
        """Per-metric target check; a missing metric counts as not met."""
        outcome: dict[str, bool] = {}
        for key, target in self.as_dict().items():
            value = metrics.get(key)
            if value is None:
                outcome[key] = False
            elif key in FLOOR_METRICS:
                outcome[key] = float(value) >= target
            else:
                outcome[key] = float(value) < target
        return outcome

    def missed(self, metrics: Mapping[str, Any]) -> list[str]:
        """Metrics that did not meet their target, in scorecard order."""
        return [key for key, ok in self.met(metrics).items() if not ok]

    def describe(self, key: str) -> str:
        """Human-readable target, e.g. ``>= 0.85`` or ``< 75``."""
        target = self.as_dict()[key]
        comparator = ">=" if key in FLOOR_METRICS else "<"
        return f"{comparator} {target:g}"


#: The targets every published scorecard is judged against.
DEFAULT_TARGETS = EvalTargets()


def quality_only(targets: EvalTargets = DEFAULT_TARGETS) -> EvalTargets:
    """Return ``targets`` with the latency budget removed.

    The recall and precision floors are deterministic; the p95 budget is not,
    so a gate that has to pass on any machine (CI, a laptop) asserts the
    quality targets and still reports the measured latency.
    """
    return replace(targets, p95_latency_ms=math.inf)


#: The instant the eval corpus is seeded against and ranked at. Seeding used
#: ``datetime.now()`` and ranking used the wall clock, so every run measured a
#: slightly different corpus age and the published scorecard was not
#: bit-reproducible. Both now use this one instant, which keeps each fixture
#: record exactly at its ``days_ago`` age on every run and every machine.
EVAL_REFERENCE_NOW = datetime(2026, 1, 1, tzinfo=UTC)

DEFAULT_FIXTURES: list[dict[str, Any]] = [
    # --- semantic ---
    {
        "query": "How does the agent-memory system persist memories durably?",
        "intent": "semantic",
        "expected_summaries": [
            "agent-memory persists every memory as markdown plus a SQLite index",
            "memory records are written as markdown files with YAML frontmatter",
        ],
    },
    {
        "query": "What is the memory hierarchy L1 L2 L3?",
        "intent": "semantic",
        "expected_summaries": [
            "memories follow an L1 raw observation, L2 merged, L3 core promotion hierarchy",
            "L1 atoms are extracted per turn and promoted to L2 by lazy merge",
        ],
    },
    {
        "query": "Explain how scopes project and global are separated.",
        "intent": "semantic",
        "expected_summaries": [
            "project scope lives in .agent-memory while global scope lives in ~/.agent-memory",
            "project memories are boosted over global memories during hybrid search",
        ],
    },
    # --- episodic ---
    {
        "query": "Yesterday I fixed a SQLite WAL deadlock, what did I conclude?",
        "intent": "episodic",
        "expected_summaries": [
            "fixed sqlite WAL checkpoint deadlock by setting busy_timeout",
            "the deadlock came from concurrent checkpoint threads",
        ],
    },
    {
        "query": "Last session the deploy failed on the migrations job, what happened?",
        "intent": "episodic",
        "expected_summaries": [
            "deploy failed because the migrations job ran out of disk space",
            "cleared the migrations job disk and re-ran the deploy successfully",
        ],
    },
    {
        "query": "When did I last review the authentication module?",
        "intent": "episodic",
        "expected_summaries": [
            "reviewed the authentication module and flagged token refresh handling",
            "the auth module review flagged the refresh token rotation logic",
        ],
    },
    {
        "query": "Recall the profiling session where we found the N+1 query.",
        "intent": "episodic",
        "expected_summaries": [
            "profiling revealed an N+1 query in the project list endpoint",
            "the N+1 query was fixed by adding a join fetch",
        ],
    },
    # --- procedural ---
    {
        "query": "How do I run the test suite for the memory package?",
        "intent": "procedural",
        "expected_summaries": [
            "run the memory tests with pytest tests/test_retrieval_and_eval.py",
            "run pytest from the repository root with the src path configured",
        ],
    },
    {
        "query": "How can I add a new memory record from the command line?",
        "intent": "procedural",
        "expected_summaries": [
            "add a memory with memory add --summary and --type",
            "use the memory add subcommand to store a new record",
        ],
    },
    {
        "query": "What's the procedure to redact secrets before storing a memory?",
        "intent": "procedural",
        "expected_summaries": [
            "secrets are redacted by redact_secrets before upserting a record",
            "redaction strips api keys and bearer tokens before storage",
        ],
    },
    {
        "query": "How do I consolidate the transcript into long-term memory?",
        "intent": "procedural",
        "expected_summaries": [
            "run memory consolidate to extract atoms from the session transcript",
            "consolidation extracts atoms and applies the L1 to L3 gates",
        ],
    },
]

# Corpus seeded for the benchmark. Each fixture's expected summaries are
# matched against this corpus (case-insensitive substring over summary+body).
# ``distractor: True`` marks off-topic records that must NOT rank in the top-5.
FIXTURE_RECORDS: list[dict[str, Any]] = [
    {
        "type": "semantic",
        "summary": "agent-memory persists every memory as markdown plus a SQLite index",
        "body": "Durability model: every MemoryRecord is written as markdown under memories/ and indexed in SQLite (FTS5 plus vectors).",
    },
    {
        "type": "semantic",
        "summary": "memory records are written as markdown files with YAML frontmatter",
        "body": "The canonical serialization is YAML frontmatter plus a markdown header and body.",
    },
    {
        "type": "semantic",
        "summary": "memories follow an L1 raw observation, L2 merged, L3 core promotion hierarchy",
        "body": "L1 atoms are extracted per turn, L2 merges duplicate observations, L3 is hand-curated core memory.",
    },
    {
        "type": "semantic",
        "summary": "L1 atoms are extracted per turn and promoted to L2 by lazy merge",
        "body": "Lazy merge triggers when cosine similarity or jaccard similarity crosses the configured threshold.",
    },
    {
        "type": "semantic",
        "summary": "project scope lives in .agent-memory while global scope lives in ~/.agent-memory",
        "body": "Scope separation keeps project-specific knowledge out of the global scope.",
    },
    {
        "type": "semantic",
        "summary": "project memories are boosted over global memories during hybrid search",
        "body": "Hybrid search applies a 1.15x scope boost to project-scope stores.",
    },
    {
        "type": "episodic",
        "summary": "fixed sqlite WAL checkpoint deadlock by setting busy_timeout",
        "body": "The checkpoint deadlock appeared under concurrent writers; busy_timeout plus synchronous=NORMAL resolved it.",
        "days_ago": 1,
    },
    {
        "type": "episodic",
        "summary": "the deadlock came from concurrent checkpoint threads",
        "body": "Two checkpoint threads raced on the same WAL file.",
        "days_ago": 1,
    },
    {
        "type": "episodic",
        "summary": "deploy failed because the migrations job ran out of disk space",
        "body": "The migrations job filled the disk; clearing old dumps let the deploy complete.",
        "days_ago": 2,
    },
    {
        "type": "episodic",
        "summary": "cleared the migrations job disk and re-ran the deploy successfully",
        "body": "After clearing stale dumps the migrations job completed.",
        "days_ago": 2,
    },
    {
        "type": "episodic",
        "summary": "reviewed the authentication module and flagged token refresh handling",
        "body": "The review flagged the refresh token rotation logic as fragile.",
        "days_ago": 3,
    },
    {
        "type": "episodic",
        "summary": "the auth module review flagged the refresh token rotation logic",
        "body": "Refresh tokens were not rotated on use, which was filed as a follow-up.",
        "days_ago": 3,
    },
    {
        "type": "episodic",
        "summary": "profiling revealed an N+1 query in the project list endpoint",
        "body": "The profiler showed the project list endpoint issuing one query per row.",
        "days_ago": 5,
    },
    {
        "type": "episodic",
        "summary": "the N+1 query was fixed by adding a join fetch",
        "body": "A single join fetch replaced the per-row lookups.",
        "days_ago": 5,
    },
    {
        "type": "procedural",
        "summary": "run the memory tests with pytest tests/test_retrieval_and_eval.py",
        "body": "Execute the retrieval and eval tests with the project venv pytest.",
    },
    {
        "type": "procedural",
        "summary": "run pytest from the repository root with the src path configured",
        "body": "pyproject configures pythonpath=src so imports resolve from the repo root.",
    },
    {
        "type": "procedural",
        "summary": "add a memory with memory add --summary and --type",
        "body": "The CLI add subcommand accepts a summary, type, and optional body.",
    },
    {
        "type": "procedural",
        "summary": "use the memory add subcommand to store a new record",
        "body": "Records added via CLI start as provisional L1 memories.",
    },
    {
        "type": "procedural",
        "summary": "secrets are redacted by redact_secrets before upserting a record",
        "body": "redact_secrets strips api keys, bearer tokens, and private key blocks.",
    },
    {
        "type": "procedural",
        "summary": "redaction strips api keys and bearer tokens before storage",
        "body": "Any sk- or Bearer token is replaced with [REDACTED] before indexing.",
    },
    {
        "type": "procedural",
        "summary": "run memory consolidate to extract atoms from the session transcript",
        "body": "Consolidation reads the session transcript and extracts candidate atoms.",
    },
    {
        "type": "procedural",
        "summary": "consolidation extracts atoms and applies the L1 to L3 gates",
        "body": "The L1 to L3 gates include lazy merge, contradiction handling, and L3 promotion.",
    },
    # Off-topic distractors that must not rank in the top-5.
    {
        "type": "semantic",
        "summary": "the office coffee machine needs descaling every three months",
        "body": "Facilities note about the shared kitchen appliance.",
        "distractor": True,
    },
    {
        "type": "episodic",
        "summary": "team offsite featured a long discussion about brand colors",
        "body": "The offsite agenda was dominated by the brand palette discussion.",
        "days_ago": 30,
        "distractor": True,
    },
    {
        "type": "procedural",
        "summary": "renew the domain registration before it lapses next quarter",
        "body": "Administrative reminder about the annual domain renewal.",
        "distractor": True,
    },
]


def _load_fixture_file(path: Path | str) -> list[dict[str, Any]]:
    """Load a user-supplied JSON or YAML fixture file into a turns list."""
    fixture_path = Path(path)
    if not fixture_path.exists():
        raise FileNotFoundError(f"Fixture file not found: {fixture_path}")
    text = fixture_path.read_text(encoding="utf-8")
    if fixture_path.suffix.lower() in (".yaml", ".yml"):
        loaded = yaml.safe_load(text)
    else:
        loaded = json.loads(text)
    if isinstance(loaded, dict):
        for key in ("turns", "queries", "fixtures", "cases"):
            if isinstance(loaded.get(key), list):
                return [dict(item) for item in loaded[key] if isinstance(item, dict)]
        raise ValueError(
            "Fixture file must be a list of turns or a mapping with a "
            f"'turns'/'queries' key; got keys: {sorted(loaded.keys())}"
        )
    if not isinstance(loaded, list):
        raise ValueError(f"Fixture file must be a list of turns; got {type(loaded).__name__}")
    return [dict(item) for item in loaded if isinstance(item, dict)]


def _load_fixture_records(path: Path | str | None) -> list[dict[str, Any]]:
    """Load optional extra corpus records from a mapping-style fixture file."""
    if not path:
        return []
    fixture_path = Path(path)
    if not fixture_path.exists():
        return []
    text = fixture_path.read_text(encoding="utf-8")
    if fixture_path.suffix.lower() in (".yaml", ".yml"):
        loaded = yaml.safe_load(text)
    else:
        loaded = json.loads(text)
    if isinstance(loaded, dict) and isinstance(loaded.get("records"), list):
        return [dict(item) for item in loaded["records"] if isinstance(item, dict)]
    return []


def _seed_store(
    store: Any,
    extra_records: list[dict[str, Any]] | None = None,
) -> None:
    """Populate a fresh store with the fixture corpus (plus any pack records)."""
    now = EVAL_REFERENCE_NOW
    all_specs = list(FIXTURE_RECORDS) + list(extra_records or [])
    for index, spec in enumerate(all_specs):
        days_ago = int(spec.get("days_ago", index % 7))
        if spec.get("distractor"):
            days_ago = 400
        created = (
            (now - timedelta(days=days_ago))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        record = MemoryRecord(
            id=spec.get("id") or f"fx_{index:03d}",
            type=spec["type"],
            summary=spec["summary"],
            body=spec.get("body", ""),
            status="verified",
            scope="project",
            entities=spec.get("entities", []),
            source=MemorySource(agent="eval", session_id="eval-seed", turn=index),
            created_at=created,
        )
        # The store owns embedding generation through the shared preparation
        # boundary, so every fixture vector uses the same canonical input.
        store.upsert_record(record)


def make_eval_store(
    scope_dir: Path,
    provider: EmbeddingProvider | None = None,
    extra_records: list[dict[str, Any]] | None = None,
) -> Any:
    """Create a project ScopeStore seeded with the fixture corpus."""
    from .store import ScopeStore

    store = ScopeStore(
        scope_dir,
        scope="project",
        is_project=True,
        embedding_provider=provider,
    )
    _seed_store(store, extra_records=extra_records)
    return store


def _matches_any_expected(record: MemoryRecord, expected: list[str]) -> bool:
    haystack = f"{record.summary}\n{record.body}".lower()
    return any(phrase.lower().strip() in haystack for phrase in expected if phrase.strip())


def _is_relevant(
    result_record: MemoryRecord, expected: list[str], intent: str, distractor_ids: set[str]
) -> bool:
    if _matches_any_expected(result_record, expected):
        return True
    if result_record.id in distractor_ids:
        return False
    return result_record.type == intent


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * (percentile / 100.0)
    lower = int(rank)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = rank - lower
    return float(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction)


def run_eval(
    fixtures_path: Path | str | None = None,
    stores: list[Any] | None = None,
    config: RetrievalConfig | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    tmp_root: Path | str | None = None,
    min_coverage: float | None = None,
    targets: EvalTargets = DEFAULT_TARGETS,
) -> dict[str, Any]:
    """Run the retrieval benchmark and return quality and latency metrics.

    Seeds an isolated temporary store with the fixture corpus (unless
    ``stores`` is supplied), runs ``hybrid_search`` for every fixture turn,
    and reports ``recall_at_5_semantic``, ``recall_at_5_episodic``,
    ``recall_at_5_procedural``, ``precision_at_5``, ``p95_latency_ms``,
    ``targets_met`` (per metric), ``missed_targets`` and ``passed`` — which is
    true only when every target in ``targets`` is met. Stores created here are
    removed afterwards unless ``tmp_root`` was supplied by the caller.

    Turns with ``intent: abstain`` have no answer in the corpus. They are left
    out of recall and precision; ``abstention_rate`` is the share of them that
    returned nothing once ``min_coverage`` abstention is applied (the same
    over-fetch-then-filter path ``memory search --min-coverage`` uses).
    """
    validate_min_coverage(min_coverage)
    fixtures = (
        _load_fixture_file(fixtures_path)
        if fixtures_path
        else [dict(fixture) for fixture in DEFAULT_FIXTURES]
    )
    fixtures = [fixture for fixture in fixtures if fixture.get("query")]
    if not fixtures:
        raise ValueError("Eval fixture suite is empty: provide turns with a 'query' field")

    cfg = config or RetrievalConfig()
    provider = embedding_provider or get_embedding_provider()
    extra_records = _load_fixture_records(fixtures_path)
    all_specs = list(FIXTURE_RECORDS) + list(extra_records)

    distractor_ids = {
        spec.get("id") or f"fx_{index:03d}"
        for index, spec in enumerate(all_specs)
        if spec.get("distractor")
    }

    owns_stores = stores is None
    cleanup_root: Path | None = None
    active_stores: list[ScopeStore]
    if stores is None:
        cleanup_root = (
            Path(tmp_root) if tmp_root else Path(tempfile.mkdtemp(prefix="agent-memory-eval-"))
        )
        try:
            project_store = make_eval_store(
                cleanup_root / "project", provider, extra_records=extra_records
            )
        except Exception:
            shutil.rmtree(cleanup_root, ignore_errors=True)
            raise
        active_stores = [project_store]
    else:
        active_stores = list(stores)

    latencies: list[float] = []
    per_turn: list[dict[str, Any]] = []
    family_hits: dict[str, list[bool]] = {"semantic": [], "episodic": [], "procedural": []}
    precision_num = 0
    precision_den = 0
    abstained: list[bool] = []
    tag_hits: dict[str, list[bool]] = {}
    reciprocal_ranks: list[float] = []

    try:
        for fixture in fixtures:
            query = str(fixture["query"])
            intent = str(fixture.get("intent", "general")).lower()
            expected = [str(summary) for summary in (fixture.get("expected_summaries") or [])]
            limit = int(fixture.get("limit", 5))

            started = time.perf_counter()
            time.sleep(0.0)
            try:
                fetch = limit if min_coverage is None else max(limit * 3, 30)
                results = hybrid_search(
                    query,
                    active_stores,
                    config=cfg,
                    embedding_provider=provider,
                    limit=fetch,
                    now=EVAL_REFERENCE_NOW,
                )
                results = apply_abstention(results, query, min_coverage)[:limit]
            finally:
                latencies.append((time.perf_counter() - started) * 1000.0)

            top = results[:5]
            if intent == "abstain":
                abstained.append(not top)
                per_turn.append(
                    {
                        "query": query,
                        "intent": intent,
                        "abstained": not top,
                        "top_ids": [result.record.id for result in top],
                        "latency_ms": latencies[-1],
                    }
                )
                continue
            hit = bool(expected) and any(
                _matches_any_expected(result.record, expected) for result in top
            )
            if intent in family_hits:
                family_hits[intent].append(hit)
            for tag in fixture.get("tags") or []:
                tag_hits.setdefault(str(tag), []).append(hit)
            first = next(
                (
                    rank
                    for rank, result in enumerate(top, start=1)
                    if _matches_any_expected(result.record, expected)
                ),
                None,
            )
            reciprocal_ranks.append(1.0 / first if first else 0.0)

            if top:
                relevant = sum(
                    1
                    for result in top
                    if _is_relevant(result.record, expected, intent, distractor_ids)
                )
                precision_num += relevant
                precision_den += len(top)

            per_turn.append(
                {
                    "query": query,
                    "intent": intent,
                    "hit": hit,
                    "top_ids": [result.record.id for result in top],
                    "distractors_in_top": [
                        result.record.id for result in top if result.record.id in distractor_ids
                    ],
                    "latency_ms": latencies[-1],
                }
            )

        recall = {
            family: (sum(1.0 for hit in hits if hit) / len(hits)) if hits else 0.0
            for family, hits in family_hits.items()
        }
        precision_at_5 = (precision_num / precision_den) if precision_den else 0.0
        p95_latency_ms = _percentile(latencies, 95.0)

        result: dict[str, Any] = {
            "recall_at_5_semantic": round(recall["semantic"], 4),
            "recall_at_5_episodic": round(recall["episodic"], 4),
            "recall_at_5_procedural": round(recall["procedural"], 4),
            "precision_at_5": round(precision_at_5, 4),
            "p95_latency_ms": round(p95_latency_ms, 2),
            "num_fixtures": len(fixtures),
            "mrr_at_5": (
                round(sum(reciprocal_ranks) / len(reciprocal_ranks), 4)
                if reciprocal_ranks
                else None
            ),
            "recall_at_5_by_tag": {
                tag: {"recall": round(sum(1.0 for h in hits if h) / len(hits), 4), "n": len(hits)}
                for tag, hits in sorted(tag_hits.items())
            },
            "abstention_rate": (
                round(sum(1.0 for a in abstained if a) / len(abstained), 4) if abstained else None
            ),
            "num_abstain": len(abstained),
            "min_coverage": min_coverage,
            "turns": per_turn,
        }
        targets_met = targets.met(result)
        result["targets_met"] = targets_met
        result["missed_targets"] = [key for key, ok in targets_met.items() if not ok]
        result["passed"] = not result["missed_targets"]
        return result
    finally:
        if owns_stores and cleanup_root is not None and tmp_root is None:
            shutil.rmtree(cleanup_root, ignore_errors=True)
