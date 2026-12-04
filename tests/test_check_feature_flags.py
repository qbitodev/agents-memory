"""Tests for the dead feature flag detector (``scripts/check_feature_flags.py``).

Flat ``def test_*`` functions only. The detector imports ``FeatureFlags`` from
the live package, so a synthetic flag injected into ``config.py`` must be
reported as DEAD (it is defined but consumed nowhere), while the shipped
flags keep their verdicts.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

import check_feature_flags as cff  # noqa: E402


def test_synthetic_dead_flag_is_detected(tmp_path: Path, monkeypatch) -> None:
    """A flag defined but consumed nowhere must classify as DEAD."""
    # point the scanner at an empty root so nothing can reference the flag
    monkeypatch.setattr(cff, "SCAN_AREAS", [])
    monkeypatch.setattr(cff, "DOC_FILES", [])
    reports = cff.census(["definitely_not_a_real_flag"])
    assert len(reports) == 1
    assert reports[0].verdict == "DEAD"
    assert reports[0].outside_definition == 0


def test_main_extracts_live_registry_and_reports_no_dead_flags(capsys) -> None:
    exit_code = cff.main([])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "| `hybrid_rrf` |" in captured.out
    assert "DEAD" not in captured.out.replace("DEAD =", "")
