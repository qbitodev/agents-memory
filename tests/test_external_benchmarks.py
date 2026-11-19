"""Tests for retrieval improvements and external/mode/scale benchmark runners."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from benchmarks.external_benchmarks import (
    main as external_benchmarks_main,
)
from benchmarks.external_benchmarks import (
    run_locomo_eval,
    run_longmemeval,
    run_mode_and_scale_eval,
)

from agent_memory._store_queries import _fts_stem_prefix, _sanitize_fts5
from agent_memory.retrieval import query_channel_weights


def test_fts_stem_prefix_and_sanitize_deduplicates_and_expands() -> None:
    assert _fts_stem_prefix("rotated") == "rotat"
    assert _fts_stem_prefix("promoting") == "promot"
    assert _fts_stem_prefix("applies") == "appl"
    assert _fts_stem_prefix("tags") == "tag"
    assert _fts_stem_prefix("the") is None

    expr = _sanitize_fts5("Tag tag promoting rotated API!")
    assert expr.count('"Tag"') + expr.count('"tag"') == 2  # exact + stem prefix, deduped
    assert '"promot"*' in expr
    assert '"rotat"*' in expr
    assert '"API"' in expr


def test_query_channel_weights_short_vs_long_and_no_vectors() -> None:
    assert query_channel_weights(1, has_vectors=False) == (1.0, 0.0)
    assert query_channel_weights(5, has_vectors=False) == (1.0, 0.0)

    short_lex, short_vec = query_channel_weights(2, has_vectors=True)
    long_lex, long_vec = query_channel_weights(5, has_vectors=True)
    assert short_lex > short_vec
    assert long_vec > long_lex


def test_locomo_eval_covers_all_five_categories(tmp_path: Path) -> None:
    result = run_locomo_eval(tmp_root=tmp_path)
    categories = set(result["by_category"].keys())
    assert categories == {"single_hop", "multi_hop", "temporal", "open_domain", "adversarial"}
    summary = result["summary"]
    assert summary["hit_at"]["5"] >= 0.85
    assert summary["recall_at"]["5"] >= 0.75
    assert summary["unanswerable"]["empty_result_rate"] >= 0.5


def test_longmemeval_exercises_temporal_as_of_and_knowledge_updates(tmp_path: Path) -> None:
    result = run_longmemeval(tmp_root=tmp_path)
    categories = set(result["by_category"].keys())
    assert categories == {
        "information_extraction",
        "multi_session_reasoning",
        "temporal_reasoning",
        "knowledge_updates",
        "abstention",
    }
    checks = result["competency_checks"]
    assert checks["temporal_as_of_passed"] is True
    assert checks["amend_update_passed"] is True
    assert checks["supersede_invalidation_passed"] is True
    assert checks["abstention_empty_rate"] == 1.0
    assert result["summary"]["hit_at"]["1"] >= 0.85


def test_mode_and_scale_eval_compares_lexical_and_hybrid(tmp_path: Path) -> None:
    result = run_mode_and_scale_eval(tmp_root=tmp_path, scales=(10, 25))
    modes = {row["mode"]: row for row in result["mode_comparison"]}
    assert set(modes) == {"native-no-vectors", "native-hybrid-hash"}
    assert modes["native-no-vectors"]["summary"]["hit_at"]["5"] >= 0.90
    assert modes["native-hybrid-hash"]["summary"]["hit_at"]["5"] >= 0.90
    assert [row["records"] for row in result["scale_curve"]] == [10, 25]
    for row in result["scale_curve"]:
        assert row["records_per_sec"] > 0
        assert row["db_bytes"] > 0


def test_external_benchmarks_cli_writes_json_and_markdown_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = tmp_path / "out" / "external.json"
    code = external_benchmarks_main(["--scales", "8", "16", "--report", str(report_path), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert "locomo" in payload and "longmemeval" in payload and "mode_and_scale" in payload
    assert report_path.is_file()
    md_path = report_path.with_suffix(".md")
    assert md_path.is_file()
    assert "# External & Mode/Scale Benchmark Report" in md_path.read_text(encoding="utf-8")
