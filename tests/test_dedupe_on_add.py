"""Exact-duplicate collapse on ``memory add`` / ``memory_add``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.invariants import assert_memory_invariants

from agent_memory import cli, dedupe, mcp_server
from agent_memory.config import MemoryConfig
from agent_memory.engine import MemoryEngine


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eng = MemoryEngine(
        config=MemoryConfig(
            global_dir=tmp_path / "global", project_dir=tmp_path / "project", project_name="t"
        )
    )
    monkeypatch.setattr(cli, "MemoryEngine", lambda **kwargs: eng)
    monkeypatch.setattr(mcp_server, "_engine", lambda: eng)
    yield eng
    assert_memory_invariants(eng)
    for store in eng.active_stores():
        store.close()


def _cli_add(capsys: pytest.CaptureFixture[str], *argv: str) -> dict:
    assert cli.main(["add", *argv]) == 0
    return json.loads(capsys.readouterr().out)


def test_cli_add_reuses_exact_duplicate_ignoring_case_and_whitespace(engine, capsys) -> None:
    first = _cli_add(capsys, "Use uv for installs\nRun uv sync first")
    again = _cli_add(capsys, "  use UV for   installs\n\nRun uv   sync first  ")
    assert first["duplicate"] is False
    assert again == {**first, "duplicate": True}
    assert len(engine.project_store.list_records()) == 1


def test_distinct_type_scope_or_flag_still_write(engine, capsys) -> None:
    base = _cli_add(capsys, "Sign release tags")
    assert _cli_add(capsys, "Sign release tags", "--type", "episodic")["id"] != base["id"]
    assert _cli_add(capsys, "Sign release tags", "--scope", "global")["id"] != base["id"]
    forced = _cli_add(capsys, "Sign release tags", "--allow-duplicate")
    assert forced["id"] != base["id"] and forced["duplicate"] is False


def test_ineligible_records_never_absorb_a_write(engine, capsys) -> None:
    first = _cli_add(capsys, "Pin the CI image digest")
    assert engine.forget(first["id"]) is True
    archived = engine.add("Deprecated deploy flow")
    archived.status = "archived"
    engine.project_store.upsert_record(archived)
    assert _cli_add(capsys, "Pin the CI image digest")["duplicate"] is False
    assert _cli_add(capsys, "Deprecated deploy flow")["duplicate"] is False


def test_mcp_add_collapses_and_allow_duplicate_bypasses(engine) -> None:
    first = json.loads(mcp_server.memory_add("Cache wheels between CI runs"))
    again = json.loads(mcp_server.memory_add("cache wheels between ci runs"))
    forced = json.loads(mcp_server.memory_add("Cache wheels between CI runs", allow_duplicate=True))
    assert again["id"] == first["id"] and again["duplicate"] is True
    assert forced["id"] != first["id"] and forced["duplicate"] is False


def test_ttl_writes_and_temporary_records_never_collapse(engine, capsys) -> None:
    temp = _cli_add(capsys, "Feature freeze this week", "--ttl", "7d")
    assert _cli_add(capsys, "Feature freeze this week")["id"] != temp["id"]
    assert _cli_add(capsys, "Feature freeze this week", "--ttl", "7d")["duplicate"] is False


def test_hand_deleted_file_and_invalidated_predecessor_do_not_absorb(
    engine, capsys, monkeypatch
) -> None:
    first = _cli_add(capsys, "Use Postgres 15")
    (engine.project_store.scope_dir / first["rel_path"]).unlink()
    assert _cli_add(capsys, "Use Postgres 15")["duplicate"] is False

    old = _cli_add(capsys, "Release on Fridays")
    monkeypatch.setattr(dedupe, "_invalidated_ids", lambda store: {old["id"]})
    assert engine.find_duplicate("Release on Fridays") is None


def test_unreadable_markdown_does_not_block_add(engine, capsys) -> None:
    first = _cli_add(capsys, "Keep builds reproducible")
    bad = engine.project_store.scope_dir / "memories" / "semantic" / "broken.md"
    bad.write_bytes(b"---\nid: \xff\xfe\n---\n")
    engine.project_store.sync()
    assert _cli_add(capsys, "Keep builds reproducible")["id"] == first["id"]
    (engine.project_store.scope_dir / first["rel_path"]).unlink()
    assert _cli_add(capsys, "Keep builds reproducible")["duplicate"] is False
    bad.unlink()
    engine.project_store.sync()
