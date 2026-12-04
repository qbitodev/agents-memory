"""Opt-in query-coverage abstention for search (CLI, MCP and engine)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.invariants import assert_memory_invariants

from agent_memory import cli
from agent_memory.abstention import query_coverage
from agent_memory.config import MemoryConfig
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eng = MemoryEngine(
        config=MemoryConfig(
            global_dir=tmp_path / "global", project_dir=tmp_path / "project", project_name="t"
        )
    )
    eng.add("Prefer uv over pip for installing dev dependencies", entities=["tool:uv"])
    eng.add("Release tags are signed with the maintainer GPG key")
    monkeypatch.setattr(cli, "MemoryEngine", lambda **kwargs: eng)
    yield eng
    assert_memory_invariants(eng)
    for store in eng.active_stores():
        store.close()


def test_query_coverage_counts_terms_entities_and_prefixes() -> None:
    record = MemoryRecord(
        id="m", type="semantic", summary="Installing dependencies with uv", entities=["tool:uv"]
    )
    assert query_coverage("install dependency uv", record) == 1.0
    assert query_coverage("capital of France", record) == 0.0
    assert query_coverage("the", record) == 1.0
    assert query_coverage("CI uv", record) < query_coverage("uv", record)
    by_entity = MemoryRecord(id="p", type="semantic", summary="Auth", entities=["path:src/auth.py"])
    assert query_coverage("path:src/auth.py", by_entity) == 1.0


def test_min_coverage_abstains_on_unrelated_queries_and_defaults_unchanged(engine) -> None:
    unrelated = "kubernetes helm rollout strategy"
    assert len(engine.search(unrelated)) == len(engine.search(unrelated, min_coverage=0.0))
    assert engine.search(unrelated, min_coverage=0.5) == []
    hits = engine.search("install dependencies with uv", min_coverage=0.5)
    assert [hit.record.summary for hit in hits] == [
        "Prefer uv over pip for installing dev dependencies"
    ]


def test_min_coverage_looks_past_the_result_limit(engine) -> None:
    for index in range(5):
        engine.add(f"Release checklist step {index} for signed release tags")
    assert engine.search("uv release", limit=1)[0].record.summary.startswith("Release")
    hits = engine.search("uv release", limit=1, min_coverage=0.6)
    assert [hit.record.summary for hit in hits] == [
        "Prefer uv over pip for installing dev dependencies"
    ]


@pytest.mark.parametrize("bad", [-0.1, 1.5])
def test_min_coverage_outside_unit_interval_is_rejected(engine, bad: float) -> None:
    with pytest.raises(ValueError, match="min_coverage"):
        engine.search("uv", min_coverage=bad)


def test_cli_min_coverage_flag(engine, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--json", "search", "capital of France", "--min-coverage", "0.5"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert cli.main(["search", "uv", "--min-coverage", "2"]) == 2
    assert "min_coverage" in capsys.readouterr().err


def test_mcp_min_coverage_reports_abstention(engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_memory import mcp_server

    monkeypatch.setattr(mcp_server, "_engine", lambda: engine)
    assert mcp_server.memory_search("capital of France", min_coverage=0.5) == (
        "No relevant memories found (abstained)."
    )
    assert "uv" in mcp_server.memory_search("install with uv", min_coverage=0.5)
    error = json.loads(mcp_server.memory_search("uv", min_coverage=3))
    assert error["error"] == "invalid_search_input"


def test_min_coverage_keeps_hybrid_search_limit_clamp(engine) -> None:
    assert len(engine.search("uv", limit=0, min_coverage=0.5)) == len(engine.search("uv", limit=0))
