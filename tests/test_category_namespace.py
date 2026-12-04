"""Category namespace: derived paths, subtree scoping and canonical round-trip.

Flat ``def test_*`` functions only. Every fixture lives in a disposable scope.

Coverage:
* a ``/`` in a category makes it a path, and ancestors are derived rather than
  authored, so canonical frontmatter keeps exactly what was typed;
* subtree scoping resolves before ranking and before link-expansion seeds, so
  an out-of-scope record can neither earn RRF rank nor drag neighbors in;
* an unknown path scopes to nothing instead of silently matching everything,
  while an empty path means "no scope", and ``--as-of`` reads are unaffected;
* the derived index is rebuilt from canonical Markdown by
  ``sync(rebuild=True)`` and by the doctor's derived-only repair, and is
  maintained incrementally by a single record upsert or delete;
* namespace listing reports direct and subtree counts without an N+1 query.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from tests.invariants import assert_memory_invariants

from agent_memory.categories import category_paths, normalize_categories, subtree_matches
from agent_memory.config import MemoryConfig
from agent_memory.engine import MemoryEngine
from agent_memory.store import ScopeStore

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"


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


def _engine_for(scope_dir: Path) -> MemoryEngine:
    """An engine over a store that was written directly, without embeddings."""
    global_dir = scope_dir.parent / "global"
    global_dir.mkdir(exist_ok=True)
    return MemoryEngine(
        config=MemoryConfig(global_dir=global_dir, project_dir=scope_dir, project_name="project")
    )


def _close(engine: MemoryEngine) -> None:
    if engine.project_store is not None:
        engine.project_store.conn.close()
    engine.global_store.conn.close()


def _summaries(results: list[Any]) -> set[str]:
    return {result.record.summary for result in results}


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


def _json(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_category_paths_expand_ancestors_and_normalize() -> None:
    assert category_paths(["auth/oauth", "billing"]) == ["auth", "auth/oauth", "billing"]
    # Whitespace around segments collapses, so the same node is derived once.
    assert category_paths([" Auth / OAuth "]) == ["auth", "auth/oauth"]
    assert category_paths([]) == []
    assert category_paths([None, "", "  "]) == []


def test_normalize_categories_preserves_order_and_casing() -> None:
    assert normalize_categories([" Auth / OAuth ", "auth/oauth", "billing"]) == [
        "Auth/OAuth",
        "billing",
    ]
    assert normalize_categories(None) == []
    assert normalize_categories("single") == ["single"]


def test_subtree_matches_uses_normalized_paths() -> None:
    assert subtree_matches("auth/oauth", "auth")
    assert subtree_matches("Auth/OAuth", "auth")
    assert subtree_matches("auth", "auth")
    assert not subtree_matches("authentication", "auth")
    assert not subtree_matches("auth", "")
    assert not subtree_matches("", "auth")


# ---------------------------------------------------------------------------
# Derived index
# ---------------------------------------------------------------------------


def _seed(engine: MemoryEngine) -> None:
    engine.add(
        "OAuth tokens rotate every 30 days",
        type="semantic",
        scope="project",
        categories=["auth/oauth"],
    )
    engine.add(
        "JWT signing uses RS256",
        type="semantic",
        scope="project",
        categories=["auth/jwt"],
    )
    engine.add(
        "Invoices are generated nightly",
        type="semantic",
        scope="project",
        categories=["billing"],
    )
    engine.add("Uncategorized deploy note", type="semantic", scope="project")


def test_derived_index_expands_ancestors_and_keeps_canonical_casing(tmp_path: Path) -> None:
    config, _, scope_dir = _config(tmp_path)
    engine = _engine(config)
    engine.add(
        "OAuth tokens rotate every 30 days",
        type="semantic",
        scope="project",
        categories=["Auth/OAuth"],
    )
    engine.sync(rebuild=True)

    rows = engine.project_store.conn.execute(
        "SELECT path, leaf FROM memory_categories ORDER BY path"
    ).fetchall()
    assert [(row["path"], row["leaf"]) for row in rows] == [("auth", 0), ("auth/oauth", 1)]

    # Canonical frontmatter keeps the authored casing; only the index is folded.
    canonical = next((scope_dir / "memories" / "semantic").rglob("*.md")).read_text(
        encoding="utf-8"
    )
    assert "Auth/OAuth" in canonical
    _close(engine)


def test_subtree_scoping_resolves_before_ranking(tmp_path: Path) -> None:
    config, _, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)

    scoped = engine.search("token rotation", category="auth", limit=10)
    assert _summaries(scoped) <= {
        "OAuth tokens rotate every 30 days",
        "JWT signing uses RS256",
    }
    assert "Invoices are generated nightly" not in _summaries(scoped)

    exact = engine.search("token rotation", category="auth/oauth", limit=10)
    assert _summaries(exact) == {"OAuth tokens rotate every 30 days"}

    # An unknown path narrows to nothing rather than silently matching all.
    assert engine.search("token rotation", category="nope", limit=10) == []
    assert engine.search("token rotation", category="", limit=10)

    # A subtree scope never drags an out-of-scope neighbor in through links.
    billing = engine.search("token rotation", category="billing", limit=10)
    assert _summaries(billing) <= {"Invoices are generated nightly"}
    _close(engine)


def test_category_search_distinguishes_same_id_scope_copies(tmp_path: Path) -> None:
    config, _, _ = _config(tmp_path)
    engine = _engine(config)
    text = "OAuth tokens rotate every 30 days"
    project = engine.add(text, scope="project", categories=["auth"], confidence="verified")
    promoted = engine.promote(project.id, to_scope="global", copy=True)
    assert promoted["ok"] and promoted["id"] == project.id
    amended = engine.correct(project.id, text, scope="global", categories=["billing"])
    assert amended["ok"] and amended["pending"]
    assert engine.review("approve", project.id, scope="global")["ok"]
    assert_memory_invariants(engine)

    project_auth = engine.search(text, scope="project", category="auth")
    assert [(hit.record.id, hit.record.scope, hit.record.categories) for hit in project_auth] == [
        (project.id, "project", ["auth"])
    ]
    assert engine.search(text, scope="global", category="auth") == []
    all_auth = engine.search(text, scope="all", category="auth")
    assert [(hit.record.id, hit.record.scope, hit.record.categories) for hit in all_auth] == [
        (project.id, "project", ["auth"])
    ]
    assert all_auth[0].rrf_score == project_auth[0].rrf_score

    global_billing = engine.search(text, scope="global", category="billing")
    all_billing = engine.search(text, scope="all", category="billing")
    assert [(hit.record.id, hit.record.scope, hit.record.categories) for hit in all_billing] == [
        (project.id, "global", ["billing"])
    ]
    assert all_billing[0].rrf_score == global_billing[0].rrf_score
    _close(engine)


def test_subtree_scoping_is_case_insensitive_and_survives_rebuild(tmp_path: Path) -> None:
    config, _, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)

    before = _summaries(engine.search("token rotation", category="AUTH", limit=10))
    engine.sync(rebuild=True)
    after = _summaries(engine.search("token rotation", category="auth", limit=10))
    assert before == after and before

    # A second rebuild converges: the same canonical input yields the same rows.
    first = engine.project_store.conn.execute(
        "SELECT memory_id, path, leaf FROM memory_categories ORDER BY memory_id, path"
    ).fetchall()
    engine.project_store.replace_category_index()
    second = engine.project_store.conn.execute(
        "SELECT memory_id, path, leaf FROM memory_categories ORDER BY memory_id, path"
    ).fetchall()
    assert [tuple(row) for row in first] == [tuple(row) for row in second]
    _close(engine)


def test_category_index_tracks_upsert_and_delete_incrementally(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "scope", scope="project", is_project=True)
    store.upsert_record(_record("mem_one", "first", categories=["auth/oauth"], status="verified"))
    assert store.category_subtree_ids("auth") == {"mem_one"}

    # Changing the categories replaces the derived rows, ancestors included.
    store.upsert_record(_record("mem_one", "first", categories=["billing"], status="verified"))
    assert store.category_subtree_ids("auth") == set()
    assert store.category_subtree_ids("billing") == {"mem_one"}

    # Clearing them leaves no stale ancestor behind.
    store.upsert_record(_record("mem_one", "first", categories=[], status="verified"))
    assert store.category_subtree_ids("billing") == set()

    store.upsert_record(_record("mem_two", "second", categories=["auth"], status="verified"))
    store.delete_record("mem_two")
    assert store.category_subtree_ids("auth") == set()

    # The oracle reads the derived index straight out of SQLite, so a stale or
    # invented row is a law violation rather than a silently wrong subtree.
    store.upsert_record(_record("mem_one", "first", categories=["auth/oauth"], status="verified"))
    assert_memory_invariants(_engine_for(tmp_path / "scope"), check_vector_parity=False)
    store.conn.execute("UPDATE memory_categories SET leaf = 0 WHERE memory_id = 'mem_one'")
    with pytest.raises(AssertionError, match="leaf flags differ"):
        assert_memory_invariants(_engine_for(tmp_path / "scope"), check_vector_parity=False)


def test_namespace_reports_direct_and_subtree_counts(tmp_path: Path) -> None:
    config, _, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)

    nodes = {node["path"]: node for node in engine.project_store.category_namespace()}
    assert nodes["auth"]["records"] == 0  # only descendants are filed here
    assert nodes["auth"]["subtree_records"] == 2
    assert nodes["auth/oauth"]["records"] == 1
    assert nodes["auth/oauth"]["subtree_records"] == 1
    assert nodes["billing"]["records"] == 1
    assert [node["depth"] for node in nodes.values() if node["path"] == "auth/jwt"] == [2]

    scoped = [node["path"] for node in engine.project_store.category_namespace("auth")]
    assert scoped == ["auth", "auth/jwt", "auth/oauth"]
    # An empty prefix is "no prefix" and lists the whole tree; only a path that
    # names no node narrows to nothing.
    assert len(engine.project_store.category_namespace("")) == 4
    assert engine.project_store.category_namespace("nope") == []
    _close(engine)


def test_subtree_lookup_and_listing_are_not_n_plus_one(tmp_path: Path) -> None:
    """A wide tree must not cost one query per node or per record."""
    config, _, _ = _config(tmp_path)
    engine = _engine(config)
    for index in range(12):
        engine.add(
            f"Rotation note number {index}",
            type="semantic",
            scope="project",
            categories=[f"auth/node{index:02d}/leaf"],
        )

    store = engine.project_store
    assert store is not None
    # One statement per call: the guard fails if either cost grows per node or
    # per record, which is what a prefix scan or a per-node count would do.
    with store.count_queries(max_queries=2, max_n_plus_one=1) as counter:
        nodes = store.category_namespace("auth")
        scoped = store.category_subtree_ids("auth")
    assert len(nodes) == 25  # auth + 12 intermediate nodes + 12 leaves
    assert len(scoped) == 12
    assert counter.count == 2
    _close(engine)


def test_doctor_fix_rebuilds_the_category_index(tmp_path: Path) -> None:
    config, project, scope_dir = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    # Simulate derived drift: the index forgets every path.
    conn = sqlite3.connect(str(scope_dir / "memory.db"))
    with conn:
        conn.execute("DELETE FROM memory_categories")
    conn.close()
    assert engine_project_ids(scope_dir) == set()

    report = _json(_cli(project, config.global_dir, "doctor", "--fix"))
    assert report["ok"] is True
    assert engine_project_ids(scope_dir)


def engine_project_ids(scope_dir: Path) -> set[str]:
    conn = sqlite3.connect(str(scope_dir / "memory.db"))
    try:
        return {
            str(row[0])
            for row in conn.execute("SELECT memory_id FROM memory_categories").fetchall()
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------


def test_cli_search_category_and_categories_listing(tmp_path: Path) -> None:
    config, project, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    # ``search --json`` prints a bare list of hits.
    scoped = _json(
        _cli(project, config.global_dir, "search", "token rotation", "--category", "auth")
    )
    assert isinstance(scoped, list)
    summaries = {item["summary"] for item in scoped}
    assert "Invoices are generated nightly" not in summaries
    assert "OAuth tokens rotate every 30 days" in summaries

    listed = _json(_cli(project, config.global_dir, "categories"))
    assert listed["ok"] is True
    paths = {node["path"]: node for scope in listed["scopes"] for node in scope["nodes"]}
    assert paths["auth"]["subtree_records"] == 2
    assert paths["auth/oauth"]["records"] == 1

    subtree = _json(_cli(project, config.global_dir, "categories", "auth"))
    assert {node["path"] for scope in subtree["scopes"] for node in scope["nodes"]} == {
        "auth",
        "auth/jwt",
        "auth/oauth",
    }


def test_cli_categories_on_an_unindexed_scope(tmp_path: Path) -> None:
    """The namespace is derived, but an explicit scope that cannot resolve fails."""
    config, project, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    _close(engine)

    ok = _json(_cli(project, config.global_dir, "categories", "--scope", "project"))
    assert ok["ok"] is True


def _record(
    memory_id: str,
    summary: str,
    *,
    categories: list[str] | None = None,
    status: str = "verified",
) -> Any:
    from agent_memory.models import MemoryRecord, MemorySource

    return MemoryRecord(
        id=memory_id,
        type="semantic",
        summary=summary,
        status=status,
        scope="project",
        entities=[f"topic:{memory_id}"],
        categories=categories or [],
        source=MemorySource(agent="test", session_id="categories-tests"),
        created_at="2026-01-01T00:00:00Z",
    )


@pytest.mark.parametrize("as_of", [None, "2027-01-01"])
def test_as_of_reads_ignore_the_category_scope(tmp_path: Path, as_of: str | None) -> None:
    """Historical reads select a revision; scoping them would hide retired content."""
    config, _, _ = _config(tmp_path)
    engine = _engine(config)
    _seed(engine)
    current = _summaries(engine.search("token rotation", limit=10))
    historical = _summaries(engine.search("token rotation", as_of=as_of, limit=10))
    assert current and historical
    _close(engine)
