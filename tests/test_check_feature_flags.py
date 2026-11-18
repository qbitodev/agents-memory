"""Tests for the dead feature flag detector (``scripts/check_feature_flags.py``).

Flat ``def test_*`` functions only. The detector imports ``FeatureFlags`` from
the live package, so a synthetic flag injected into ``config.py`` must be
reported as DEAD (it is defined but consumed nowhere), while the shipped
flags keep their verdicts.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

import check_feature_flags as cff  # noqa: E402


def test_feature_flag_names_come_from_dataclass() -> None:
    names = cff.feature_flag_names()
    assert "hybrid_rrf" in names
    assert "strict_redaction" in names
    # the custom dict is not a flag
    assert "custom" not in names
    assert all(isinstance(name, str) and name for name in names)


def test_census_counts_definition_and_documentation_references() -> None:
    reports = {rep.name: rep for rep in cff.census(cff.feature_flag_names())}
    for name in (
        "hybrid_rrf",
        "graph_expansion",
        "auto_consolidate",
        "telemetry_boosting",
        "strict_redaction",
    ):
        assert name in reports, f"missing census entry for {name}"
        assert reports[name].references.get("definition", 0) >= 1
    # documented in .env.example / README
    assert reports["hybrid_rrf"].references.get("docs", 0) >= 1
    # exercised by tests
    assert reports["hybrid_rrf"].references.get("tests", 0) >= 1


def test_synthetic_dead_flag_is_detected(tmp_path: Path, monkeypatch) -> None:
    """A flag defined but consumed nowhere must classify as DEAD."""
    # point the scanner at an empty root so nothing can reference the flag
    monkeypatch.setattr(cff, "SCAN_AREAS", [])
    monkeypatch.setattr(cff, "DOC_FILES", [])
    reports = cff.census(["definitely_not_a_real_flag"])
    assert len(reports) == 1
    assert reports[0].verdict == "DEAD"
    assert reports[0].outside_definition == 0


def test_test_only_flag_classifies_as_test_only(tmp_path: Path, monkeypatch) -> None:
    scan_root = tmp_path / "tests"
    scan_root.mkdir()
    (scan_root / "test_something.py").write_text(
        "def test_uses_flag():\n    assert flag_under_test\n", encoding="utf-8"
    )
    monkeypatch.setattr(cff, "SCAN_AREAS", [("tests", scan_root, True)])
    monkeypatch.setattr(cff, "DOC_FILES", [])
    reports = cff.census(["flag_under_test"])
    assert reports[0].verdict == "TEST-ONLY"


def test_runtime_reference_classifies_as_alive(tmp_path: Path, monkeypatch) -> None:
    scan_root = tmp_path / "src"
    scan_root.mkdir()
    (scan_root / "engine.py").write_text(
        "def run():\n    return flag_under_test\n", encoding="utf-8"
    )
    monkeypatch.setattr(cff, "SCAN_AREAS", [("source", scan_root, True)])
    monkeypatch.setattr(cff, "DOC_FILES", [])
    reports = cff.census(["flag_under_test"])
    assert reports[0].verdict == "ALIVE"


def test_main_reports_census_and_exit_codes(tmp_path: Path, monkeypatch, capsys) -> None:
    """Empty-scan repo => every flag DEAD => exit 1; live repo => exit 0."""
    monkeypatch.setattr(cff, "SCAN_AREAS", [])
    monkeypatch.setattr(cff, "DOC_FILES", [])
    exit_code = cff.main(["--json"])
    assert exit_code == 1  # nothing referenced outside the definition module
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert set(data["flags"][0].keys()) == {"name", "references", "verdict"}
    assert data["dead_flags"], "empty scan must report dead flags"


def test_main_extracts_live_registry_and_reports_no_dead_flags(capsys) -> None:
    exit_code = cff.main([])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "| `hybrid_rrf` |" in captured.out
    assert "DEAD" not in captured.out.replace("DEAD =", "")
