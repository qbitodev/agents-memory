"""Session-start bundle selection semantics and its narrow-read path."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord, MemorySource
from agent_memory.retrieval import build_session_start_bundle, estimate_tokens
from agent_memory.store import ScopeStore
from invariants import assert_memory_invariants

TOUCHED = ["src/app/router.py"]


def _engine(tmp_path: Path) -> MemoryEngine:
    root = tmp_path / "scope"
    root.mkdir(parents=True, exist_ok=True)
    return MemoryEngine(cwd=root, global_dir=root / "global", project_dir=root / "project")


def _iso(days_ago: float) -> str:
    moment = datetime.now(UTC) - timedelta(days=days_ago)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _add(store: ScopeStore, rid: str, summary: str, **kwargs: Any) -> MemoryRecord:
    record = MemoryRecord(
        id=rid,
        type=kwargs.pop("type", "semantic"),
        summary=summary,
        status=kwargs.pop("status", "verified"),
        scope=store.scope,
        source=MemorySource(agent="test", session_id=f"src-{rid}", turn=3),
        **kwargs,
    )
    store.upsert_record(record)
    return record


def _seed(engine: MemoryEngine) -> None:
    project, global_ = engine.project_store, engine.global_store
    assert project is not None
    _add(project, "p_router", "Router retries live in src/app/router.py", created_at=_iso(9))
    _add(project, "p_router_name", "router.py owns the fallback table", created_at=_iso(8))
    _add(project, "p_new", "Newest unrelated project fact", created_at=_iso(1))
    _add(project, "p_mid", "Middle unrelated project fact", created_at=_iso(2))
    _add(project, "p_old", "Oldest unrelated project fact", created_at=_iso(30))
    _add(project, "p_ignored", "Ignored router.py note src/app/router.py", created_at=_iso(1))
    _add(project, "p_ignored_old", "Long-ago ignored fact", created_at=_iso(3))
    _add(
        project, "p_ttl", "Session TTL src/app/router.py", ttl_policy="session", created_at=_iso(2)
    )
    _add(project, "p_ttl_live", "Seven-day TTL fact", ttl_policy="7d", created_at=_iso(0.5))
    _add(project, "p_expired", "Expired src/app/router.py", expires_at=_iso(1), created_at=_iso(1))
    _add(project, "p_staged", "Staged src/app/router.py", status="staged", created_at=_iso(1))
    _add(project, "p_super", "Superseded src/app/router.py", superseded_by="p_router")
    _add(project, "e_new", "Finish the retry patch", type="episodic", created_at=_iso(1.5))
    _add(project, "e_old", "Write the migration notes", type="episodic", created_at=_iso(4))
    _add(
        project,
        "e_expired",
        "Expired open loop",
        type="episodic",
        ttl_policy="session",
        created_at=_iso(3),
    )
    _add(global_, "g_pref_low", "I prefer tabs", recall_count=1, created_at=_iso(5))
    _add(global_, "g_pref_high", "Prefer small PRs", recall_count=4, created_at=_iso(6))
    _add(global_, "g_pref_new", "We prefer squash merges", recall_count=1, created_at=_iso(1))
    _add(global_, "g_popular", "Popular global fact", recall_count=99, created_at=_iso(1))
    _add(global_, "g_pref_ignored", "Prefer ignored", recall_count=50, created_at=_iso(1))
    _add(
        global_,
        "g_pref_expired",
        "Prefer expired",
        recall_count=60,
        ttl_policy="session",
        created_at=_iso(2),
    )

    project.log_recall_event("s-old", "p_ignored_old", "ignored")
    project.log_recall_event("s-1", "p_ignored", "ignored")
    global_.log_recall_event("s-2", "g_pref_ignored", "ignored")


def _ids(refs: list[dict[str, Any]]) -> list[str]:
    return [ref["id"] for ref in refs]


def test_session_start_bundle_selection_honours_ttl_ignored_and_preferences(
    tmp_path: Path,
) -> None:
    engine = _engine(tmp_path)
    _seed(engine)

    bundle = build_session_start_bundle(
        engine.project_store, engine.global_store, touched_files=TOUCHED, max_tokens=4000
    )

    sections = bundle["sections"]
    assert sections["ignored_ids"] == ["g_pref_ignored", "p_ignored", "p_ignored_old"]
    assert _ids(sections["project_facts"]) == ["p_router", "p_router_name", "p_ttl_live", "p_new"]
    assert _ids(sections["global_preferences"]) == ["g_pref_high", "g_pref_new"]
    assert sections["open_loops"] == [
        "Finish the retry patch",
        "Write the migration notes",
    ]
    assert bundle["injected_ids"] == [
        "p_router",
        "p_router_name",
        "p_ttl_live",
        "p_new",
        "g_pref_high",
        "g_pref_new",
    ]
    assert "(provenance: session src-p_router turn 3 id:p_router)" in bundle["text"]
    assert "(provenance: session src-g_pref_high turn 3 id:g_pref_high)" in bundle["text"]
    assert_memory_invariants(engine)


def test_session_start_bundle_keeps_budget_with_hydrated_records(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _seed(engine)
    full = build_session_start_bundle(
        engine.project_store, engine.global_store, touched_files=TOUCHED, max_tokens=4000
    )
    header, open_loops_block = full["text"].split("\n\n")[:2]
    open_loops_only = estimate_tokens(header) + estimate_tokens(open_loops_block) + 2

    tight = build_session_start_bundle(
        engine.project_store,
        engine.global_store,
        touched_files=TOUCHED,
        max_tokens=open_loops_only,
    )

    assert estimate_tokens(tight["text"]) <= open_loops_only
    assert "## Open loops" in tight["text"]
    assert "## Project facts" not in tight["text"]
    assert tight["injected_ids"] == full["injected_ids"]
    assert_memory_invariants(engine)


def test_session_start_bundle_reads_full_rows_only_for_injected_ids(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _seed(engine)
    project, global_ = engine.project_store, engine.global_store
    assert project is not None

    with project.count_queries() as project_queries, global_.count_queries() as global_queries:
        bundle = build_session_start_bundle(project, global_, touched_files=TOUCHED)

    full_reads = [
        sql
        for sql in project_queries.statements + global_queries.statements
        if sql.startswith("SELECT * FROM memories")
    ]
    assert bundle["injected_ids"]
    assert full_reads, "selected records must be hydrated"
    assert all("WHERE id IN" in sql for sql in full_reads), full_reads
    assert_memory_invariants(engine)


def test_read_snapshot_pins_reads_until_the_block_ends(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    project = engine.project_store
    assert project is not None
    _add(project, "before", "Visible before the snapshot")
    writer = ScopeStore(project.scope_dir, scope="project", is_project=True)

    def _count() -> int:
        return int(project.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])

    try:
        with project.read_snapshot():
            assert _count() == 1
            _add(writer, "during", "Written by another connection mid-snapshot")
            assert _count() == 1
        assert not project.conn.in_transaction
        assert _count() == 2
    finally:
        writer.close()

    project.conn.execute("BEGIN")
    with project.read_snapshot():
        assert project.conn.in_transaction
    assert project.conn.in_transaction
    project.conn.execute("COMMIT")
    assert_memory_invariants(engine)
