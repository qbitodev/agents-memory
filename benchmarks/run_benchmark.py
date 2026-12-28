#!/usr/bin/env python3
"""Benchmark runner for the agent-memory coding-agent evaluation packs.

Runs ``agent_memory.eval_harness.run_eval`` against the built-in default
fixtures and ``benchmarks/fixtures/coding_agent_eval.yaml``, prints a Markdown
and JSON scorecard, and exits 0 when every scorecard target passes.
The targets themselves live in ``agent_memory.eval_harness.DEFAULT_TARGETS``.

Usage::

    ./benchmarks/run_benchmark.py            # print scorecard, exit 0/1
    python -m benchmarks.run_benchmark       # same, as a module
    from benchmarks.run_benchmark import run_benchmark
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from agent_memory.eval_harness import (  # noqa: E402
    DEFAULT_TARGETS,
    EVAL_REFERENCE_NOW,
    EvalTargets,
    run_eval,
)
from agent_memory.models import MemoryRecord, MemorySource  # noqa: E402

FIXTURES_PATH = Path(__file__).resolve().parent / "fixtures" / "coding_agent_eval.yaml"

# The scorecard targets are defined once, in ``agent_memory.eval_harness``, so
# this script, ``memory eval`` and the test suite cannot disagree about them.
TARGETS: dict[str, float] = DEFAULT_TARGETS.as_dict()

METRIC_LABELS = {
    "recall_at_5_semantic": "Recall@5 (semantic)",
    "recall_at_5_episodic": "Recall@5 (episodic)",
    "recall_at_5_procedural": "Recall@5 (procedural)",
    "precision_at_5": "Precision@5",
    "p95_latency_ms": "p95 latency (ms)",
}


def _require_fts5() -> None:
    """Fail fast with an actionable message when the interpreter lacks FTS5."""
    import sqlite3

    try:
        sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(x)")
    except sqlite3.OperationalError as exc:
        raise SystemExit(
            "error: this interpreter's SQLite lacks the FTS5 module, which the "
            "memory store requires for full-text search. Run the benchmark with "
            "the project venv interpreter: .venv/bin/python benchmarks/run_benchmark.py"
        ) from exc


def _pack_stores(fixtures_path: Path, tmp_root: Path | None) -> list[Any] | None:
    """Build the eval store a fixture pack asks for.

    Self-contained packs ship a ``records`` corpus alongside ``cases``; plain
    list packs are answered from the built-in corpus, so ``run_eval`` owns
    seeding and we return None.
    """
    loaded = _load_pack(fixtures_path)
    if not isinstance(loaded, dict) or not loaded.get("records"):
        return None

    from agent_memory.embeddings import get_embedding_provider
    from agent_memory.eval_harness import make_eval_store

    provider = get_embedding_provider()
    root = (
        tmp_root if tmp_root is not None else Path(tempfile.mkdtemp(prefix="agent-memory-bench-"))
    )
    store = make_eval_store(root / "pack-project", provider)
    _seed_pack_records(store, loaded["records"], provider)
    return [store]


def _load_pack(fixtures_path: Path) -> Any:
    import yaml

    text = Path(fixtures_path).read_text(encoding="utf-8")
    loaded = yaml.safe_load(text)
    return loaded if loaded is not None else {}


def _seed_pack_records(store: Any, records: list[dict[str, Any]], provider: Any) -> None:
    """Seed a pack's own corpus into an eval store, mirroring the harness seeding.

    The reference instant is the harness's fixed ``EVAL_REFERENCE_NOW`` so the
    ages match the suite that will rank these records.
    """
    from datetime import timedelta

    now = EVAL_REFERENCE_NOW
    for index, spec in enumerate(records):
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
            id=str(spec.get("id") or f"pack_{index:03d}"),
            type=str(spec.get("type", "semantic")),  # type: ignore[arg-type]
            summary=str(spec.get("summary", "")),
            body=str(spec.get("body", "")),
            status="verified",
            scope="project",
            entities=list(spec.get("entities", [])),
            source=MemorySource(agent="eval", session_id="pack-seed", turn=index),
            created_at=created,
        )
        vector = None
        try:
            vectors = provider.embed_texts([record.content])
            vector = vectors[0] if vectors else None
        except Exception:
            vector = None
        store.upsert_record(record, embedding=vector)


def evaluate(
    fixtures_path: Path | str | None = None,
    tmp_root: Path | str | None = None,
) -> dict[str, Any]:
    """Run run_eval for the built-in suite and the YAML pack; return merged metrics.

    Both suites run against the same isolated seeded store so the scorecard
    reflects one corpus, not two. ``fixtures_path`` defaults to the pack shipped
    next to this script.
    """
    path = Path(fixtures_path) if fixtures_path else FIXTURES_PATH
    tmp = Path(tmp_root) if tmp_root else None
    _require_fts5()
    default_eval = run_eval(fixtures_path=None, tmp_root=tmp)
    pack_eval = run_eval(
        fixtures_path=path,
        stores=_pack_stores(path, tmp),
    )

    metrics = {
        "recall_at_5_semantic": min(
            default_eval["recall_at_5_semantic"], pack_eval["recall_at_5_semantic"]
        ),
        "recall_at_5_episodic": min(
            default_eval["recall_at_5_episodic"], pack_eval["recall_at_5_episodic"]
        ),
        "recall_at_5_procedural": min(
            default_eval["recall_at_5_procedural"], pack_eval["recall_at_5_procedural"]
        ),
        "precision_at_5": min(default_eval["precision_at_5"], pack_eval["precision_at_5"]),
        "p95_latency_ms": max(default_eval["p95_latency_ms"], pack_eval["p95_latency_ms"]),
    }
    metrics.update(
        {
            "num_fixtures": default_eval["num_fixtures"] + pack_eval["num_fixtures"],
            "default_suite": default_eval,
            "pack_suite": pack_eval,
        }
    )
    metrics["generated_at"] = datetime.now(UTC).replace(microsecond=0).isoformat()
    metrics["provenance"] = _provenance()
    metrics["targets"] = DEFAULT_TARGETS.as_dict()
    metrics["missed_targets"] = DEFAULT_TARGETS.missed(metrics)
    metrics["passed"] = not metrics["missed_targets"]
    metrics["abstention_sweep"] = abstention_sweep(path, tmp)
    return metrics


ABSTENTION_THRESHOLDS = (None, 0.4, 0.5, 0.6, 0.7)


def abstention_sweep(fixtures_path: Path, tmp_root: Path | None) -> list[dict[str, Any]]:
    """Measure ``--min-coverage`` on the pack: recall/precision cost vs. abstention rate.

    Reported only; it never gates ``passed`` (the roadmap's measure-first rule).
    """
    rows: list[dict[str, Any]] = []
    owned = None if tmp_root is not None else Path(tempfile.mkdtemp(prefix="agent-memory-sweep-"))
    sweep_root = tmp_root if tmp_root is not None else owned
    assert sweep_root is not None
    try:
        for index, threshold in enumerate(ABSTENTION_THRESHOLDS):
            rows.append(_sweep_row(fixtures_path, sweep_root / f"sweep-{index}", threshold))
    finally:
        if owned is not None:
            shutil.rmtree(owned, ignore_errors=True)
    return rows


def _sweep_row(fixtures_path: Path, root: Path, threshold: float | None) -> dict[str, Any]:
    result = run_eval(
        fixtures_path=fixtures_path,
        stores=_pack_stores(fixtures_path, root),
        min_coverage=threshold,
    )
    return {
        "min_coverage": threshold,
        "recall_at_5_mean": round(
            (
                result["recall_at_5_semantic"]
                + result["recall_at_5_episodic"]
                + result["recall_at_5_procedural"]
            )
            / 3,
            4,
        ),
        "precision_at_5": result["precision_at_5"],
        "abstention_rate": result["abstention_rate"],
        "num_abstain": result["num_abstain"],
    }


def _provenance() -> dict[str, str]:
    """Which checkout, interpreter and platform produced this scorecard."""
    import platform
    import subprocess

    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        revision = out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - no git on PATH
        revision = "unknown"
    return {
        "git_revision": revision,
        "python": platform.python_version(),
        "platform": platform.platform(),
    }


def passes_targets(metrics: dict[str, Any], targets: EvalTargets = DEFAULT_TARGETS) -> bool:
    """True when every scorecard target is met."""
    return not targets.missed(metrics)


def format_markdown(metrics: dict[str, Any]) -> str:
    """Render the scorecard as a Markdown table."""
    lines = [
        "# Agent Memory Benchmark Scorecard",
        "",
        "| Metric | Target | Actual | Status |",
        "|---|---|---|---|",
    ]
    met = DEFAULT_TARGETS.met(metrics)
    for key in TARGETS:
        value = float(metrics[key])
        lines.append(
            f"| {METRIC_LABELS[key]} | {DEFAULT_TARGETS.describe(key)} | {value:.2f} | "
            f"{'PASS' if met[key] else 'FAIL'} |"
        )
    lines.append("")
    provenance = metrics.get("provenance") or {}
    if provenance:
        lines.append(
            f"- provenance: `{provenance.get('git_revision')}` on "
            f"Python {provenance.get('python')} ({provenance.get('platform')}), "
            f"{metrics.get('generated_at')}"
        )
    lines.append(
        f"- fixtures evaluated: {metrics['num_fixtures']} "
        f"(default {metrics['default_suite']['num_fixtures']} + "
        f"pack {metrics['pack_suite']['num_fixtures']})"
    )
    lines.append(
        f"- default suite passed: {metrics['default_suite']['passed']}; "
        f"pack suite passed: {str(metrics['pack_suite']['passed']).lower()}"
    )
    pack = metrics.get("pack_suite") or {}
    by_tag = {
        tag: row for tag, row in (pack.get("recall_at_5_by_tag") or {}).items() if row["n"] >= 3
    }
    if pack.get("mrr_at_5") is not None:
        lines.append(f"- pack MRR@5 (reported only): {pack['mrr_at_5']:.2f}")
    if by_tag:
        lines += [
            "",
            "## Pack Recall@5 by tag (n >= 3, reported only)",
            "",
            "| Tag | n | Recall@5 |",
            "|---|---|---|",
        ]
        lines += [f"| {tag} | {row['n']} | {row['recall']:.2f} |" for tag, row in by_tag.items()]
    sweep = metrics.get("abstention_sweep") or []
    if sweep:
        lines += [
            "",
            "## Abstention sweep (pack, reported only)",
            "",
            "| --min-coverage | Mean Recall@5 | Precision@5 | Abstained on unanswerable |",
            "|---|---|---|---|",
        ]
        for row in sweep:
            label = "off" if row["min_coverage"] is None else f"{row['min_coverage']:g}"
            rate = row["abstention_rate"]
            rate_text = "n/a" if rate is None else f"{rate:.2f} of {row['num_abstain']}"
            lines.append(
                f"| {label} | {row['recall_at_5_mean']:.2f} | "
                f"{row['precision_at_5']:.2f} | {rate_text} |"
            )
    return "\n".join(lines) + "\n"


def format_json(metrics: dict[str, Any]) -> str:
    return json.dumps(metrics, indent=2, sort_keys=True)


def run_benchmark(
    fixtures_path: Path | str | None = None,
    tmp_root: Path | str | None = None,
    output_json: Path | str | None = None,
) -> dict[str, Any]:
    """Run the benchmark, write scorecard artifacts, and return the metrics.

    Prints a Markdown scorecard and (optionally) writes a JSON scorecard to
    ``output_json``. Callers should inspect the ``passed`` key.
    """
    metrics = evaluate(fixtures_path=fixtures_path, tmp_root=tmp_root)
    print(format_markdown(metrics))
    if output_json:
        Path(output_json).write_text(format_json(metrics), encoding="utf-8")
    return metrics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the agent-memory retrieval benchmark scorecard."
    )
    parser.add_argument(
        "--fixtures",
        type=Path,
        default=None,
        help="path to a YAML/JSON fixture pack (defaults to the bundled pack)",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="write the JSON scorecard to this path",
    )
    args = parser.parse_args(argv)

    try:
        metrics = run_benchmark(fixtures_path=args.fixtures, output_json=args.json_out)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    return 0 if metrics["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
