"""Read-only memory-graph inspection with scope-safe diagnostics.

``memory graph [id]`` (and :meth:`MemoryEngine.graph`) reports the derived
``memory_links`` rows for one memory, or a per-scope summary when no ID is
given. Each relationship carries its direction, relation, origin
(explicit/automatic), via (frontmatter/wikilink/evolution/embedding), automatic
score/backend identity and dangling status. Authored links that do not resolve
stay visible as diagnostics but are never traversal candidates.

Inspection never edits canonical Markdown. It may reconcile the disposable
SQLite index (the same sync that retrieval performs) so external Markdown
edits are visible, but it does not approve, rewrite or author any record. The
optional ``record_recommendations`` flag is the one explicit mutation: it
appends bounded, redacted neighbor recommendations to the inspected record's
own ``evolution`` history, never to a neighbor's file.

Node projections deliberately exclude ``body``, revision snapshots and pending
proposal content, so graph metadata cannot leak unselected or unapproved text.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from .memory_evolution import (
    bounded_evolution_entries,
    record_evolution_recommendations,
)
from .models import MemoryRecord

if TYPE_CHECKING:  # pragma: no cover - avoids a runtime import cycle
    from .engine import MemoryEngine
    from .store import ScopeStore

_SCOPES = ("project", "global", "all")
_DIRECTIONS = ("in", "out", "both")
_SUMMARY_LIMIT = 160
_DANGLING_SUMMARY_LIMIT = 50


def _summary_projection(record: MemoryRecord) -> str:
    summary = record.summary.strip().replace("\n", " ")
    if len(summary) > _SUMMARY_LIMIT:
        return summary[: _SUMMARY_LIMIT - 1] + "…"
    return summary


def _space_projection(store: ScopeStore) -> dict[str, Any] | None:
    space = store.current_embedding_space()
    return space.to_dict() if space is not None else None


def _edge_projection(row: dict[str, Any], memory_id: str) -> dict[str, Any]:
    outgoing = row["source_id"] == memory_id
    return {
        "peer_id": row["target_id"] if outgoing else row["source_id"],
        "direction": "out" if outgoing else "in",
        "relation": row["relation"],
        "origin": row["origin"],
        "via": row["via"],
        "score": row["score"],
        "backend": row["backend"],
        "model": row["model"],
        "dimensions": row["dimensions"],
        "algorithm": row["algorithm"],
        "dangling": bool(row["dangling"]),
        "valid_from": row.get("valid_from"),
        "valid_to": row.get("valid_to"),
        "invalidated_reason": row.get("invalidated_reason"),
    }


def _recommendation_projection(store: ScopeStore, memory_id: str) -> list[dict[str, Any]]:
    recommendations: list[dict[str, Any]] = []
    for row in store.get_automatic_neighbors(memory_id):
        recommendations.append(
            {
                "target_id": row["target_id"],
                "relation": row["relation"],
                "origin": row["origin"],
                "via": row["via"],
                "score": row["score"],
                "backend": row["backend"],
                "model": row["model"],
                "dimensions": row["dimensions"],
                "algorithm": row["algorithm"],
            }
        )
    return recommendations


def _inspect_node(
    store: ScopeStore,
    record: MemoryRecord,
    *,
    direction: str,
) -> dict[str, Any]:
    edges: list[dict[str, Any]] = []
    dangling: list[dict[str, Any]] = []
    for row in store.get_memory_links(
        record.id,
        direction=direction,
        include_dangling=True,
    ):
        projected = _edge_projection(row, record.id)
        if projected["dangling"]:
            dangling.append(projected)
        else:
            edges.append(projected)

    edges.sort(
        key=lambda edge: (
            edge["direction"],
            edge["origin"],
            edge["peer_id"],
            edge["relation"],
        )
    )
    dangling.sort(key=lambda edge: (edge["peer_id"], edge["relation"], edge["origin"]))

    return {
        "id": record.id,
        "scope": store.scope,
        "type": record.type,
        "status": record.status,
        "valid_from": record.valid_from,
        "valid_to": record.valid_to,
        "level": record.level,
        "summary": _summary_projection(record),
        "pending": record.pending_amendment is not None,
        "has_history": bool(record.revisions),
        "space": _space_projection(store),
        "edges": edges,
        "dangling": dangling,
        "recommendations": _recommendation_projection(store, record.id),
        "evolution": bounded_evolution_entries(record),
    }


def _scope_summary(store: ScopeStore) -> dict[str, Any]:
    status = store.link_status()
    dangling_rows = store.get_dangling_memory_links()[:_DANGLING_SUMMARY_LIMIT]
    return {
        "space": status["space"],
        "origins": status["origins"],
        "edges": sum(int(count) for count in status["origins"].values()),
        "dangling": status["dangling"],
        "dangling_links": [
            {
                "source_id": row["source_id"],
                "target_id": row["target_id"],
                "relation": row["relation"],
                "origin": row["origin"],
                "via": row["via"],
            }
            for row in dangling_rows
        ],
    }


def inspect_memory_graph(
    engine: MemoryEngine,
    memory_id: str | None = None,
    *,
    scope: Literal["project", "global", "all"] = "all",
    direction: Literal["in", "out", "both"] = "both",
    record_recommendations: bool = False,
) -> dict[str, Any]:
    """Inspect derived graph state without canonical edits.

    ``scope="project"`` with no configured project scope is an explicit error
    rather than a silent global fallback. With an ID, the same ID in both
    scopes yields one node per scope so direction and edges stay scope-local.
    """
    if scope not in _SCOPES:
        return {"ok": False, "error": "invalid_scope", "scope": scope}
    if direction not in _DIRECTIONS:
        return {"ok": False, "error": "invalid_direction", "direction": direction}
    if record_recommendations and not memory_id:
        return {"ok": False, "error": "missing_id"}

    if scope == "project" and engine.project_store is None:
        return {"ok": False, "error": "project_scope_unavailable", "scope": "project"}

    stores = engine.active_stores(scope)
    for store in stores:
        store.sync()

    if memory_id is None:
        return {
            "ok": True,
            "scopes": {store.scope: _scope_summary(store) for store in stores},
        }

    nodes: list[dict[str, Any]] = []
    for store in stores:
        record = store.get_record(memory_id)
        if record is None:
            continue
        if record_recommendations:
            outcome = record_evolution_recommendations(store, memory_id)
            if not outcome.get("ok"):
                return {**outcome, "nodes": nodes}
            refreshed = store.get_record(memory_id)
            if refreshed is None:
                continue
            record = refreshed
        nodes.append(_inspect_node(store, record, direction=direction))

    if not nodes:
        return {"ok": False, "error": "not_found", "id": memory_id}
    return {
        "ok": True,
        "id": memory_id,
        "direction": direction,
        "nodes": nodes,
    }
