"""Tests for retrieval improvements and external/mode/scale benchmark runners."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from benchmarks.external_benchmarks import (
    main as external_benchmarks_main,
)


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
    rendered = md_path.read_text(encoding="utf-8")
    assert "# Local Fixture & Mode/Scale Benchmark Report" in rendered
    # The fixtures are named after the published evaluations but must never
    # present themselves as those datasets.
    assert "not** those datasets" in rendered
    assert "locomo-shaped-local-fixture" in payload["locomo"]["benchmark"]
    assert "longmemeval-shaped-local-fixture" in payload["longmemeval"]["benchmark"]
