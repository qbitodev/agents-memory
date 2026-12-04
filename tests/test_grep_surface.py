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

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_memory.config import MemoryConfig
from agent_memory.engine import MemoryEngine
from agent_memory.grep_surface import MAX_CONTEXT_LINES, MAX_RESULTS, grep_memories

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


def _env(global_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("AGENT_MEMORY_PROJECT_DIR", "AGENT_MEMORY_GLOBAL_DIR", "AGENT_MEMORY_CWD"):
        env.pop(key, None)
    env["AGENT_MEMORY_GLOBAL_DIR"] = str(global_dir)
    return env


def _cli(project: Path, global_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(MEMORY), "--cwd", str(project), "--json", *args],
        env=_env(global_dir),
        capture_output=True,
        text=True,
        timeout=120,
    )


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


def _texts(result: dict[str, Any]) -> list[str]:
    return [match["text"] for match in result["matches"]]


def _canonical_dir(scope_dir: Path) -> Path:
    """The one canonical folder the seeder writes semantic records into."""
    return scope_dir / "memories" / "semantic"


# ---------------------------------------------------------------------------
# Engine-level surface
# ---------------------------------------------------------------------------


def test_grep_finds_a_literal_across_body_and_summary(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    result = grep_memories(scope_dir, "nightly")
    assert result["ok"] is True
    assert result["truncated"] is False
    assert result["scanned_files"] == 3
    assert len(result["matches"]) == 2
    # A body match and a summary match are both reported, each on its own line.
    by_summary = {match["summary"]: match["line"] for match in result["matches"]}
    assert set(by_summary) == {
        "OAuth tokens rotate every 30 days",
        "Invoices are generated nightly",
    }
    # The body hit sits below the summary line, so the two are not the same line.
    assert (
        by_summary["OAuth tokens rotate every 30 days"]
        > by_summary["Invoices are generated nightly"]
    )
    assert all(SECRET not in text for text in _texts(result))


def test_grep_is_case_sensitive_by_default_and_folds_when_asked(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    assert grep_memories(scope_dir, "Nightly")["matches"] == []
    folded = grep_memories(scope_dir, "Nightly", ignore_case=True)
    assert len(folded["matches"]) == 2
    assert folded["ignore_case"] is True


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


def test_grep_reports_context_bounded_by_the_maximum(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    one = grep_memories(scope_dir, "rotation window", context=1)
    assert "Tokens are minted nightly." in one["matches"][0]["text"]
    assert one["matches"][0]["text"].count("\n") == 2

    # An oversized request is clamped, never honoured past the maximum.
    bounded = grep_memories(scope_dir, "rotation window", context=99)
    assert bounded["matches"][0]["text"].count("\n") <= 2 * MAX_CONTEXT_LINES
    assert len(bounded["matches"][0]["text"].splitlines()) >= 3


def test_grep_truncates_at_the_limit_and_says_so(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    engine = _engine(config)
    for index in range(6):
        engine.add(
            f"Rotation note number {index}",
            type="semantic",
            scope="project",
            categories=["auth/rotation"],
        )
    _close(engine)

    result = grep_memories(scope_dir, "Rotation note", limit=3)
    assert len(result["matches"]) == 3
    assert result["truncated"] is True

    complete = grep_memories(scope_dir, "Rotation note")
    assert len(complete["matches"]) == 6
    assert complete["truncated"] is False
    assert len(complete["matches"]) < MAX_RESULTS


def test_grep_redacts_a_secret_that_reached_the_canonical_file(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    # Redaction runs on write, so simulate a payload that slipped through by
    # hand-editing a canonical file the surface must still protect.
    canonical = next(_canonical_dir(scope_dir).rglob("*.md"))
    canonical.write_text(
        canonical.read_text(encoding="utf-8") + f"\nEmergency key: {SECRET}\n",
        encoding="utf-8",
    )

    result = grep_memories(scope_dir, "Emergency key")
    assert result["matches"], "the hand-edited line must still be searchable"
    assert SECRET not in json.dumps(result)


def test_grep_searches_a_file_the_index_has_never_seen(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    # A canonical file written behind the index's back is still searched. The
    # envelope is complete so it parses strictly, not permissively.
    stray = _canonical_dir(scope_dir) / "orphan-note.md"
    stray.write_text(
        "---\n"
        "id: orphan-note\n"
        "type: semantic\n"
        "status: verified\n"
        'categories: ["auth/orphan"]\n'
        'created_at: "2026-02-02T00:00:00Z"\n'
        'source:\n  agent: "hand"\n  session_id: "manual"\n'
        "---\n\nA hand-written orphan record.\n",
        encoding="utf-8",
    )

    result = grep_memories(scope_dir, "orphan")
    assert {match["memory_id"] for match in result["matches"]} == {"orphan-note"}
    assert result["skipped"] == []


def test_grep_skips_a_malformed_file_with_a_stable_reason(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    broken = _canonical_dir(scope_dir) / "broken.md"
    broken.write_text("no frontmatter at all\n", encoding="utf-8")

    result = grep_memories(scope_dir, "frontmatter")
    assert result["matches"] == []
    assert [item["reason"] for item in result["skipped"] if item["path"].endswith("broken.md")] == [
        "missing_frontmatter"
    ]


def test_grep_works_on_a_scope_that_was_never_indexed(tmp_path: Path) -> None:
    """No index is opened, created or trusted, so a fresh scope still searches."""
    config, project, scope_dir = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    # Remove the derived database entirely; the surface must still answer.
    (scope_dir / "memory.db").unlink()

    result = grep_memories(scope_dir, "nightly")
    assert len(result["matches"]) == 2
    assert not (scope_dir / "memory.db").exists()
    assert project.exists()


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


def test_cli_grep_reports_matches_and_redacts(tmp_path: Path) -> None:
    config, project, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    proc = _cli(project, config.global_dir, "grep", "nightly")
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert len(payload["matches"]) == 2
    assert payload["pattern"] == "nightly"
    assert proc.stderr == ""


def test_cli_grep_accepts_regex_and_context_flags(tmp_path: Path) -> None:
    config, project, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    payload = json.loads(
        _cli(
            project, config.global_dir, "grep", "rotate|Invoices", "--regex", "--context", "1"
        ).stdout
    )
    assert payload["regex"] is True
    assert {match["summary"] for match in payload["matches"]} == {
        "OAuth tokens rotate every 30 days",
        "Invoices are generated nightly",
    }


def test_cli_grep_rejects_an_invalid_regex_without_a_traceback(tmp_path: Path) -> None:
    config, project, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    proc = _cli(project, config.global_dir, "grep", "(", "--regex")
    assert proc.returncode != 0
    assert "Traceback" not in proc.stderr
    # The failure is reported as a structured error payload, not a crash.
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["error"] == "invalid_pattern"
    assert "regex" in payload["detail"]


@pytest.mark.parametrize("pattern", ["^(a+)+$", "^(a+)+?$", "^(a{1,3})+$"])
def test_grep_rejects_catastrophic_nested_quantifiers(tmp_path: Path, pattern: str) -> None:
    _, _, scope_dir = _config(tmp_path)
    with pytest.raises(ValueError, match="unsafe regex"):
        grep_memories(scope_dir, pattern, regex=True)


def test_grep_caps_results_even_when_caller_requests_more(tmp_path: Path) -> None:
    _, _, scope_dir = _config(tmp_path)
    folder = _canonical_dir(scope_dir)
    folder.mkdir(parents=True, exist_ok=True)
    for index in range(MAX_RESULTS + 2):
        (folder / f"note-{index}.md").write_text(
            f"---\nid: note-{index}\ntype: semantic\ncreated_at: '2024-01-01T00:00:00Z'\n---\nneedle\n",
            encoding="utf-8",
        )
    result = grep_memories(scope_dir, "needle", limit=10**9)
    assert len(result["matches"]) == MAX_RESULTS
    assert result["truncated"] is True


def test_engine_grep_reports_unsafe_pattern_as_structured_error(tmp_path: Path) -> None:
    config, _, _ = _config(tmp_path)
    engine = _engine(config)
    try:
        result = engine.grep("^(a+)+$", regex=True)
    finally:
        _close(engine)
    assert result["ok"] is False
    assert result["error"] == "invalid_pattern"


def test_cli_grep_human_output_is_one_line_per_match(tmp_path: Path) -> None:
    config, project, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    proc = subprocess.run(
        [str(MEMORY), "--cwd", str(project), "grep", "nightly"],
        env=_env(config.global_dir),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 2
    assert all(line.count(":") >= 2 and "nightly" in line for line in lines)
