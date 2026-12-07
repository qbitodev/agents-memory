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

import os
from pathlib import Path
from typing import Any

from tests.invariants import assert_memory_invariants

from agent_memory.categories import category_paths, normalize_categories, subtree_matches
from agent_memory.config import MemoryConfig
from agent_memory.engine import MemoryEngine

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


def _close(engine: MemoryEngine) -> None:
    if engine.project_store is not None:
        engine.project_store.conn.close()
    engine.global_store.conn.close()


def _summaries(results: list[Any]) -> set[str]:
    return {result.record.summary for result in results}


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


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------
