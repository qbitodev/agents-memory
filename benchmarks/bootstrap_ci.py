"""Bootstrap confidence intervals for the committed head-to-head metrics.

The shared retrieval corpus has 20 answerable queries, so one query moves a
macro average by 0.05. This script resamples those per-query outcomes with a
fixed seed and reports a 95% percentile interval for every engine, plus a
*paired* interval for the difference against this repository (same queries,
same resample) — the honest way to read a 0.950 vs 0.800 gap on n = 20.

It reads only ``benchmarks/results/memory_comparison.json`` (the committed
per-query outcomes) and never re-runs an engine.

Run: ``.venv/bin/python benchmarks/bootstrap_ci.py``.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

RESULTS_DIR = Path(__file__).resolve().parent / "results"
SOURCE = RESULTS_DIR / "memory_comparison.json"
MARKDOWN = RESULTS_DIR / "memory_comparison_ci.md"
JSON_OUT = RESULTS_DIR / "memory_comparison_ci.json"

#: Deterministic so the report is reproducible byte for byte.
SEED = 20261119
RESAMPLES = 10000
BASELINE_ADAPTER = "agent-memory"

#: metric key in the committed per-query outcome -> display label
METRICS = (
    ("hit_at", "1", "Hit@1"),
    ("recall_at", "5", "Recall@5"),
    ("mrr_at_10", None, "MRR@10"),
    ("ndcg_at_10", None, "nDCG@10"),
)


def _value(outcome: dict[str, Any], field: str, cutoff: str | None) -> float:
    """Read one per-query metric out of a committed query outcome."""
    raw = outcome[field]
    if cutoff is not None:
        return float(raw[cutoff])
    return float(raw)


def _percentile(ordered: list[float], fraction: float) -> float:
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return ordered[index]


def _interval(samples: list[float]) -> tuple[float, float]:
    ordered = sorted(samples)
    return _percentile(ordered, 0.025), _percentile(ordered, 0.975)


def _resample_indices(rng: random.Random, n: int) -> list[int]:
    return [rng.randrange(n) for _ in range(n)]


def analyse(data: dict[str, Any]) -> dict[str, Any]:
    """Return per-engine intervals and paired differences against the baseline."""
    answerable: dict[str, list[dict[str, Any]]] = {}
    for entry in data["retrieval"]:
        answerable[entry["adapter"]] = [q for q in entry["queries"] if q.get("answerable")]

    n = len(next(iter(answerable.values())))
    if any(len(rows) != n for rows in answerable.values()):
        raise SystemExit("adapters were measured on different query sets; pairing is invalid")

    # One shared set of resample index vectors keeps every engine and every
    # difference paired on the same bootstrap draws.
    rng = random.Random(SEED)
    draws = [_resample_indices(rng, n) for _ in range(RESAMPLES)]

    engines: dict[str, Any] = {}
    for adapter, rows in answerable.items():
        per_metric: dict[str, Any] = {}
        for field, cutoff, label in METRICS:
            values = [_value(row, field, cutoff) for row in rows]
            mean = sum(values) / n
            samples = [sum(values[i] for i in draw) / n for draw in draws]
            low, high = _interval(samples)
            per_metric[label] = {"mean": mean, "ci95": [low, high]}
        engines[adapter] = {"n": n, "metrics": per_metric}

    baseline_rows = answerable[BASELINE_ADAPTER]
    differences: dict[str, Any] = {}
    for adapter, rows in answerable.items():
        if adapter == BASELINE_ADAPTER:
            continue
        per_metric = {}
        for field, cutoff, label in METRICS:
            ours = [_value(row, field, cutoff) for row in baseline_rows]
            theirs = [_value(row, field, cutoff) for row in rows]
            deltas = [a - b for a, b in zip(ours, theirs, strict=True)]
            mean = sum(deltas) / n
            samples = [sum(deltas[i] for i in draw) / n for draw in draws]
            low, high = _interval(samples)
            per_metric[label] = {
                "delta": mean,
                "ci95": [low, high],
                "excludes_zero": low > 0.0 or high < 0.0,
            }
        differences[adapter] = {"n": n, "metrics": per_metric}

    return {
        "source": str(SOURCE.name),
        "generated_from": data.get("generated_at"),
        "fixture_sha256": data["fixture"]["sha256"],
        "seed": SEED,
        "resamples": RESAMPLES,
        "answerable_queries": n,
        "baseline_adapter": BASELINE_ADAPTER,
        "engines": engines,
        "paired_differences_vs_baseline": differences,
    }


def _fmt(mean: float, interval: list[float]) -> str:
    return f"{mean:.3f} [{interval[0]:.3f}, {interval[1]:.3f}]"


def render_markdown(report: dict[str, Any], data: dict[str, Any]) -> str:
    names = {e["adapter"]: e["project"] for e in data["retrieval"]}
    lines = [
        "# Head-to-head confidence intervals",
        "",
        f"- Source: `benchmarks/results/{report['source']}` "
        f"(run generated {report['generated_from']}, fixture sha256 "
        f"`{report['fixture_sha256']}`)",
        "- Method: bootstrap over the per-query outcomes of the "
        f"{report['answerable_queries']} answerable queries, {report['resamples']} resamples, "
        f"seed `{report['seed']}`, 95% percentile interval",
        "- One query is worth "
        f"{1 / report['answerable_queries']:.3f} on every macro average, so read the interval, "
        "not the point estimate",
        "- Produced by `benchmarks/bootstrap_ci.py`; no engine is re-run",
        "",
        "## Per-engine 95% intervals",
        "",
        "| Engine | Mode | Hit@1 | Recall@5 | MRR@10 | nDCG@10 |",
        "|---|---|---|---|---|---|",
    ]
    modes = {e["adapter"]: e["mode"] for e in data["retrieval"]}
    for adapter, block in report["engines"].items():
        cells = [
            _fmt(block["metrics"][label]["mean"], block["metrics"][label]["ci95"])
            for _, _, label in METRICS
        ]
        lines.append(
            f"| {names.get(adapter, adapter)} | {modes.get(adapter, '')} | "
            + " | ".join(cells)
            + " |"
        )

    lines += [
        "",
        "## Paired difference against this repository",
        "",
        "Positive means this repository scores higher. The interval is over the *paired* "
        'difference, so it answers "is the gap bigger than sampling noise on these queries?"',
        "",
        "| Engine | Hit@1 | Recall@5 | MRR@10 | nDCG@10 |",
        "|---|---|---|---|---|",
    ]
    for adapter, block in report["paired_differences_vs_baseline"].items():
        cells = []
        for _, _, label in METRICS:
            metric = block["metrics"][label]
            mark = "" if metric["excludes_zero"] else " (spans 0)"
            cells.append(
                f"{metric['delta']:+.3f} [{metric['ci95'][0]:+.3f}, {metric['ci95'][1]:+.3f}]{mark}"
            )
        lines.append(f"| {names.get(adapter, adapter)} | " + " | ".join(cells) + " |")

    lines += [
        "",
        "An interval that spans 0 means the gap on this corpus is inside sampling noise: "
        "it is not evidence that either engine retrieves better.",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    data = json.loads(SOURCE.read_text(encoding="utf-8"))
    report = analyse(data)
    JSON_OUT.write_text(json.dumps(report, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    MARKDOWN.write_text(render_markdown(report, data), encoding="utf-8")
    print(render_markdown(report, data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
