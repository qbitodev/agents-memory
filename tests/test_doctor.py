"""Read-only vault doctor and conservative derived repair.

Flat ``def test_*`` functions only. The doctor reads canonical Markdown and the
disposable SQLite index without constructing :class:`MemoryEngine`, initializing
a missing scope or synchronizing anything. It reports six deterministic
categories with stable finding codes and a documented 0-100 score. ``--fix``
rebuilds only repairable derived state and then reports what remains.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from tests.invariants import assert_memory_invariants

from agent_memory import canonical_files, cli, doctor
from agent_memory.config import MemoryConfig
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord, MemorySource

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"

CATEGORY_ORDER = ["links", "anchors", "duplicates", "queue", "core", "drift"]
DB_FILES = {"memory.db", "memory.db-wal", "memory.db-shm"}


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


def _config(tmp_path: Path, *, name: str = "project") -> tuple[MemoryConfig, Path, Path, Path]:
    project = tmp_path / name
    scope_dir = project / ".agent-memory"
    scope_dir.mkdir(parents=True, exist_ok=True)
    global_dir = tmp_path / "global"
    global_dir.mkdir(exist_ok=True)
    config = MemoryConfig(
        global_dir=global_dir,
        project_dir=scope_dir,
        project_name=name,
    )
    return config, project, scope_dir, global_dir


def _engine(config: MemoryConfig) -> MemoryEngine:
    return MemoryEngine(config=config)


def _close(engine: MemoryEngine) -> None:
    if engine.project_store is not None:
        engine.project_store.conn.close()
    engine.global_store.conn.close()


def _record(
    memory_id: str,
    summary: str,
    body: str = "",
    *,
    status: str = "verified",
    level: str = "L2",
    record_type: str = "semantic",
    entities: list[str] | None = None,
    links: list[dict[str, Any]] | None = None,
    supersedes: str | None = None,
    source: MemorySource | None = None,
    pending_amendment: dict[str, Any] | None = None,
    security_findings: list[dict[str, Any]] | None = None,
) -> MemoryRecord:
    return MemoryRecord(
        id=memory_id,
        type=record_type,  # type: ignore[arg-type]
        summary=summary,
        body=body,
        status=status,  # type: ignore[arg-type]
        scope="project",
        level=level,  # type: ignore[arg-type]
        entities=entities or ["topic:doctor"],
        source=source or MemorySource(agent="test", session_id="ses_doctor", trust="user"),
        created_at="2026-01-01T00:00:00Z",
        links=links or [],
        supersedes=supersedes,
        pending_amendment=pending_amendment,
        security_findings=security_findings or [],
    )


def _write_record(scope_dir: Path, rel: str, record: MemoryRecord) -> Path:
    path = scope_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record.to_markdown(), encoding="utf-8")
    return path


def _write(scope_dir: Path, rel: str, content: str) -> Path:
    path = scope_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_hashes(root: Path, *, exclude_names: set[str] | None = None) -> dict[str, str]:
    excluded = exclude_names or set()
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): _sha(path)
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name not in excluded
    }


def _env(global_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("AGENT_MEMORY_PROJECT_DIR", "AGENT_MEMORY_GLOBAL_DIR", "AGENT_MEMORY_CWD"):
        env.pop(key, None)
    env["AGENT_MEMORY_GLOBAL_DIR"] = str(global_dir)
    return env


def _cli(project: Path, global_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(MEMORY), "--cwd", str(project), "--json", "doctor", *args],
        env=_env(global_dir),
        capture_output=True,
        text=True,
        timeout=120,
    )


def _json(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:  # pragma: no cover - diagnostics on failure
        raise AssertionError(f"invalid JSON output: {proc.stdout!r} / {proc.stderr!r}") from exc


def _codes(report: dict[str, Any]) -> list[str]:
    return [str(item["code"]) for item in report["findings"]]


def _by_code(report: dict[str, Any], code: str) -> list[dict[str, Any]]:
    return [item for item in report["findings"] if item["code"] == code]


def _category(report: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in report["categories"] if item["name"] == name)


def _db_execute(scope_dir: Path, statements: list[tuple[str, tuple[Any, ...]]]) -> None:
    conn = sqlite3.connect(str(scope_dir / "memory.db"))
    try:
        with conn:
            for sql, params in statements:
                conn.execute(sql, params)
    finally:
        conn.close()


def _db_counts(scope_dir: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(scope_dir / "memory.db"))
    try:
        return {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("memories", "file_index", "vector_embeddings", "memory_links")
        }
    finally:
        conn.close()


def _db_query(scope_dir: Path, sql: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(str(scope_dir / "memory.db"))
    try:
        return [tuple(row) for row in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def _seed_clean(config: MemoryConfig) -> tuple[MemoryEngine, str, str]:
    engine = _engine(config)
    first = engine.add(
        "Project uses pnpm for dependency installs",
        type="semantic",
        scope="project",
        entities=["topic:tooling"],
    )
    second = engine.add(
        "Database migrations run with alembic upgrade head",
        type="semantic",
        scope="project",
        entities=["topic:database"],
    )
    engine.sync(rebuild=True)
    return engine, first.id, second.id


# ---------------------------------------------------------------------------
# Healthy diagnosis, determinism and read-only guarantees
# ---------------------------------------------------------------------------


def test_doctor_healthy_vault_scores_100_and_is_deterministic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine, first_id, second_id = _seed_clean(config)
    _close(engine)

    canonical_before = _tree_hashes(scope_dir, exclude_names=DB_FILES)
    counts_before = _db_counts(scope_dir)

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("doctor constructed MemoryEngine")

    monkeypatch.setattr(cli, "MemoryEngine", boom)
    monkeypatch.setenv("AGENT_MEMORY_PROJECT_DIR", str(scope_dir))
    monkeypatch.setenv("AGENT_MEMORY_GLOBAL_DIR", str(global_dir))
    assert cli.main(["--cwd", str(project), "--json", "doctor"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert cli.main(["--cwd", str(project), "--json", "doctor"]) == 0
    second = json.loads(capsys.readouterr().out)

    assert first == second
    assert first["ok"] is True
    assert first["scope"] == "project"
    assert first["score"] == 100
    assert first["health"] == "ok"
    assert [item["name"] for item in first["categories"]] == CATEGORY_ORDER
    assert all(item["score"] == 100 and item["status"] == "ok" for item in first["categories"])
    assert first["findings"] == []
    assert {first_id, second_id} <= set(first["indexed_record_ids"])

    assert _tree_hashes(scope_dir, exclude_names=DB_FILES) == canonical_before
    assert _db_counts(scope_dir) == counts_before


# ---------------------------------------------------------------------------
# Canonical findings: links, anchors, duplicates, queue, core, malformed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("contents", "read_error", "code", "detail"),
    [
        (b'{"turn": 2}\n{"turn": 1}\n', False, "range_exceeds_source", "max_turn=2"),
        (b'bad json\n{"turn": 3.5}\n[]\n', False, "range_exceeds_source", "max_turn=3"),
        (b'bad json\n{"turn": "9"}\n', False, "range_exceeds_source", "max_turn=0"),
        (b'{"turn": -2}\n', False, "range_exceeds_source", "max_turn=-2"),
        (b"\xff", False, "source_unreadable", "session=ses_shared"),
        (b'{"turn": 9}\n', True, "source_unreadable", "session=ses_shared"),
    ],
)
def test_doctor_caches_transcript_parses_with_identical_reports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    contents: bytes,
    read_error: bool,
    code: str,
    detail: str,
) -> None:
    config, _, scope_dir, _ = _config(tmp_path)
    relative_path = "transcripts/ses_shared.jsonl"
    transcript = _write(scope_dir, relative_path, "")
    transcript.write_bytes(contents)
    archive = _write(scope_dir, "transcripts/archive/ses_shared.jsonl", '{"turn": 9}\n')
    for index, path in enumerate((relative_path, None, str(archive))):
        memory_id = f"mem_anchor_{index}"
        _write_record(
            scope_dir,
            f"memories/semantic/{memory_id}.md",
            _record(
                memory_id,
                f"Anchor {index}",
                source=MemorySource(
                    agent="test",
                    session_id="ses_shared",
                    transcript_anchor="turns 5-8",
                    transcript_path=path,
                    trust="transcript",
                ),
            ),
        )
    engine = _engine(config)
    try:
        engine.sync(rebuild=True)
        original_read = Path.read_text
        transcript_reads: list[Path] = []

        def read_text(path: Path, *args: Any, **kwargs: Any) -> str:
            if path in (transcript, archive):
                transcript_reads.append(path)
                if path == transcript and read_error:
                    raise PermissionError("cannot read transcript")
            return original_read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)
        report = doctor.run_doctor(config=config)
        assert transcript_reads == [transcript, archive]
        transcript_reads.clear()
        with monkeypatch.context() as uncached:
            uncached.setattr(doctor, "cache", lambda func: func)
            assert doctor.run_doctor(config=config) == report
        assert transcript_reads == [transcript, transcript, archive]
        assert _codes(report) == [f"anchors.{code}"] * 2
        assert [(item["subject"], item["detail"]) for item in report["findings"]] == [
            ("mem_anchor_0", detail),
            ("mem_anchor_1", detail),
        ]
        monkeypatch.setattr(Path, "read_text", original_read)
        transcript.write_text('{"turn": 9}\n', encoding="utf-8")
        assert _codes(doctor.run_doctor(config=config)) == []
        assert_memory_invariants(engine)
    finally:
        _close(engine)


# ---------------------------------------------------------------------------
# Derived drift and conservative repair
# ---------------------------------------------------------------------------


def test_doctor_fix_failure_is_explicit_and_preserves_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, scope_dir, _ = _config(tmp_path)
    engine, first_id, _ = _seed_clean(config)
    _close(engine)
    _db_execute(scope_dir, [("DELETE FROM vector_embeddings WHERE memory_id = ?", (first_id,))])
    canonical_before = _tree_hashes(scope_dir, exclude_names=DB_FILES)

    def boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("injected rebuild failure")

    monkeypatch.setattr(doctor, "_rebuild_derived", boom)

    result = doctor.run_doctor(scope="project", fix=True, cwd=tmp_path / "project", config=config)

    assert result["ok"] is False
    assert result["error"] == "fix_failed"
    assert result["fix"]["performed"] is True
    assert result["fix"]["repaired"] is False
    assert result["fix"]["errors"] == ["RuntimeError: injected rebuild failure"]
    assert "drift.vector_missing" in result["fix"]["before"]["drift_codes"]
    assert _tree_hashes(scope_dir, exclude_names=DB_FILES) == canonical_before


def _hide_drift_behind_malformed_files(config: MemoryConfig, scope_dir: Path) -> str:
    """Drop one record's derived rows and add enough malformed files to fill the cap.

    ``drift.canonical_malformed`` sorts before every repairable drift code, so the
    displayed drift findings are all malformed files and the repairable ones are cut.
    """
    engine = _engine(config)
    record = engine.add("Hidden drift record", type="semantic", scope="project")
    engine.sync(rebuild=True)
    _close(engine)
    _db_execute(
        scope_dir,
        [
            ("DELETE FROM memories WHERE id = ?", (record.id,)),
            ("DELETE FROM vector_embeddings WHERE memory_id = ?", (record.id,)),
        ],
    )
    for index in range(doctor.MAX_FINDINGS_PER_CATEGORY):
        _write(
            scope_dir,
            f"memories/semantic/broken_{index:03d}.md",
            f"---\nid: broken_{index:03d}\nsummary: unterminated frontmatter\n",
        )
    return record.id


def _remove_malformed_files(scope_dir: Path) -> None:
    for path in (scope_dir / "memories" / "semantic").glob("broken_*.md"):
        path.unlink()


def test_doctor_fix_repairs_drift_beyond_display_cap(tmp_path: Path) -> None:
    config, project, scope_dir, _ = _config(tmp_path)
    record_id = _hide_drift_behind_malformed_files(config, scope_dir)

    before = doctor.run_doctor(scope="project", cwd=project, config=config)
    drift = _category(before, "drift")
    assert drift["truncated"] is True
    assert {"drift.index_missing", "drift.vector_missing"} <= set(drift["codes"])
    assert len(_by_code(before, "drift.canonical_malformed")) == doctor.MAX_FINDINGS_PER_CATEGORY
    assert _by_code(before, "drift.index_missing") == []

    fixed = doctor.run_doctor(scope="project", fix=True, cwd=project, config=config)

    assert fixed["fix"]["performed"] is True
    assert "reason" not in fixed["fix"]
    assert fixed["fix"]["before"]["drift_codes"] == ["drift.index_missing", "drift.vector_missing"]
    assert fixed["fix"]["sync"]["indexed"] == 1
    assert fixed["fix"]["repaired"] is True
    assert fixed["fix"]["after"]["drift_codes"] == []
    assert fixed["fix"]["unrepairable_codes"] == ["drift.canonical_malformed"]
    assert _category(fixed, "drift")["codes"] == ["drift.canonical_malformed"]
    assert _db_query(scope_dir, "SELECT id FROM memories") == [(record_id,)]

    _remove_malformed_files(scope_dir)
    engine = _engine(config)
    try:
        assert_memory_invariants(engine)
    finally:
        _close(engine)


# ---------------------------------------------------------------------------
# Direct component coverage: derived rebuild, strict parser, scope errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("no frontmatter at all\n", "missing_frontmatter"),
        ("---\nid: mem_x\nsummary: y\n", "unterminated_frontmatter"),
        ("---\nid: [unclosed\n---\nbody\n", "invalid_yaml"),
        ("---\n- just\n- a list\n---\nbody\n", "invalid_frontmatter"),
        (
            "---\ntype: semantic\ncreated_at: 2026-01-01T00:00:00Z\n---\nbody\n",
            "missing_id",
        ),
        ("---\nid: 12\ncreated_at: 2026-01-01T00:00:00Z\n---\nbody\n", "invalid_id"),
        ("---\nid: mem_x\n---\nbody\n", "missing_created_at"),
    ],
)
def test_canonical_parser_rejects_malformed_envelopes(text: str, reason: str) -> None:
    parsed = canonical_files.parse_canonical_text(text, rel_path="memories/semantic/x.md")

    assert parsed.record is None
    assert parsed.problem == reason


def test_canonical_parser_reports_unreadable_and_invalid_encoding(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid.md"
    invalid.write_bytes(b"\xff\xfe\x00")
    assert canonical_files.parse_canonical_file(invalid, "invalid.md").problem == "invalid_encoding"
    missing = tmp_path / "missing.md"
    assert canonical_files.parse_canonical_file(missing, "missing.md").problem == "unreadable"


def test_doctor_invalid_config_and_absent_global_are_explicit(tmp_path: Path) -> None:
    _, project, scope_dir, global_dir = _config(tmp_path)
    (scope_dir / "config.yaml").write_text("retrieval: [unclosed\n", encoding="utf-8")

    invalid = _cli(project, global_dir)
    assert invalid.returncode == 1
    payload = _json(invalid)
    assert payload["ok"] is False
    assert payload["error"] == "config_invalid"

    empty_project = tmp_path / "empty-project"
    empty_project.mkdir()
    absent = _cli(empty_project, tmp_path / "missing-global", "--scope", "global")
    assert absent.returncode == 1
    assert _json(absent)["error"] == "scope_not_found"
