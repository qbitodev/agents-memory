"""One definition of the retrieval scorecard targets (flat, class-free).

``agent_memory.eval_harness.DEFAULT_TARGETS`` is the only place the recall,
precision and latency thresholds are written down. These tests fail if a second
copy appears, or if the per-metric verdict stops treating a floor as ``>=`` and
the latency budget as ``<``.
"""

from __future__ import annotations

from agent_memory.eval_harness import DEFAULT_TARGETS, EvalTargets, run_eval


def test_benchmark_script_reuses_the_harness_targets():
    """The benchmark scorecard must not carry its own threshold table."""
    from benchmarks.run_benchmark import TARGETS

    assert TARGETS == DEFAULT_TARGETS.as_dict()


def test_targets_verdict_is_per_metric_with_strict_latency_ceiling():
    passing = {
        "recall_at_5_semantic": 0.85,
        "recall_at_5_episodic": 0.75,
        "recall_at_5_procedural": 0.80,
        "precision_at_5": 0.70,
        "p95_latency_ms": 74.9,
    }
    assert DEFAULT_TARGETS.met(passing) == dict.fromkeys(passing, True)
    assert DEFAULT_TARGETS.missed(passing) == []

    at_ceiling = dict(passing, p95_latency_ms=75.0)
    assert DEFAULT_TARGETS.missed(at_ceiling) == ["p95_latency_ms"]

    below_floor = dict(passing, recall_at_5_episodic=0.74, precision_at_5=0.69)
    assert DEFAULT_TARGETS.missed(below_floor) == ["recall_at_5_episodic", "precision_at_5"]


def test_targets_treat_a_missing_metric_as_missed():
    assert DEFAULT_TARGETS.missed({"recall_at_5_semantic": 1.0}) == [
        "recall_at_5_episodic",
        "recall_at_5_procedural",
        "precision_at_5",
        "p95_latency_ms",
    ]


def test_targets_describe_comparators_for_the_scorecard():
    assert DEFAULT_TARGETS.describe("recall_at_5_semantic") == ">= 0.85"
    assert DEFAULT_TARGETS.describe("p95_latency_ms") == "< 75"


def test_custom_targets_change_the_verdict():
    relaxed = EvalTargets(p95_latency_ms=10_000.0)
    metrics = {
        "recall_at_5_semantic": 0.9,
        "recall_at_5_episodic": 0.9,
        "recall_at_5_procedural": 0.9,
        "precision_at_5": 0.9,
        "p95_latency_ms": 900.0,
    }
    assert DEFAULT_TARGETS.missed(metrics) == ["p95_latency_ms"]
    assert relaxed.missed(metrics) == []


def test_run_eval_exposes_the_verdict_it_computed():
    """``passed`` is exactly "no missed target", and both lists are per metric."""
    result = run_eval()
    assert set(result["targets_met"]) == set(DEFAULT_TARGETS.as_dict())
    assert result["passed"] == (not result["missed_targets"])
    assert result["missed_targets"] == [key for key, ok in result["targets_met"].items() if not ok]
