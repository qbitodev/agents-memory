"""Tests for scripts/error_insights.py (Error to Insight pipeline).

Flat ``def test_*`` functions only. Each test writes a synthetic redacted
JSONL log to ``tmp_path`` and drives ``main()`` directly, so no ``gh`` call or
network access ever happens.
"""

from __future__ import annotations

import json
from pathlib import Path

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
