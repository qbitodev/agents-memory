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
import re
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


def test_doctor_absent_project_scope_is_not_initialized_and_never_falls_back(
    tmp_path: Path,
) -> None:
    global_config = MemoryConfig(
        global_dir=tmp_path / "global",
        project_dir=None,
        project_name=None,
    )
    engine = _engine(global_config)
    sentinel = engine.add(
        "Global sentinel: prefer tabs over spaces",
        type="semantic",
        scope="global",
        entities=["topic:global"],
    )
    _close(engine)
    empty_project = tmp_path / "empty-project"
    empty_project.mkdir()

    proc = _cli(empty_project, tmp_path / "global")

    assert proc.returncode == 1
    payload = _json(proc)
    assert payload["ok"] is False
    assert payload["error"] == "project_scope_unavailable"
    assert not (empty_project / ".agent-memory").exists()
    assert sentinel.id not in proc.stdout
    assert "Global sentinel" not in proc.stdout

    global_proc = _cli(empty_project, tmp_path / "global", "--scope", "global")
    assert global_proc.returncode == 0
    global_report = _json(global_proc)
    assert global_report["ok"] is True
    assert global_report["scope"] == "global"
    assert sentinel.id in global_report["indexed_record_ids"]


# ---------------------------------------------------------------------------
# Canonical findings: links, anchors, duplicates, queue, core, malformed
# ---------------------------------------------------------------------------


def test_doctor_reports_canonical_findings_with_stable_codes_and_score(tmp_path: Path) -> None:
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine, _, _ = _seed_clean(config)
    _close(engine)

    missing_link = "mem_missing_link"
    missing_correction = "mem_missing_correction"
    _write_record(
        scope_dir,
        "memories/semantic/mem_a.md",
        _record(
            "mem_a",
            "Alpha record with authored links",
            source=MemorySource(
                agent="test",
                session_id="ses_gone",
                transcript_anchor="turns 5-8",
                trust="user",
            ),
            links=[{"target": missing_link, "relation": "relates_to"}],
            supersedes=missing_correction,
        ),
    )
    duplicate_body = "Same duplicated body content"
    _write_record(
        scope_dir,
        "memories/semantic/mem_b.md",
        _record(
            "mem_b",
            "Beta duplicate",
            duplicate_body,
            pending_amendment={
                "proposal_id": "amend_1",
                "base_version": 1,
                "proposed_summary": "never disclosed by doctor",
            },
        ),
    )
    _write_record(
        scope_dir,
        "memories/semantic/mem_c.md",
        _record("mem_c", "Beta duplicate", duplicate_body),
    )
    _write_record(
        scope_dir,
        "memories/staging/mem_q.md",
        _record(
            "mem_q",
            "Quarantined payload",
            status="staged",
            security_findings=[{"code": "prompt_injection", "severity": "high", "field": "body"}],
        ),
    )
    core_lines = "\n".join(f"- core rule {index}" for index in range(1, 22))
    _write(scope_dir, "memories/core.md", f"# Core Memory (L3)\n{core_lines}\n")
    _write(
        scope_dir,
        "memories/semantic/broken.md",
        "---\nid: broken_without_end\nsummary: unterminated frontmatter\n",
    )

    repaired = _cli(project, global_dir, "--fix")
    assert _json(repaired)["ok"] is True

    report = _json(_cli(project, global_dir))
    codes = _codes(report)
    assert codes == [
        "links.broken_correction",
        "links.broken_explicit",
        "anchors.source_missing",
        "duplicates.active_content",
        "queue.pending_amendment",
        "queue.quarantined",
        "core.line_budget",
        "drift.canonical_malformed",
    ]
    assert report["score"] == 63
    assert report["health"] == "error"
    assert report["counts"] == {"error": 2, "warning": 5, "info": 1}
    assert (
        _by_code(report, "links.broken_correction")[0]["subject"] == "mem_a->mem_missing_correction"
    )
    # One finding per unresolved target: the ``supersedes`` reference yields
    # both a ``supersedes`` and an ``invalidates`` edge, folded into one code.
    assert _by_code(report, "links.broken_correction")[0]["detail"] == (
        "relation=invalidates,supersedes;via=evolution"
    )
    assert _by_code(report, "links.broken_explicit")[0]["subject"] == "mem_a->mem_missing_link"
    assert _by_code(report, "links.broken_explicit")[0]["detail"] == (
        "relation=relates_to;via=frontmatter"
    )
    assert _by_code(report, "duplicates.active_content")[0]["subject"] == "mem_b|mem_c"
    assert _by_code(report, "core.line_budget")[0]["detail"] == "lines=21;limit=20"
    assert _by_code(report, "drift.canonical_malformed")[0]["detail"] == "unterminated_frontmatter"
    assert report["malformed_files"] == [
        {"path": "memories/semantic/broken.md", "reason": "unterminated_frontmatter"}
    ]
    assert "never disclosed by doctor" not in json.dumps(report)
    assert "proposed_summary" not in json.dumps(report)


def test_doctor_exempts_skill_mirrors_and_l3_promotion_clones(tmp_path: Path) -> None:
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine = _engine(config)
    engine.sync(rebuild=True)
    _close(engine)

    skill = _record(
        "mem_skill_mirror",
        "Use the demo skill",
        "1. Run the demo",
        record_type="procedural",
        entities=["skill:demo", "topic:doctor"],
    )
    _write_record(scope_dir, "memories/skills/demo/SKILL.md", skill)
    _write_record(scope_dir, "memories/semantic/mem_skill_mirror.md", skill)

    source = _record("mem_source", "Reusable scenario content")
    clone = _record(
        "mem_clone",
        "Reusable scenario content",
        level="L3",
        supersedes="mem_source",
    )
    _write_record(scope_dir, "memories/semantic/mem_source.md", source)
    _write_record(scope_dir, "memories/semantic/mem_clone.md", clone)

    report = _json(_cli(project, global_dir, "--fix"))

    assert report["ok"] is True
    assert "duplicates.skill_mirror" in _codes(report)
    assert "duplicates.l3_clone" in _codes(report)
    assert "duplicates.active_id" not in _codes(report)
    assert "duplicates.active_content" not in _codes(report)
    assert _category(report, "duplicates")["status"] == "ok"
    assert report["counts"]["error"] == 0


def test_doctor_reports_stale_explicit_anchor_range(tmp_path: Path) -> None:
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine, _, _ = _seed_clean(config)
    _close(engine)
    _write(
        scope_dir,
        "transcripts/ses_short.jsonl",
        json.dumps({"turn": 1, "role": "user", "content": "hello"})
        + "\n"
        + json.dumps({"turn": 2, "role": "assistant", "content": "world"})
        + "\n",
    )
    _write_record(
        scope_dir,
        "memories/semantic/mem_anchor.md",
        _record(
            "mem_anchor",
            "Anchored memory",
            source=MemorySource(
                agent="test",
                session_id="ses_short",
                transcript_anchor="turns 5-8",
                trust="transcript",
            ),
        ),
    )

    report = _json(_cli(project, global_dir, "--fix"))

    assert _codes(report) == ["anchors.range_exceeds_source"]
    assert _by_code(report, "anchors.range_exceeds_source")[0]["subject"] == "mem_anchor"
    assert _by_code(report, "anchors.range_exceeds_source")[0]["detail"] == "max_turn=2"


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


def test_doctor_distinguishes_transcript_paths_that_differ_only_in_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, scope_dir, _ = _config(tmp_path)
    upper = "transcripts/Session.jsonl"
    lower = "transcripts/session.jsonl"
    _write(scope_dir, upper, '{"turn": 2}\n')
    if (scope_dir / lower).exists():
        pytest.skip("requires a case-sensitive filesystem")
    _write(scope_dir, lower, '{"turn": 3}\n')
    for index, path in enumerate((upper, lower)):
        memory_id = f"mem_anchor_{index}"
        _write_record(
            scope_dir,
            f"memories/semantic/{memory_id}.md",
            _record(
                memory_id,
                f"Anchor {index}",
                source=MemorySource(
                    agent="test",
                    transcript_anchor="turn 5",
                    transcript_path=path,
                    trust="transcript",
                ),
            ),
        )

    class CaseInsensitivePath(type(scope_dir)):
        def __eq__(self, other: object) -> bool:
            if not isinstance(other, CaseInsensitivePath):
                return NotImplemented
            return str(self).lower() == str(other).lower()

        def __hash__(self) -> int:
            return hash(str(self).lower())

    resolve = doctor._resolve_transcript_path

    def resolve_case_insensitive_path(
        scope_dir: Path, session_id: str, transcript_path: str | None
    ) -> Path | None:
        path = resolve(scope_dir, session_id, transcript_path)
        return CaseInsensitivePath(path) if path is not None else None

    engine = _engine(config)
    try:
        engine.sync(rebuild=True)
        monkeypatch.setattr(doctor, "_resolve_transcript_path", resolve_case_insensitive_path)
        report = doctor.run_doctor(config=config)
        assert _codes(report) == ["anchors.range_exceeds_source"] * 2
        assert [(item["subject"], item["detail"]) for item in report["findings"]] == [
            ("mem_anchor_0", "max_turn=2"),
            ("mem_anchor_1", "max_turn=3"),
        ]
        assert_memory_invariants(engine)
    finally:
        _close(engine)


def test_doctor_uses_configured_core_token_budget(tmp_path: Path) -> None:
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine, _, _ = _seed_clean(config)
    _close(engine)
    config_text = (scope_dir / "config.yaml").read_text(encoding="utf-8")
    (scope_dir / "config.yaml").write_text(
        config_text.replace("  core_token_budget: 400", "  core_token_budget: 8"),
        encoding="utf-8",
    )
    _write(
        scope_dir,
        "memories/core.md",
        "# Core Memory (L3)\n"
        + "\n".join(f"- rule {index} with several words for the budget" for index in range(1, 22))
        + "\n",
    )

    report = _json(_cli(project, global_dir))

    assert "core.line_budget" in _codes(report)
    assert "core.token_budget" in _codes(report)
    token_finding = _by_code(report, "core.token_budget")[0]
    assert token_finding["detail"].startswith("tokens=") and token_finding["detail"].endswith(
        ";limit=8"
    )
    assert report["score"] == 93


# ---------------------------------------------------------------------------
# Derived drift and conservative repair
# ---------------------------------------------------------------------------


def test_doctor_fix_repairs_only_derived_drift(tmp_path: Path) -> None:
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine, first_id, _ = _seed_clean(config)
    engine.add(
        "Global sentinel outside the repaired scope",
        type="semantic",
        scope="global",
        entities=["topic:global"],
    )
    engine.sync(rebuild=True)
    _close(engine)

    _db_execute(
        scope_dir,
        [
            ("DELETE FROM vector_embeddings WHERE memory_id = ?", (first_id,)),
            (
                "UPDATE file_index SET sha256 = ? WHERE rel_path = ?",
                ("0" * 64, f"memories/semantic/{first_id}.md"),
            ),
            ("UPDATE memory_link_state SET pending = 1 WHERE id = 1", ()),
        ],
    )
    canonical_before = _tree_hashes(scope_dir, exclude_names=DB_FILES)
    global_before = _tree_hashes(global_dir, exclude_names=DB_FILES)
    counts_before = _db_counts(scope_dir)

    before = _json(_cli(project, global_dir))
    assert before["ok"] is True
    assert before["score"] < 100
    assert {
        "drift.index_stale",
        "drift.vector_missing",
        "drift.links_pending",
    } <= set(_codes(before))
    assert _category(before, "drift")["status"] == "warning"
    assert _tree_hashes(scope_dir, exclude_names=DB_FILES) == canonical_before
    assert _db_counts(scope_dir) == counts_before

    fixed = _json(_cli(project, global_dir, "--fix"))
    assert fixed["ok"] is True
    assert fixed["fix"]["performed"] is True
    assert fixed["fix"]["repaired"] is True
    assert fixed["fix"]["before"]["drift_codes"] == [
        "drift.index_stale",
        "drift.links_pending",
        "drift.vector_missing",
    ]
    assert fixed["fix"]["errors"] == []
    assert fixed["fix"]["unresolved"] == []
    assert fixed["score"] == 100
    assert _category(fixed, "drift")["status"] == "ok"

    after = _json(_cli(project, global_dir))
    assert after["score"] == 100
    assert after["health"] == "ok"
    assert after["findings"] == []

    assert _tree_hashes(scope_dir, exclude_names=DB_FILES) == canonical_before
    assert _tree_hashes(global_dir, exclude_names=DB_FILES) == global_before


def test_doctor_reports_and_repairs_derived_category_drift(tmp_path: Path) -> None:
    """The derived namespace is checked against canonical frontmatter.

    A category index that disagrees with what a record authored is derived
    drift: a missing row hides a record from its own subtree and a stale row
    answers for a path the record no longer claims. Both are repairable, and the
    repair rewrites no canonical bytes.
    """
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine, first_id, _ = _seed_clean(config)
    engine.add(
        "OAuth tokens rotate every 30 days",
        type="semantic",
        scope="project",
        categories=["auth/oauth"],
    )
    engine.sync(rebuild=True)
    _close(engine)

    # Drop the ancestor row and mislabel the leaf, so two codes are reported.
    _db_execute(
        scope_dir,
        [
            ("DELETE FROM memory_categories WHERE path = 'auth'", ()),
            ("UPDATE memory_categories SET leaf = 0 WHERE path = 'auth/oauth'", ()),
        ],
    )
    canonical_before = _tree_hashes(scope_dir, exclude_names=DB_FILES)

    before = _json(_cli(project, global_dir))
    assert before["ok"] is True
    assert {"drift.category_missing", "drift.category_leaf"} <= set(_codes(before))
    assert _category(before, "drift")["status"] == "warning"
    assert _tree_hashes(scope_dir, exclude_names=DB_FILES) == canonical_before

    fixed = _json(_cli(project, global_dir, "--fix"))
    assert fixed["ok"] is True
    assert fixed["fix"]["performed"] is True
    assert fixed["fix"]["repaired"] is True
    assert fixed["fix"]["errors"] == []
    assert fixed["score"] == 100
    assert _tree_hashes(scope_dir, exclude_names=DB_FILES) == canonical_before

    rows = {
        str(row[0]): int(row[1])
        for row in _db_query(scope_dir, "SELECT path, leaf FROM memory_categories")
    }
    assert rows == {"auth": 0, "auth/oauth": 1}


def test_doctor_fix_reports_unrepairable_findings(tmp_path: Path) -> None:
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine, _, _ = _seed_clean(config)
    _close(engine)
    _write_record(
        scope_dir,
        "memories/semantic/mem_broken_link.md",
        _record(
            "mem_broken_link",
            "Broken authored link stays",
            links=[{"target": "mem_nowhere", "relation": "relates_to"}],
        ),
    )
    _db_execute(scope_dir, [("DELETE FROM vector_embeddings", ())])

    fixed = _json(_cli(project, global_dir, "--fix"))

    assert fixed["ok"] is True
    assert fixed["fix"]["performed"] is True
    assert fixed["fix"]["repaired"] is True
    assert fixed["fix"]["unresolved"] == [
        {
            "category": "links",
            "code": "links.broken_explicit",
            "severity": "warning",
            "subject": "mem_broken_link->mem_nowhere",
            "detail": "relation=relates_to;via=frontmatter",
        }
    ]
    assert "links.broken_explicit" in fixed["fix"]["unrepairable_codes"]
    assert fixed["score"] == 97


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


def test_doctor_unavailable_checks_are_explicit(tmp_path: Path) -> None:
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine, _, _ = _seed_clean(config)
    _close(engine)
    _write(
        scope_dir,
        "memories/semantic/broken.md",
        "---\nid: broken_without_end\nsummary: unterminated frontmatter\n",
    )
    for name in ("memory.db", "memory.db-wal", "memory.db-shm"):
        path = scope_dir / name
        if path.exists():
            path.unlink()

    proc = _cli(project, global_dir)

    assert proc.returncode == 1
    report = _json(proc)
    assert report["ok"] is True
    assert report["health"] == "unavailable"
    assert _category(report, "drift")["status"] == "unavailable"
    assert _category(report, "drift")["score"] == 0
    unavailable = _by_code(report, "drift.index_unavailable")
    assert unavailable[0]["detail"] == "database_missing"
    assert "drift.canonical_malformed" in _codes(report)
    assert report["score"] == 83

    (scope_dir / "memory.db").write_bytes(b"not a sqlite database")
    corrupt = _json(_cli(project, global_dir))
    assert corrupt["health"] == "unavailable"
    assert _by_code(corrupt, "drift.index_unavailable")[0]["detail"] == "database_unreadable"


def test_doctor_accepts_unquoted_yaml_timestamp(tmp_path: Path) -> None:
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine, first_id, _ = _seed_clean(config)
    _close(engine)
    record_path = next((scope_dir / "memories" / "semantic").glob("*.md"))
    text = record_path.read_text(encoding="utf-8")
    updated = re.sub(r"created_at: '[^']+'", "created_at: 2026-01-01T00:00:00Z", text, count=1)
    assert updated != text
    record_path.write_text(updated, encoding="utf-8")

    report = _json(_cli(project, global_dir, "--fix"))

    assert report["malformed_files"] == []
    assert "drift.canonical_malformed" not in _codes(report)
    assert first_id in report["indexed_record_ids"]
    assert report["score"] == 100


def test_doctor_fix_without_derived_drift_reports_canonical_issues(tmp_path: Path) -> None:
    config, project, scope_dir, global_dir = _config(tmp_path)
    engine, _, _ = _seed_clean(config)
    _close(engine)
    _write(
        scope_dir,
        "memories/semantic/broken.md",
        "---\nid: broken_without_end\nsummary: unterminated frontmatter\n",
    )

    report = _json(_cli(project, global_dir, "--fix"))

    assert report["ok"] is True
    assert report["health"] == "error"
    assert report["fix"]["performed"] is False
    assert report["fix"]["reason"] == "no_derived_drift"
    assert report["fix"]["repaired"] is True
    assert report["fix"]["after"] == {"score": report["score"], "drift_codes": []}
    assert report["fix"]["unrepairable_codes"] == ["drift.canonical_malformed"]
    assert report["fix"]["unresolved"][0]["code"] == "drift.canonical_malformed"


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


def test_doctor_fix_reports_unrepaired_drift_beyond_display_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, project, scope_dir, _ = _config(tmp_path)
    _hide_drift_behind_malformed_files(config, scope_dir)
    monkeypatch.setattr(doctor, "_rebuild_derived", lambda *_args: {"indexed": 0})

    fixed = doctor.run_doctor(scope="project", fix=True, cwd=project, config=config)

    assert fixed["fix"]["performed"] is True
    assert fixed["fix"]["repaired"] is False
    assert fixed["fix"]["after"]["drift_codes"] == ["drift.index_missing", "drift.vector_missing"]
    assert _by_code(fixed, "drift.index_missing") == []


# ---------------------------------------------------------------------------
# Direct component coverage: derived rebuild, strict parser, scope errors
# ---------------------------------------------------------------------------


def test_doctor_in_process_fix_rebuilds_derived_only(tmp_path: Path) -> None:
    config, project, scope_dir, _ = _config(tmp_path)
    engine, first_id, _ = _seed_clean(config)
    _close(engine)
    _db_execute(scope_dir, [("DELETE FROM vector_embeddings WHERE memory_id = ?", (first_id,))])
    canonical_before = _tree_hashes(scope_dir, exclude_names=DB_FILES)

    result = doctor.run_doctor(scope="project", fix=True, cwd=project, config=config)

    assert result["ok"] is True
    assert result["fix"]["performed"] is True
    assert result["fix"]["repaired"] is True
    assert result["fix"]["sync"]["indexed"] == 2
    assert result["fix"]["sync"]["embeddings_refreshed"] >= 1
    assert result["score"] == 100
    assert _tree_hashes(scope_dir, exclude_names=DB_FILES) == canonical_before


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
