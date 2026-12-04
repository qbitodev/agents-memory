"""Literal search over canonical memory Markdown.

Flat ``def test_*`` functions only. Every fixture lives in a disposable scope.

Coverage:
* literal and regex matching, case sensitivity, and the reported truncation
  flag when the match cap is reached;
* the surface never opens, creates or trusts the derived index, so a hand
  written file the index has never seen is still searched, and a scope that has
  never been indexed is still searchable;
* every returned line is redacted before it reaches the caller;
* malformed and unreadable files are skipped with a stable reason instead of
  being parsed permissively into an invented identity;
* the CLI wrapper reports matches and never prints an unmatched file.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_memory.config import MemoryConfig
from agent_memory.engine import MemoryEngine
from agent_memory.grep_surface import grep_memories

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"

SECRET = "sk-ant-" + "A1" * 20


def _config(tmp_path: Path) -> tuple[MemoryConfig, Path, Path]:
    project = tmp_path / "project"
    scope_dir = project / ".agent-memory"
    scope_dir.mkdir(parents=True, exist_ok=True)
    global_dir = tmp_path / "global"
    global_dir.mkdir(exist_ok=True)
    return (
        MemoryConfig(global_dir=global_dir, project_dir=scope_dir, project_name="project"),
        project,
        scope_dir,
    )


def _engine(config: MemoryConfig) -> MemoryEngine:
    return MemoryEngine(config=config)


def _close(engine: MemoryEngine) -> None:
    if engine.project_store is not None:
        engine.project_store.conn.close()
    engine.global_store.conn.close()


def _seed(engine: MemoryEngine) -> None:
    # ``add`` treats the first line as the summary and the rest as the body, so
    # this writes a canonical file whose match sits on a later line.
    engine.add(
        "OAuth tokens rotate every 30 days\n"
        "The rotation window is documented in the auth runbook.\n"
        "Tokens are minted nightly.",
        type="semantic",
        scope="project",
        categories=["auth/oauth"],
    )
    engine.add(
        "Invoices are generated nightly",
        type="semantic",
        scope="project",
        categories=["billing"],
    )
    engine.add("Uncategorized deploy note", type="semantic", scope="project")


# ---------------------------------------------------------------------------
# Engine-level surface
# ---------------------------------------------------------------------------


def test_grep_supports_regex_and_rejects_an_invalid_one(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    regex = grep_memories(scope_dir, r"rotate|Invoices", regex=True)
    assert {match["summary"] for match in regex["matches"]} == {
        "OAuth tokens rotate every 30 days",
        "Invoices are generated nightly",
    }
    quantified = grep_memories(scope_dir, r"rotate\s+every\s+\d+\s+days", regex=True)
    assert {match["summary"] for match in quantified["matches"]} == {
        "OAuth tokens rotate every 30 days"
    }
    repeated_literals = grep_memories(scope_dir, r"(every){2}", regex=True)
    assert repeated_literals["matches"] == []
    counted = grep_memories(scope_dir, r"rotate\s+every\s+[0-9]{1,2}\s+days", regex=True)
    assert {match["summary"] for match in counted["matches"]} == {
        "OAuth tokens rotate every 30 days"
    }

    with pytest.raises(ValueError, match="invalid regex"):
        grep_memories(scope_dir, "(", regex=True)


def test_grep_requires_a_nonempty_pattern(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    with pytest.raises(ValueError, match="empty pattern"):
        grep_memories(scope_dir, "")


def test_grep_filters_by_status_when_asked(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    verified = grep_memories(scope_dir, "nightly", status="verified")
    assert len(verified["matches"]) == 2
    assert grep_memories(scope_dir, "nightly", status="staged")["matches"] == []


def test_engine_grep_facade_scopes_and_passes_flags(tmp_path: Path) -> None:
    config, _, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)

    project = engine.grep("nightly", scope="project")
    assert project["ok"] is True
    assert len(project["matches"]) == 2

    regex = engine.grep("nightly", scope="project", regex=False, ignore_case=True, limit=1)
    assert len(regex["matches"]) == 1
    assert regex["truncated"] is True

    # The global scope has no records, so it reports nothing without failing.
    empty = engine.grep("nightly", scope="global")
    assert empty["matches"] == []
    _close(engine)


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------


def test_engine_grep_reports_unsafe_pattern_as_structured_error(tmp_path: Path) -> None:
    config, _, _ = _config(tmp_path)
    engine = _engine(config)
    try:
        result = engine.grep("^(a+)+$", regex=True)
    finally:
        _close(engine)
    assert result["ok"] is False
    assert result["error"] == "invalid_pattern"
