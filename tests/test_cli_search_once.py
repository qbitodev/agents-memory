"""Text search reuses its ranked results without changing disclosure output."""

from __future__ import annotations

from unittest.mock import Mock, call

import pytest
from tests.invariants import assert_memory_invariants

from agent_memory import cli
from agent_memory import engine as engine_module
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_PROJECT_DIR", str(tmp_path / "project"))
    monkeypatch.setenv("AGENT_MEMORY_GLOBAL_DIR", str(tmp_path / "global"))
    eng = MemoryEngine(cwd=tmp_path)
    eng.config.project_name = "Search project"
    monkeypatch.setattr(cli, "MemoryEngine", lambda **kwargs: eng)
    yield eng
    for store in eng.active_stores():
        store.close()


@pytest.mark.parametrize("tier", [None, "l0", "l1", "l2"])
@pytest.mark.parametrize("budget", [1, 100, 800])
@pytest.mark.parametrize("empty", [False, True])
def test_text_search_once(engine, monkeypatch, capsys, tier, budget, empty):
    if not empty:
        for index in range(3):
            engine.project_store.upsert_record(
                MemoryRecord(
                    id=f"mem_search_{index}",
                    type="semantic",
                    scope="project",
                    summary=f"Search fact {index}",
                    body="Search details. " * 30,
                    status="verified",
                )
            )
    engine.config.retrieval.auto_recall_budget_tokens = budget
    expected = engine.search_formatted("Search", tier=tier)
    search = Mock(wraps=engine.search)
    analytics = Mock()
    monkeypatch.setattr(engine, "search", search)
    monkeypatch.setattr(engine_module, "record_analytics_event", analytics)
    args = ["search", "Search"] + (["--tier", tier] if tier else [])
    assert cli.main(args) == 0
    captured = capsys.readouterr()
    assert captured.out == expected + "\n"
    assert captured.err == ""
    assert (search.call_count, analytics.call_count) == (1, 1)
    assert analytics.call_args_list == [call("memory.search", {"scope": "all", "type": None})]
    monkeypatch.undo()
    assert_memory_invariants(engine)


@pytest.mark.parametrize("error", [ValueError("invalid search"), RuntimeError("search failed")])
def test_text_search_errors(engine, monkeypatch, capsys, error):
    retrieval = Mock(side_effect=error)
    analytics = Mock()
    monkeypatch.setattr(engine_module, "hybrid_search", retrieval)
    monkeypatch.setattr(engine_module, "record_analytics_event", analytics)
    if isinstance(error, ValueError):
        assert cli.main(["search", "Search"]) == 2
        assert capsys.readouterr().err == '{\n  "error": "invalid search"\n}\n'
    else:
        with pytest.raises(RuntimeError, match="search failed"):
            cli.main(["search", "Search"])
        assert capsys.readouterr().out == ""
    assert retrieval.call_count == 1
    assert analytics.call_count == 1
    monkeypatch.undo()
    assert_memory_invariants(engine)
