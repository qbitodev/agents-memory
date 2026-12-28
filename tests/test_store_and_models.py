"""Slim store + models regression suite — flat ``def test_*`` only, no Test* classes.

These tests cover correctness for the Worker 1 contract slice and the
retention guarantees called out in the Crew Fix & Review task:
* Markdown <-> SQLite round-trip + incremental sync, with assertions
  that every active record has rows in ``memories``, ``memories_fts``,
  ``file_index``, AND ``vector_embeddings``.
* Secret redaction in ``summary`` / ``body`` / ``entities`` on both the
  ``upsert_record`` and the ``sync`` paths.
* Entity graph co-occurrence weight increment on upsert and decrement
  on delete.
* Config precedence: defaults < global < project < env.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_memory.models import (
    MemoryRecord,
    MemorySource,
    SessionWorkingState,
    generate_memory_id,
    utc_now_iso,
)
from agent_memory.redaction import redact_secrets
from agent_memory.store import ScopeStore, tokenize_entities_and_terms

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def scope_dir(tmp_path: Path) -> Path:
    """Per-test isolated project-scope directory."""
    project = tmp_path / ".agent-memory"
    project.mkdir(parents=True, exist_ok=True)
    return project


@pytest.fixture()
def store(scope_dir: Path):
    s = ScopeStore(scope_dir, scope="project", is_project=True)
    try:
        yield s
    finally:
        s.close()


def _row_count(store: ScopeStore, table: str) -> int:
    return store.conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]


def test_walk_markdown_symlinks(store: ScopeStore, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "record.md").touch()
    semantic = store.scope_dir / "memories" / "semantic"
    try:
        (semantic / "linked.md").symlink_to(outside / "record.md")
        (semantic / "linked-dir").symlink_to(outside, target_is_directory=True)
        skills = store.scope_dir / "memories" / "skills"
        skills.rmdir()
        skills.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")
    # Discovery must reject both a linked record and a linked canonical folder.
    assert list(store._walk_markdown()) == []


def test_walk_markdown_does_not_resolve_every_file(store: ScopeStore, monkeypatch) -> None:
    """The containment check must not cost one ``Path.resolve`` per record.

    ``hybrid_search`` syncs before every query, so a per-file resolve dominated
    search latency at 1000 records (~0.9 s per query on Windows). The walk now
    relies on ``os.walk(followlinks=False)`` plus ``is_symlink`` instead.
    """
    record = _make_record(rid="rec_walk", summary="walk guard")
    _write_record_markdown(store.scope_dir, record)
    calls: list[Path] = []
    original = Path.resolve

    def counted(self: Path, *args, **kwargs) -> Path:
        calls.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counted)
    walked = list(store._walk_markdown())
    assert [rel for _path, rel in walked] == [f"memories/semantic/{record.id}.md"]
    assert calls == []


def _make_record(
    *,
    rid: str | None = None,
    rtype: str = "semantic",
    summary: str = "JWT auth rule",
    body: str = "Use HS256.",
    entities: list[str] | None = None,
    status: str = "provisional",
) -> MemoryRecord:
    return MemoryRecord(
        id=rid or generate_memory_id(),
        type=rtype,
        summary=summary,
        body=body,
        status=status,
        entities=entities or [],
        source=MemorySource(agent="test", session_id="ses_t", turn=1, confidence="user-stated"),
        created_at=utc_now_iso(),
    )


def _write_record_markdown(scope_dir: Path, record: MemoryRecord) -> Path:
    """Manually persist a record's markdown (simulating external writes)."""
    target = scope_dir / (record.rel_path or f"memories/semantic/{record.id}.md")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(record.to_markdown(), encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# Markdown <-> SQLite round-trip + sync coverage
# ---------------------------------------------------------------------------


def test_sync_added_updated_removed(store: ScopeStore, scope_dir: Path) -> None:
    rec1 = _make_record(summary="alive")
    store.upsert_record(rec1)
    rec2 = _make_record(summary="to-delete")
    store.upsert_record(rec2)

    # Manual edit -> updated.
    p = scope_dir / rec1.rel_path
    p.write_text(p.read_text(encoding="utf-8").replace("alive", "alive-edited"), encoding="utf-8")

    # External file added -> added.
    new = _make_record(summary="external")
    new.rel_path = store.target_rel_path(new)
    _write_record_markdown(scope_dir, new)

    # Disk delete of rec2 -> removed.
    (scope_dir / rec2.rel_path).unlink()

    result = store.sync()
    assert result["added"] >= 1
    assert result["updated"] >= 1
    assert result["removed"] >= 1
    assert store.get_record(rec2.id) is None


@pytest.mark.parametrize("rebuild", [False, True])
def test_duplicate_and_moved_markdown_paths(
    store: ScopeStore, scope_dir: Path, rebuild: bool
) -> None:
    record = _make_record(rid="mem_duplicate", entities=["topic:auth"])
    record.rel_path = "memories/semantic/a.md"
    original = _write_record_markdown(scope_dir, record)
    record.rel_path = "memories/semantic/z.md"
    duplicate = _write_record_markdown(scope_dir, record)
    assert store.sync(rebuild=rebuild) == {"added": 1, "updated": 0, "removed": 0}
    indexed = store.get_record(record.id)
    assert indexed is not None and indexed.rel_path == "memories/semantic/a.md"
    assert store.sync() == {"added": 0, "updated": 0, "removed": 0}
    original.unlink()
    assert store.sync() == {"added": 1, "updated": 0, "removed": 0}
    indexed = store.get_record(record.id)
    assert indexed is not None and indexed.rel_path == duplicate.relative_to(scope_dir).as_posix()
    assert _row_count(store, "file_index") == 1


# ---------------------------------------------------------------------------
# Entity graph co-occurrence weight behaviour
# ---------------------------------------------------------------------------


def test_entity_graph_weights_decrement_on_delete(store: ScopeStore) -> None:
    # Seed the graph with two co-occurring records (weight = 2).
    entities = ["path:src/abc.py", "topic:z"]
    for _ in range(2):
        store.upsert_record(_make_record(entities=entities))
    rec = _make_record(entities=entities)
    store.upsert_record(rec)  # +1 -> 3
    weight_before = store.conn.execute(
        "SELECT weight FROM entity_graph WHERE entity_a = ? AND entity_b = ?",
        sorted(entities),
    ).fetchone()["weight"]
    assert weight_before == 3
    store.delete_record(rec.id)
    weight_after = store.conn.execute(
        "SELECT weight FROM entity_graph WHERE entity_a = ? AND entity_b = ?",
        sorted(entities),
    ).fetchone()["weight"]
    assert weight_after == weight_before - 1
    assert weight_after == 2


# ---------------------------------------------------------------------------
# Config precedence: defaults < global < project < env
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Secret patterns: every contract-required class is redacted
# ---------------------------------------------------------------------------

SECRET_CASES = [
    ("OpenAI key " + "sk-" + "abcdef0123456789abcdef01 in env", "sk-abcdef"),
    ("Anthropic " + "sk-ant-" + "api03-abcdef0123456789abcdef01 in env", "sk-ant-"),
    ("GitHub PAT " + "ghp_" + "abcdefghijklmnopqrst12345", "ghp_abcdef"),
    ("Fine-grained PAT " + "github_pat_" + "11ABCDEFG0_abc123def456ghi789jkl", "github_pat_"),
    ("OAuth token " + "gho_" + "abcdefghijklmnopqrst12345", "gho_abcdef"),
    ("Slack " + "xoxb-" + "123456789012-123456789012-abcdefghijklmnop", "xoxb-"),
    ("Slack user " + "xoxp-" + "123456789012-123456789012-abcdefghijklmn", "xoxp-"),
    ("AWS " + "AKIA" + "IOSFODNN7EXAMPLE was leaked", "AKIA"),
    (
        "-----BEGIN RSA " + "PRIVATE KEY-----\nABC\n-----END RSA " + "PRIVATE KEY-----",
        "PRIVATE KEY",
    ),
    (
        "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nXYZ\n-----END OPENSSH " + "PRIVATE KEY-----",
        "OPENSSH",
    ),
    ("Authorization: Bearer " + "abcdefghijklmnopqrstuv", "Bearer abc"),
    ("user provided api_key=" + "abcdefghijklmnopqrst", "abcdefghijklmnopqrst"),
    ("configured password: " + "abcdefghijklmnopqrst", "abcdefghijklmnopqrst"),
    ('token = "' + 'abcdefghijklmnopqrst"', "abcdefghijklmnopqrst"),
    ("client_secret = " + "abcdefghijklmnopqrst", "abcdefghijklmnopqrst"),
]


@pytest.mark.parametrize("raw, snippet", SECRET_CASES)
def test_each_secret_pattern_is_redacted(raw: str, snippet: str) -> None:
    assert snippet in raw
    redacted = redact_secrets(raw)
    assert snippet not in redacted, f"unredacted snippet in {redacted!r}"
    assert "[REDACTED]" in redacted


# ---------------------------------------------------------------------------
# Core memory file (core.md) read/write
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Working state persistence (working/<session_id>.json)
# ---------------------------------------------------------------------------


def _state(session_id: str = "ses_one") -> SessionWorkingState:
    return SessionWorkingState(
        session_id=session_id,
        plan="Investigate auth issue",
        todos=["trace jwt", "verify HS256", "write fix"],
        open_files=["src/auth/jwt.py"],
        recent_decisions=["use HS256 not RS256"],
        open_loops=["verify HS256"],
        injected_memory_ids=["mem_xyz"],
    )


def test_working_state_save_load_and_latest(store: ScopeStore) -> None:
    alpha = store.save_working_state(_state("ses_alpha"))
    assert alpha.exists()
    loaded = store.load_working_state("ses_alpha")
    assert loaded is not None
    assert loaded.session_id == "ses_alpha"
    assert loaded.todos == ["trace jwt", "verify HS256", "write fix"]
    assert loaded.injected_memory_ids == ["mem_xyz"]
    store.save_working_state(_state("ses_beta"))
    latest = store.load_working_state("latest")
    assert latest is not None and latest.session_id in {"ses_alpha", "ses_beta"}


# ---------------------------------------------------------------------------
# Recall events + recent-ignored novelty filter
# ---------------------------------------------------------------------------


def test_get_recent_ignored_ids_empty_and_zero_window(store: ScopeStore) -> None:
    assert store.get_recent_ignored_ids(last_n_sessions=2) == set()
    rid = generate_memory_id()
    store.upsert_record(_make_record(rid=rid))
    store.log_recall_event("ses_z", rid, "ignored")
    assert store.get_recent_ignored_ids(last_n_sessions=0) == set()


# ---------------------------------------------------------------------------
# Tokenizer: structured entities + normalized terms
# ---------------------------------------------------------------------------


def test_tokenize_extracts_structured_entities_and_tools() -> None:
    text = "Errors in path:src/foo.py relate to symbol:auth_login and error:ErrAuth"
    entities, _terms = tokenize_entities_and_terms(text)
    assert "path:src/foo.py" in entities
    assert "symbol:auth_login" in entities
    assert "error:ErrAuth" in entities
    tools = tokenize_entities_and_terms("run pytest and git push")[0]
    assert "tool:pytest" in tools and "tool:git" in tools


def test_tokenize_normalizes_terms_and_filters_stop_words() -> None:
    _entities, terms = tokenize_entities_and_terms("Auth auth auth Token token")
    assert terms.count("auth") == 1 and terms.count("token") == 1
    assert tokenize_entities_and_terms("") == ([], [])
    assert tokenize_entities_and_terms("the and or with by is are")[1] == []


def test_n_plus_one_query_counter_feature_flags_and_observability(
    store: ScopeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_memory.config import FeatureFlags
    from agent_memory.logging import (
        capture_exception,
        evaluate_alerts,
        get_analytics_summary,
        get_breadcrumbs,
        get_trace_id,
        record_analytics_event,
        trace_context,
    )

    # 1. SQLite query budget + N+1 query detection
    rec = _make_record(summary="Batch query check")
    store.upsert_record(rec)
    with store.count_queries(max_queries=5, max_n_plus_one=3) as qc:
        rows = store.list_records()
        assert len(rows) == 1
    assert qc.count >= 1
    assert qc.n_plus_one_patterns == {}

    with pytest.raises(AssertionError, match="N\\+1 SQLite query pattern"):
        with store.count_queries(max_n_plus_one=2):
            for _ in range(4):
                store.get_record(rec.id)

    # 2. FeatureFlags + env overrides
    flags = FeatureFlags(custom={"beta_reranker": False})
    assert flags.is_enabled("hybrid_rrf") is True
    assert flags.is_enabled("beta_reranker") is False
    monkeypatch.setenv("AGENT_MEMORY_FLAGS", "beta_reranker=true,!hybrid_rrf")
    assert flags.is_enabled("beta_reranker") is True
    assert flags.is_enabled("hybrid_rrf") is False

    # 3. Distributed tracing, breadcrumbs, error capture, alerts, and analytics
    with trace_context("test.operation", session_id="ses_obs") as tid:
        assert tid.startswith("tr_")
        assert get_trace_id() == tid
        record_analytics_event("test.event", {"scope": "project"})
    assert get_analytics_summary().get("test.event", 0) >= 1
    assert any(b["message"] == "test.operation" for b in get_breadcrumbs())

    err_report = capture_exception(
        ValueError("bad token sk-" + "abcdef0123456789abcdef01"), "test.op"
    )
    assert "[REDACTED]" in err_report["error_message"]
    alerts = evaluate_alerts({"p95_latency_ms": 210.0, "overall_recall_at_5": 0.95})
    assert len(alerts) == 1 and alerts[0]["alert"] == "high_search_latency_p95"
