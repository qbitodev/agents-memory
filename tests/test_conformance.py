"""Behavioural tests for the cross-project conformance suite.

These tests assert what a user of the suite observes: the native engine's
answers to the shared cases, the runner's status classification, the worker's
refusal to run a peer against the wrong package, and the CLI's exit codes.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from conformance.adapters import create_adapter
from conformance.adapters.agent_memory import AgentMemoryAdapter
from conformance.catalog import CATALOG, EXECUTABLE_ADAPTERS
from conformance.executors import CaseOutcome, EngineExecutor
from conformance.protocol import AdapterUnavailableError, CaseResult
from conformance.retrieval import (
    FixtureError,
    RetrievalContractError,
    load_fixture,
    run_retrieval,
)
from conformance.runner import run_case_set
from conformance.spec import CASES, select_cases
from conformance.worker import _verify_origin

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


def test_native_add_search_and_delete(native: AgentMemoryAdapter) -> None:
    memory_id = native.add("The quokka service reconciles invoices nightly.")
    assert memory_id
    hits = native.search("quokka")
    assert any("quokka" in hit.text for hit in hits)

    assert native.delete(memory_id) is True
    assert not any("quokka" in hit.text for hit in native.search("quokka"))


def test_native_search_ignores_case(native: AgentMemoryAdapter) -> None:
    native.add("The axolotl subsystem keeps its own rollout schedule.")
    hits = native.search("AXOLOTL")
    assert any("axolotl" in hit.text for hit in hits)


def test_native_relevant_record_outranks_distractors(native: AgentMemoryAdapter) -> None:
    native.add("The billing service reconciles invoices nightly at 02:00 UTC.")
    native.add("The bakery sourdough starter is refreshed every Sunday morning.")
    native.add("The orange bicycle leans against the wooden fence downtown.")
    hits = native.search("billing service invoice reconciliation", limit=3)
    assert hits
    assert "billing" in hits[0].text


def test_native_limit_bounds_results(native: AgentMemoryAdapter) -> None:
    for index in range(6):
        native.add(f"Deployment note {index} about the widget pipeline rollout.")
    assert len(native.search("widget pipeline rollout", limit=2)) <= 2


def test_native_reviewed_update_hides_new_content_until_approval(
    native: AgentMemoryAdapter,
) -> None:
    memory_id = native.add("The wombat lane handles overflow traffic.")
    assert native.update(memory_id, "The numbat lane handles overflow traffic.") is True
    assert native.pending_updates() >= 1

    before = native.search("numbat")
    assert not any("numbat" in hit.text for hit in before)
    previous = native.search("wombat")
    assert any("wombat" in hit.text for hit in previous)

    assert native.approve_updates() >= 1

    after = native.search("numbat")
    assert any("numbat" in hit.text for hit in after)
    stale = native.search("wombat")
    assert not any("wombat" in hit.text for hit in stale)


def test_native_disclosure_compact_is_strictly_shorter(native: AgentMemoryAdapter) -> None:
    body = "\n".join(f"step {index}: rebuild the markhor shard index" for index in range(40))
    native.add(f"markhor runbook\n{body}")
    compact = native.search("markhor", limit=1, tier="compact")
    full = native.search("markhor", limit=1, tier="full")
    assert compact and full
    assert len(compact[0].text) < len(full[0].text)
    assert "step 5" in full[0].text
    assert "step 5" not in compact[0].text


def test_native_namespace_maps_to_physical_scopes(native: AgentMemoryAdapter) -> None:
    native.add("The pangolin cache belongs to the alpha namespace.", namespace="alpha")
    native.add("The pangolin cache belongs to the beta namespace.", namespace="beta")
    hits = native.search("pangolin cache", namespace="alpha")
    assert hits
    assert all("alpha" in hit.text for hit in hits)


def test_native_metadata_filter_narrows(native: AgentMemoryAdapter) -> None:
    native.add("The mongoose worker runs with priority high.", metadata={"priority": "high"})
    native.add("The mongoose worker runs with priority low.", metadata={"priority": "low"})
    hits = native.search("mongoose worker", metadata_filter={"priority": "high"})
    assert hits
    assert all("high" in hit.text for hit in hits)


def test_native_canonical_markdown_is_found_by_id(native: AgentMemoryAdapter) -> None:
    memory_id = native.add("The serval service exposes a read-only admin endpoint.")
    path = native.canonical_path(memory_id)
    assert path is not None
    assert path.is_file()
    assert "serval" in path.read_text(encoding="utf-8")


def test_native_delete_of_unknown_id_is_harmless(native: AgentMemoryAdapter) -> None:
    native.add("The capybara index rebuild runs on Sundays.")
    native.delete("does-not-exist-at-all")
    assert any("capybara" in hit.text for hit in native.search("capybara"))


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


def _worker(*arguments: str) -> dict:
    completed = subprocess.run(
        [sys.executable, "-m", "conformance.worker", *arguments],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return json.loads(completed.stdout)


def test_cross_process_persistence_preserves_id_and_content(tmp_path: Path) -> None:
    root = tmp_path / "persist"
    root.mkdir()
    seed = _worker(
        "--adapter",
        "agent-memory",
        "--root",
        str(root),
        "--case",
        "records_survive_restart",
        "--persistence-phase",
        "seed",
    )
    assert seed["status"] == "passed", seed.get("detail")

    verify = _worker(
        "--adapter",
        "agent-memory",
        "--root",
        str(root),
        "--case",
        "records_survive_restart",
        "--persistence-phase",
        "verify",
    )
    assert verify["status"] == "passed", verify.get("detail")
    assert "recovered" in verify["detail"]


def test_peer_adapter_is_rejected_in_this_repositorys_interpreter(tmp_path: Path) -> None:
    """A peer adapter must never fall back to this repository's package."""
    result = _worker("--adapter", "tigerless-agent-memory", "--root", str(tmp_path), "--describe")
    assert result["status"] == "unavailable"
    assert result["detail"]


def test_verify_origin_rejects_a_peer_pointing_at_local_source(tmp_path: Path) -> None:
    local_source = str((REPO_ROOT / "src" / "agent_memory" / "__init__.py").resolve())
    with pytest.raises(AdapterUnavailableError):
        _verify_origin(
            origin=local_source,
            expect_local_source=False,
            distribution="agent-memory-core",
            direct_url="",
            repos_root=tmp_path,
            expected_subdir="agent-memory/packages/core",
        )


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


def test_worker_reports_a_teardown_error_as_a_failure(tmp_path: Path, monkeypatch) -> None:
    from conformance import worker
    from conformance.adapters import agent_memory as native_module

    def boom(self) -> None:  # type: ignore[no-untyped-def]
        raise RuntimeError("teardown exploded")

    monkeypatch.setattr(native_module.AgentMemoryAdapter, "teardown", boom)
    payload = worker.execute(
        [
            "--adapter",
            "agent-memory",
            "--root",
            str(tmp_path),
            "--case",
            "added_record_is_retrievable",
        ]
    )
    assert payload["status"] == "failed"
    assert "teardown failed" in payload["detail"]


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


def test_a_missing_interpreter_is_unavailable(tmp_path: Path) -> None:
    from conformance.subprocess_runner import run_worker

    result = run_worker(
        str(tmp_path / "no-such-python"),
        ["--adapter", "agent-memory", "--root", str(tmp_path), "--describe"],
    )
    assert result.status == "unavailable"


def test_runner_reports_a_missing_capability_as_unsupported() -> None:
    result = run_case_set(_StubExecutor("ok"), select_cases(["reviewed_update_requires_approval"]))
    assert result.results[0].status == "unsupported"
    assert result.status == "unsupported"
    assert result.passed == 0


def test_runner_never_aggregates_zero_executed_cases_to_passed() -> None:
    result = run_case_set(_StubExecutor("ok"), select_cases(["reviewed_update_requires_approval"]))
    assert result.status != "passed"


# ---------------------------------------------------------------------------
# Retrieval contract
# ---------------------------------------------------------------------------


class _UnknownIdAdapter:
    name = "unknown-id"
    project = "Unknown id engine"

    def capabilities(self) -> frozenset[str]:
        return frozenset({"add", "search"})

    def setup(self, *, reset: bool = True) -> None:
        return None

    def teardown(self) -> None:
        return None

    def flush(self) -> None:
        return None

    def add(self, content: str, *, namespace=None, metadata=None) -> str:
        return f"id-{content[:4]}"

    def search(
        self, query: str, limit: int = 5, *, namespace=None, metadata_filter=None, tier=None
    ):
        from conformance.protocol import Hit

        return [Hit(id="never-added", text=query)]


def test_unknown_returned_id_is_a_contract_error() -> None:
    fixture = load_fixture(FIXTURE_PATH)
    with pytest.raises(RetrievalContractError):
        run_retrieval(_UnknownIdAdapter(), fixture, top_k=1, warm_passes=0)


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


def test_malformed_fixture_is_rejected(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(FixtureError):
        load_fixture(broken)


def test_fixture_with_unknown_gold_id_is_rejected(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "records": [{"id": "a", "content": "text"}],
                "queries": [
                    {
                        "id": "q",
                        "category": "lexical",
                        "query": "text",
                        "relevant_ids": ["missing"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(FixtureError):
        load_fixture(broken)


def test_fixture_missing_a_category_is_rejected(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "records": [{"id": "a", "content": "text"}],
                "queries": [
                    {"id": "q", "category": "lexical", "query": "text", "relevant_ids": ["a"]}
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(FixtureError):
        load_fixture(broken)


# ---------------------------------------------------------------------------
# Registry and catalog
# ---------------------------------------------------------------------------


def test_registry_only_contains_real_adapters() -> None:
    from conformance.adapters import adapter_names

    assert set(adapter_names()) == set(EXECUTABLE_ADAPTERS)


def test_catalog_covers_every_project() -> None:
    assert len(CATALOG) == 12
    keys = {entry.key for entry in CATALOG}
    assert {"agent-memory", "tigerless-agent-memory", "semantica", "xerj"} <= keys
    for entry in CATALOG:
        if entry.tier == "not_benchmarked_in_this_tier":
            assert entry.reason, f"{entry.key} has no reason for not being benchmarked"


def test_unknown_adapter_name_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(AdapterUnavailableError):
        create_adapter("does-not-exist", tmp_path)


# ---------------------------------------------------------------------------
# Command line behaviour
# ---------------------------------------------------------------------------


def test_cli_rejects_an_unknown_adapter(capsys) -> None:
    from conformance.__main__ import main

    assert main(["--adapter", "not-an-engine"]) == 2


def test_cli_rejects_all_together_with_adapter(capsys) -> None:
    from conformance.__main__ import main

    assert main(["--all", "--adapter", "agent-memory"]) == 2


def test_cli_rejects_an_unknown_case(capsys) -> None:
    from conformance.__main__ import main

    assert main(["--case", "no_such_case"]) == 2


def test_cli_rejects_a_case_with_the_retrieval_suite(capsys) -> None:
    from conformance.__main__ import main

    assert main(["--suite", "retrieval", "--case", "added_record_is_retrievable"]) == 2


def test_cli_rejects_a_malformed_fixture(tmp_path: Path, capsys) -> None:
    from conformance.__main__ import main

    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert main(["--suite", "retrieval", "--fixtures", str(broken)]) == 2


def test_cli_exits_2_when_only_unavailable_peers_are_requested(capsys) -> None:
    from conformance.__main__ import main

    assert main(["--adapter", "tigerless-agent-memory"]) == 2


def test_cli_json_output_is_one_json_value(capsys) -> None:
    from conformance.__main__ import main

    code = main(
        [
            "--adapter",
            "agent-memory",
            "--suite",
            "behavior",
            "--case",
            "added_record_is_retrievable",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["adapters"][0]["adapter"] == "agent-memory"


def test_cli_partial_run_keeps_executed_results_and_exact_reasons(capsys) -> None:
    from conformance.__main__ import main

    code = main(
        [
            "--all",
            "--suite",
            "behavior",
            "--case",
            "added_record_is_retrievable",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    by_adapter = {row["adapter"]: row for row in payload["adapters"]}
    assert by_adapter["agent-memory"]["passed"] == 1
    for name in ("tigerless-agent-memory", "semantica", "xerj"):
        assert by_adapter[name]["status"] == "unavailable"
        assert by_adapter[name]["detail"]
    catalog = {row["key"]: row for row in payload["catalog"]}
    assert catalog["memsearch"]["tier"] == "not_benchmarked_in_this_tier"
    assert catalog["memsearch"]["reason"]


def test_cli_writes_both_report_formats(tmp_path: Path, capsys) -> None:
    from conformance.__main__ import main

    report_path = tmp_path / "reports" / "comparison.json"
    code = main(
        [
            "--adapter",
            "agent-memory",
            "--suite",
            "behavior",
            "--case",
            "added_record_is_retrievable",
            "--json",
            "--report",
            str(report_path),
        ]
    )
    assert code == 0
    capsys.readouterr()
    assert report_path.is_file()
    companion = report_path.with_suffix(".md")
    assert companion.is_file()
    assert json.loads(report_path.read_text(encoding="utf-8"))["adapters"]
    assert "# Memory conformance" in companion.read_text(encoding="utf-8")


def test_cli_retrieval_only_success_exits_zero(capsys) -> None:
    """A retrieval-only run that measured something must not exit 2."""
    from conformance.__main__ import main

    code = main(["--adapter", "agent-memory", "--suite", "retrieval", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["retrieval"]
    assert payload["retrieval"][0]["status"] == "passed"


def test_cli_exits_1_when_retrieval_fails_after_successful_behaviour(capsys, monkeypatch) -> None:
    """A failed retrieval scenario is an executed failure, even when the cases passed."""
    from conformance import __main__ as cli

    def failing_retrieval(executor, fixture_path, **kwargs):  # type: ignore[no-untyped-def]
        return {
            "adapter": executor.name,
            "project": executor.project,
            "status": "failed",
            "detail": "adapter contract error: an id that was never added",
            "summary": {},
            "queries": [],
        }

    monkeypatch.setattr(cli, "measure_retrieval", failing_retrieval)
    code = cli.main(
        [
            "--adapter",
            "agent-memory",
            "--suite",
            "all",
            "--case",
            "added_record_is_retrievable",
            "--json",
        ]
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["adapters"][0]["failed"] == 0
    assert payload["retrieval"][0]["status"] == "failed"


def test_cli_survives_an_unavailable_peer_in_the_retrieval_suite(capsys) -> None:
    """An engine that cannot run must be reported, never crash the run."""
    from conformance.__main__ import main

    code = main(
        [
            "--adapter",
            "semantica",
            "--peer-python",
            f"semantica={sys.executable}",
            "--suite",
            "retrieval",
            "--json",
        ]
    )
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["retrieval"][0]["status"] == "unavailable"
    assert payload["retrieval"][0]["detail"]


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
