"""Behavioural tests for the cross-project conformance suite.

These tests assert what a user of the suite observes: the native engine's
answers to the shared cases, the runner's status classification, the worker's
refusal to run a peer against the wrong package, and the CLI's exit codes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from conformance.adapters.agent_memory import AgentMemoryAdapter
from conformance.executors import CaseOutcome, EngineExecutor
from conformance.protocol import CaseResult
from conformance.retrieval import (
    load_fixture,
)
from conformance.runner import run_case_set
from conformance.spec import CASES, select_cases

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = REPO_ROOT / "benchmarks" / "fixtures" / "memory_comparison.json"


# ---------------------------------------------------------------------------
# Native engine behaviour
# ---------------------------------------------------------------------------


@pytest.fixture()
def native(tmp_path: Path) -> AgentMemoryAdapter:
    adapter = AgentMemoryAdapter(tmp_path / "root")
    adapter.setup(reset=True)
    yield adapter
    adapter.teardown()


def test_native_metadata_filter_narrows(native: AgentMemoryAdapter) -> None:
    native.add("The mongoose worker runs with priority high.", metadata={"priority": "high"})
    native.add("The mongoose worker runs with priority low.", metadata={"priority": "low"})
    hits = native.search("mongoose worker", metadata_filter={"priority": "high"})
    assert hits
    assert all("high" in hit.text for hit in hits)


def test_native_core_cases_all_pass(native: AgentMemoryAdapter) -> None:
    core = [case for case in CASES if case.group == "core"]
    for case in core:
        adapter = AgentMemoryAdapter(native.root / f"case-{case.name}")
        adapter.setup(reset=True)
        try:
            case.body(adapter)
        finally:
            adapter.teardown()


# ---------------------------------------------------------------------------
# Cross-process persistence
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Runner classification
# ---------------------------------------------------------------------------


class _StubExecutor(EngineExecutor):
    """A deliberately broken engine used to pin the runner's classification."""

    name = "stub"
    project = "Stub"

    def __init__(self, behaviour: str) -> None:
        self.behaviour = behaviour
        self._capabilities = frozenset({"add", "search", "delete", "update", "persist"})

    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    def run_case(self, case, root):  # type: ignore[no-untyped-def]
        if self.behaviour == "crash":
            raise RuntimeError("the engine crashed")
        return CaseOutcome(status="passed", detail="")


def test_runner_marks_a_crashed_engine_as_failed() -> None:
    result = run_case_set(_StubExecutor("crash"), select_cases(["added_record_is_retrievable"]))
    assert result.status == "failed"
    assert result.failed == 1
    assert result.passed == 0


def test_a_timed_out_worker_is_never_a_pass(tmp_path: Path) -> None:
    from conformance.subprocess_runner import run_worker

    result = run_worker(
        sys.executable,
        [
            "--adapter",
            "agent-memory",
            "--root",
            str(tmp_path),
            "--case",
            "added_record_is_retrievable",
        ],
        timeout=0.001,
    )
    assert result.status == "failed"
    assert "timed out" in result.detail


def test_runner_never_aggregates_zero_executed_cases_to_passed() -> None:
    result = run_case_set(_StubExecutor("ok"), select_cases(["reviewed_update_requires_approval"]))
    assert result.status != "passed"


# ---------------------------------------------------------------------------
# Retrieval contract
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Fixture validation
# ---------------------------------------------------------------------------


def test_shipped_fixture_is_valid() -> None:
    fixture = load_fixture(FIXTURE_PATH)
    assert len(fixture.records) == 40
    assert len(fixture.queries) == 24
    categories: dict[str, int] = {}
    for query in fixture.queries:
        categories[query.category] = categories.get(query.category, 0) + 1
    assert categories == {
        "lexical": 8,
        "paraphrase": 8,
        "multi_evidence": 4,
        "unanswerable": 4,
    }


# ---------------------------------------------------------------------------
# Registry and catalog
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Command line behaviour
# ---------------------------------------------------------------------------


def test_cli_retrieval_only_success_exits_zero(capsys) -> None:
    """A retrieval-only run that measured something must not exit 2."""
    from conformance.__main__ import main

    code = main(["--adapter", "agent-memory", "--suite", "retrieval", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["retrieval"]
    assert payload["retrieval"][0]["status"] == "passed"


def test_exit_code_counts_both_suites() -> None:
    from conformance.__main__ import EXIT_FAILURES, EXIT_OK, EXIT_USAGE, exit_code_for
    from conformance.protocol import AdapterResult

    passed_case = AdapterResult(
        adapter="x",
        project="X",
        status="passed",
        results=(CaseResult(adapter="x", case="c", status="passed"),),
    )
    unavailable_case = AdapterResult(
        adapter="y", project="Y", status="unavailable", detail="no runtime"
    )

    assert exit_code_for([passed_case], [{"status": "passed"}]) == EXIT_OK
    assert exit_code_for([], [{"status": "passed"}]) == EXIT_OK
    assert exit_code_for([passed_case], [{"status": "failed"}]) == EXIT_FAILURES
    assert exit_code_for([], [{"status": "failed"}]) == EXIT_FAILURES
    assert exit_code_for([], [{"status": "unavailable"}]) == EXIT_USAGE
    assert exit_code_for([unavailable_case], [{"status": "unavailable"}]) == EXIT_USAGE
    assert exit_code_for([passed_case], [{"status": "unavailable"}]) == EXIT_OK


# ---------------------------------------------------------------------------
# Harness-owned server configuration
# ---------------------------------------------------------------------------
def test_xerj_config_survives_a_windows_path(tmp_path: Path) -> None:
    """The harness-written TOML must round-trip a Windows data_dir.

    Regression: the config was written with the path unescaped inside a TOML
    basic string, so a drive-letter path was read as a unicode escape and the
    xerj server refused to start on Windows. POSIX paths never showed it.
    """
    import tomllib

    from conformance.subprocess_runner import XerjServer

    root = tmp_path / "conformance-xerj-test"
    root.mkdir(parents=True)
    server = XerjServer(Path("xerj.exe"), root)
    server.rest_port = 1
    server.grpc_port = 2
    server.es_compat_port = 3
    server._write_config()

    payload = tomllib.loads(server.config_path.read_text(encoding="utf-8"))
    assert payload["server"]["data_dir"] == str(server.data_dir)
    assert payload["server"]["rest_port"] == 1
