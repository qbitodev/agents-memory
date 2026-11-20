"""Argument validation for the skill reconciliation benchmark."""

from __future__ import annotations

import sys
from unittest.mock import patch

import pytest
from benchmarks import bench_skill_reconcile


@pytest.mark.parametrize("size", ["0", "-1"])
def test_non_positive_benchmark_size_is_rejected(
    size: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch.object(sys, "argv", ["bench_skill_reconcile", "--size", size]):
        with patch.object(bench_skill_reconcile, "measure") as measure:
            with patch.object(bench_skill_reconcile.subprocess, "run") as run:
                with pytest.raises(SystemExit) as error:
                    bench_skill_reconcile.main()
                assert error.value.code == 2
                measure.assert_not_called()
                run.assert_not_called()
    assert "--size must be positive" in capsys.readouterr().err


def test_positive_benchmark_size_runs_selected_workload(capsys: pytest.CaptureFixture[str]) -> None:
    with patch.object(sys, "argv", ["bench_skill_reconcile", "--size", "1"]):
        with patch.object(bench_skill_reconcile, "measure", return_value=1.25) as measure:
            bench_skill_reconcile.main()
            measure.assert_called_once_with(1, True, 15)
    assert "1 one-third-skills 1.250 ms" in capsys.readouterr().out


def test_omitted_benchmark_size_runs_default_workloads() -> None:
    with patch.object(sys, "argv", ["bench_skill_reconcile"]):
        with patch.object(bench_skill_reconcile.subprocess, "run") as run:
            bench_skill_reconcile.main()
            assert run.call_count == 4
            assert [call.args[0][2] for call in run.call_args_list] == [
                "--size=1000",
                "--size=1000",
                "--size=5000",
                "--size=5000",
            ]
