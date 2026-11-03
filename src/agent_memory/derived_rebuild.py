"""Derived-only index rebuild used by conservative maintenance repair.

``memory doctor --fix`` needs to rebuild disposable SQLite state from canonical
Markdown without any of the canonical side effects that the normal
``ScopeStore.sync(rebuild=True)`` pass may perform (core-bullet retraction,
skill-script relocation, quarantine moves). This module owns that narrow
operation; :class:`~agent_memory.store.ScopeStore` exposes it as the
``rebuild_derived_state`` method via a module-level assignment, keeping the
persistence module under the repository's size budget.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .canonical_files import parse_canonical_text

if TYPE_CHECKING:  # pragma: no cover - avoids a runtime import cycle
    from .store import ScopeStore


def rebuild_derived_state(store: ScopeStore) -> dict[str, Any]:
    """Rebuild only disposable index/vector/link rows from canonical Markdown.

    Canonical Markdown, ``core.md`` and skill scripts are never rewritten,
    moved, quarantined or retracted. Scanner-positive unapproved payloads are
    still held out of the active index (their in-memory status becomes
    ``staged``), but the canonical file is left for the normal sync/review path
    to handle.

    Malformed files are skipped with a stable reason code instead of being
    parsed through the permissive everyday reader, which would invent IDs and
    timestamps. Duplicate canonical mirror paths keep their own ``file_index``
    rows so intentional skill mirrors are not reported as fresh drift right
    after a repair.
    """
    # Imported lazily: the store imports this module to expose the method.
    from .store import tokenize_entities_and_terms

    with store.conn:
        store.conn.execute("DELETE FROM memories")
        store.conn.execute("DELETE FROM file_index")
        store.conn.execute("DELETE FROM memories_fts")
        store.conn.execute("DELETE FROM entity_graph")
        store.conn.execute("DELETE FROM vector_embeddings")
        store.conn.execute("DELETE FROM memory_links")
        store.conn.execute("DELETE FROM memory_link_state")
        store.conn.execute("DELETE FROM memory_categories")

    indexed = 0
    embeddings_refreshed = 0
    safety_held = 0
    unindexable: list[dict[str, str]] = []
    for abs_path, rel in store._walk_markdown():
        try:
            text = abs_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            unindexable.append({"path": rel, "reason": "invalid_encoding"})
            continue
        except OSError:
            unindexable.append({"path": rel, "reason": "unreadable"})
            continue
        parsed = parse_canonical_text(text, rel_path=rel, path=abs_path)
        if parsed.record is None:
            unindexable.append({"path": rel, "reason": parsed.problem or "unparsable_record"})
            continue
        record = parsed.record
        store._redact_record_fields(record)
        prior_status = record.status
        if (
            store._apply_ingress_security(record)
            and record.status == "staged"
            and prior_status != "staged"
        ):
            safety_held += 1
        if not record.entities:
            auto_entities, _ = tokenize_entities_and_terms(f"{record.summary}\n{record.body}")
            record.entities = auto_entities
        prior_graph = store._entity_graph_state(record.id)
        store._replace_db_row(record)
        store._replace_fts_row(record)
        store._replace_file_index_row(record, abs_path, prune_previous=False)
        store._update_entity_graph(record, prior_graph)
        if store.refresh_embedding(record):
            embeddings_refreshed += 1
        indexed += 1

    links = store.refresh_memory_links(refresh_embeddings=False)
    # ``_replace_db_row`` maintains each record's category paths as it is
    # indexed, so the derived namespace is already consistent here.
    categories = store.conn.execute("SELECT COUNT(*) FROM memory_categories").fetchone()[0]
    return {
        "indexed": indexed,
        "embeddings_refreshed": embeddings_refreshed,
        "safety_held": safety_held,
        "unindexable": sorted(unindexable, key=lambda item: item["path"]),
        "links": links,
        "categories": int(categories),
    }


__all__ = ["rebuild_derived_state"]
