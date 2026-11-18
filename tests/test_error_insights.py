"""Tests for scripts/error_insights.py (Error to Insight pipeline).

Flat ``def test_*`` functions only. Each test writes a synthetic redacted
JSONL log to ``tmp_path`` and drives ``main()`` directly, so no ``gh`` call or
network access ever happens.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(SCRIPTS_DIR))

import error_insights  # noqa: E402


def _record(
    *,
    error_type: str = "OperationalError",
    operation: str = "search",
    message: str = "no such table: memories_fts",
    stacktrace: str = 'Traceback (most recent call last):\n  File "/repo/src/agent_memory/store.py", line 120, in hybrid_search\nOperationalError: boom',
    trace_id: str = "trace-1",
    timestamp: str = "2025-01-01T00:00:00+00:00",
) -> dict:
    return {
        "timestamp": timestamp,
        "trace_id": trace_id,
        "span_id": "span-1",
        "operation": operation,
        "error_type": error_type,
        "error_message": message,
        "stacktrace": stacktrace,
        "breadcrumbs": [],
        "attributes": {},
    }


def _write_log(tmp_path: Path, records: list[dict], extra_lines: list[str] | None = None) -> Path:
    log_path = tmp_path / "errors.jsonl"
    lines = [json.dumps(record) for record in records]
    lines += extra_lines or []
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return log_path


def test_fingerprint_uses_type_operation_and_top_frame() -> None:
    record = _record()
    key = error_insights.fingerprint(record)
    assert key == "OperationalError|search|store.py:hybrid_search"


def test_fingerprint_normalizes_path_in_top_frame() -> None:
    first = _record(stacktrace='File "/repo/src/agent_memory/store.py", line 5, in load\nBoom')
    second = _record(
        stacktrace='File "/other/checkout/src/agent_memory/store.py", line 9, in load\nBoom'
    )
    assert error_insights.fingerprint(first) == error_insights.fingerprint(second)


def test_top_frame_without_frames_is_stable() -> None:
    assert error_insights.top_frame("") == "unknown-frame"
    assert error_insights.top_frame("OperationalError: boom") == "unknown-frame"


def test_parse_log_skips_corrupt_lines(tmp_path: Path) -> None:
    log_path = _write_log(
        tmp_path,
        [_record(trace_id="trace-ok")],
        extra_lines=["{not json", "[]", "   "],
    )
    records, corrupt = error_insights.parse_log(log_path)
    assert len(records) == 1
    assert records[0]["trace_id"] == "trace-ok"
    assert corrupt == 2


def test_group_records_counts_and_ranks_by_count_then_recency(tmp_path: Path) -> None:
    shared_frame = (
        'Traceback (most recent call last):\n  File "/repo/src/agent_memory/store.py", '
        "line 120, in hybrid_search\nOperationalError: boom"
    )
    records = [
        _record(trace_id="t1", timestamp="2025-01-01T00:00:00+00:00", stacktrace=shared_frame),
        _record(trace_id="t2", timestamp="2025-01-03T00:00:00+00:00", stacktrace=shared_frame),
        _record(
            trace_id="t3",
            timestamp="2025-01-02T00:00:00+00:00",
            operation="sync",
            message="database is locked",
            stacktrace='File "/repo/src/agent_memory/store.py", line 88, in sync\nBoom',
        ),
    ]
    log_path = _write_log(tmp_path, records)
    records, corrupt = error_insights.parse_log(log_path)
    assert corrupt == 0
    groups = error_insights.group_records(records)
    assert len(groups) == 2
    assert groups[0].count == 2
    assert groups[0].first_seen == "2025-01-01T00:00:00+00:00"
    assert groups[0].last_seen == "2025-01-03T00:00:00+00:00"
    assert groups[0].trace_ids == ["t1", "t2"]
    assert groups[1].count == 1
    # Same count would fall back to last_seen; here counts differ so order is by count.
    assert groups[0].count >= groups[1].count


def test_recommend_action_maps_known_signals_to_runbooks() -> None:
    assert error_insights.recommend_action("OperationalError", "search", "fts5 missing") is (
        error_insights.ACTION_FTS_DRIFT
    )
    assert error_insights.recommend_action("TimeoutError", "eval", "p95 latency") is (
        error_insights.ACTION_LATENCY
    )
    assert error_insights.recommend_action("ValueError", "review", "staging backlog") is (
        error_insights.ACTION_STAGING
    )
    assert error_insights.recommend_action("ValueError", "store", "api_key leaked") is (
        error_insights.ACTION_SECRET
    )
    assert error_insights.recommend_action("ValueError", "weird", "something else") is (
        error_insights.ACTION_GENERIC
    )


def test_report_contains_summary_table_and_issue_drafts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = [
        _record(trace_id="t1", timestamp="2025-01-01T00:00:00+00:00"),
        _record(trace_id="t2", timestamp="2025-01-02T00:00:00+00:00"),
    ]
    log_path = _write_log(tmp_path, records)
    exit_code = error_insights.main(["--log-path", str(log_path)])
    captured = capsys.readouterr()
    assert exit_code == 0
    report = captured.out
    assert "# Error Insights Report" in report
    assert "| # | Count |" in report
    assert "OperationalError" in report
    assert "`store.py:hybrid_search`" in report
    assert "### Suggested issue title" in report
    assert "[error-insight] OperationalError in search (2 occurrences" in report
    assert "docs/RUNBOOKS.md#" in report
    assert "hybrid_search" not in report.split("## Evidence")[1].split("## Recommended")[0]


def test_main_writes_report_to_output_file(tmp_path: Path) -> None:
    log_path = _write_log(tmp_path, [_record()])
    output_path = tmp_path / "insights.md"
    exit_code = error_insights.main(["--log-path", str(log_path), "--output", str(output_path)])
    assert exit_code == 0
    text = output_path.read_text(encoding="utf-8")
    assert "Error Insights Report" in text
    assert "Suggested issue title" in text


def test_main_dry_run_prints_drafts_without_gh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = [
        _record(trace_id="t1", timestamp="2025-01-01T00:00:00+00:00"),
        _record(trace_id="t2", timestamp="2025-01-02T00:00:00+00:00"),
        _record(
            trace_id="t3",
            timestamp="2025-01-03T00:00:00+00:00",
            operation="sync",
            message="database is locked",
            stacktrace='File "/repo/src/agent_memory/store.py", line 88, in sync\nBoom',
        ),
    ]
    log_path = _write_log(tmp_path, records)
    exit_code = error_insights.main(["--log-path", str(log_path), "--dry-run"])
    captured = capsys.readouterr()
    assert exit_code == 0
    out = captured.out
    assert "== DRY RUN issue 1/2 ==" in out
    assert "== DRY RUN issue 2/2 ==" in out
    assert "gh issue create" not in out
    assert "Title: [error-insight] OperationalError in search" in out


def test_main_empty_log_is_friendly_exit_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_path = tmp_path / "empty.jsonl"
    log_path.write_text("", encoding="utf-8")
    exit_code = error_insights.main(["--log-path", str(log_path)])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "No errors captured" in captured.out


def test_main_missing_log_fails_unless_allow_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.jsonl"
    assert error_insights.main(["--log-path", str(missing)]) == 1
    assert error_insights.main(["--log-path", str(missing), "--allow-empty"]) == 0
    assert "nothing to report" in capsys.readouterr().out


def test_main_reads_env_var_log_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = _write_log(tmp_path, [_record()])
    monkeypatch.setenv("AGENT_MEMORY_ERROR_LOG", str(log_path))
    exit_code = error_insights.main([])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Error Insights Report" in captured.out


def test_emitted_text_is_redacted(tmp_path: Path) -> None:
    records = [
        _record(
            message="search failed with token ghp_" + "a" * 20,
        )
    ]
    log_path = _write_log(tmp_path, records)
    output_path = tmp_path / "insights.md"
    error_insights.main(["--log-path", str(log_path), "--output", str(output_path)])
    text = output_path.read_text(encoding="utf-8")
    assert "ghp_" + "a" * 20 not in text
