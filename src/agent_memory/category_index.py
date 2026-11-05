"""Derived category namespace index.

A record's ``categories`` frontmatter is canonical and keeps exactly what the
author typed. This module derives a second, disposable representation from it:
one row per *(record, path)* pair, with every ancestor path materialized and a
flag marking the record's own full path. That turns "which records live in the
``auth`` subtree?" into a single exact-match indexed lookup, so scoping a
search to a subtree costs one query instead of a scan over every record's
category list.

The table is derived state, like ``memory_links`` and ``entity_graph``: it is
rebuilt from canonical Markdown by ``sync(rebuild=True)``, by
``rebuild_derived_state`` (``memory doctor --fix``) and incrementally whenever a
record row is replaced. It never writes canonical bytes, and the same canonical
input always produces the same rows.

Reads are batched. Scoping a search is one indexed statement; listing a
namespace is one statement over a small derived table. Neither cost grows with
the number of records that carry categories, so a wide category tree cannot
introduce an N+1 loop.
"""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any

from .categories import category_depth, category_key, category_paths, subtree_matches

if TYPE_CHECKING:  # pragma: no cover - avoids a runtime import cycle
    from .store import ScopeStore

__all__ = [
    "category_namespace",
    "category_rows_for",
    "category_subtree_ids",
    "ensure_category_index_schema",
    "replace_category_index",
]


def ensure_category_index_schema(conn: sqlite3.Connection) -> None:
    """Create the derived category table and its path index if absent."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memory_categories (
            memory_id TEXT NOT NULL,
            path TEXT NOT NULL,
            leaf INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (memory_id, path)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_categories_path ON memory_categories(path)")


def _decode(raw: Any) -> list[Any]:
    """Decode a stored category column (JSON text, list, or empty)."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return list(raw)
    text = str(raw).strip()
    if not text or text in ("[]", "null"):
        return []
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return []
    return list(parsed) if isinstance(parsed, list) else []


def category_rows_for(memory_id: str, categories: Any) -> list[tuple[str, str, int]]:
    """Expand one record's categories into ``(id, path, leaf)`` index rows.

    Pure and transaction-free so callers that already hold a write transaction
    (``ScopeStore._replace_db_row``) can maintain the index without opening a
    nested one. ``leaf`` is 1 only for the record's own full path, which is what
    lets a namespace listing report records filed *directly* at a node.
    """
    leaves = {category_key(value) for value in _decode(categories) if category_key(value)}
    return [(memory_id, path, 1 if path in leaves else 0) for path in category_paths(leaves)]


def replace_category_index(store: ScopeStore) -> int:
    """Rebuild every derived category path for this scope from ``memories``.

    One batched read, one batched delete and chunked inserts, so the cost is a
    single pass over the scope. Deterministic for the same canonical input:
    paths are expanded and sorted per record.
    """
    ensure_category_index_schema(store.conn)
    rows = store.conn.execute("SELECT id, categories FROM memories").fetchall()
    payload: list[tuple[str, str, int]] = []
    for row in rows:
        memory_id = str(row["id"] if hasattr(row, "keys") else row[0])
        raw = row["categories"] if hasattr(row, "keys") else row[1]
        payload.extend(category_rows_for(memory_id, raw))
    with store.conn:
        store.conn.execute("DELETE FROM memory_categories")
        for start in range(0, len(payload), 500):
            store.conn.executemany(
                "INSERT OR REPLACE INTO memory_categories(memory_id, path, leaf) VALUES (?, ?, ?)",
                payload[start : start + 500],
            )
    return len(payload)


def category_subtree_ids(store: ScopeStore, prefix: str) -> set[str]:
    """Return the IDs of every record inside ``prefix``'s subtree.

    ``prefix`` is matched exactly against the materialized ancestor paths, so
    ``auth`` returns records filed under ``auth`` *and* ``auth/oauth``. An
    unknown or empty prefix returns an empty set rather than "everything", so a
    typo narrows a search to nothing instead of silently ignoring the scope.
    """
    wanted = category_key(prefix)
    if not wanted:
        return set()
    try:
        rows = store.conn.execute(
            "SELECT memory_id FROM memory_categories WHERE path = ?", (wanted,)
        ).fetchall()
    except sqlite3.Error:
        return set()
    return {str(row["memory_id"] if hasattr(row, "keys") else row[0]) for row in rows}


def category_namespace(store: ScopeStore, prefix: str | None = None) -> list[dict[str, Any]]:
    """List the category tree for one scope as sorted, countable nodes.

    Without ``prefix`` the whole namespace is listed; with one, only that
    subtree. Each node reports its path, depth, how many records are filed
    directly at it (``records``) and how many are anywhere inside it
    (``subtree_records``), so a caller can render a tree without a second query
    per node.

    One statement over a small derived table, filtered in Python: the subtree
    test is the same :func:`~agent_memory.categories.subtree_matches` predicate
    the rest of the system uses, so no ``LIKE`` pattern is ever built from
    caller input.
    """
    wanted = category_key(prefix) if prefix else ""
    if prefix and not wanted:
        return []
    rows = store.conn.execute("SELECT memory_id, path, leaf FROM memory_categories").fetchall()

    direct: dict[str, set[str]] = {}
    subtree: dict[str, set[str]] = {}
    for row in rows:
        path = str(row["path"] if hasattr(row, "keys") else row[1])
        if wanted and not subtree_matches(path, wanted):
            continue
        memory_id = str(row["memory_id"] if hasattr(row, "keys") else row[0])
        leaf = int(row["leaf"] if hasattr(row, "keys") else row[2])
        subtree.setdefault(path, set()).add(memory_id)
        if leaf:
            direct.setdefault(path, set()).add(memory_id)

    return [
        {
            "path": path,
            "depth": category_depth(path),
            "records": len(direct.get(path, ())),
            "subtree_records": len(subtree[path]),
        }
        for path in sorted(subtree)
    ]
