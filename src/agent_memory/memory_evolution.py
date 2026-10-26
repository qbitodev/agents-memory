"""Bounded, redacted evolution recommendations owned by one canonical record.

An explicit write/evolution action (``memory graph <id>
--record-recommendations``) may persist a short list of automatic-neighbor
suggestions in the *inspected* record's ``evolution`` frontmatter. Only that
owning record's Markdown is rewritten: authored links are preserved verbatim
and neighbor files are never touched, so a suggestion cannot rewrite unrelated
memory content.

Recommendations carry IDs, relations, scores and the effective embedding
backend only. They never embed summaries, bodies, pending proposals or
historical revisions. Repeated recording replaces the previously generated
recommendation set instead of growing it, keeping the canonical history bounded.
Plain reads, searches, syncs and rebuilds never call this module, so they cannot
manufacture authored history.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .eligibility import is_eligible
from .models import MemoryRecord, utc_now_iso
from .redaction import redact_structure

if TYPE_CHECKING:  # pragma: no cover - avoids a runtime import cycle
    from .store import ScopeStore

EVOLUTION_RECOMMENDATION_LIMIT = 3
"""Maximum automatic-neighbor recommendations retained per record."""

EVOLUTION_RELATION = "recommends"
"""Relation recorded for generated evolution recommendations."""

EVOLUTION_DISPLAY_LIMIT = 20
"""Maximum evolution entries included in graph inspection output."""

_EVOLUTION_REASON_LIMIT = 280


def _recommendation_entries(record_id: str, store: ScopeStore, at: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for row in store.get_automatic_neighbors(record_id)[:EVOLUTION_RECOMMENDATION_LIMIT]:
        score = row.get("score")
        entries.append(
            {
                "target": str(row["target_id"]),
                "relation": EVOLUTION_RELATION,
                "score": round(float(score), 6) if score is not None else None,
                "backend": row.get("backend"),
                "at": at,
            }
        )
    redacted = redact_structure(entries)
    return list(redacted) if isinstance(redacted, list) else []


def _same_recommendations(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> bool:
    def _key(entries: list[dict[str, Any]]) -> list[tuple[Any, Any, Any, Any]]:
        return sorted(
            (
                entry.get("target"),
                entry.get("relation"),
                entry.get("score"),
                entry.get("backend"),
            )
            for entry in entries
        )

    return _key(left) == _key(right)


def record_evolution_recommendations(
    store: ScopeStore,
    memory_id: str,
    *,
    at: str | None = None,
) -> dict[str, Any]:
    """Record the owning record's bounded automatic-neighbor recommendations.

    The target must exist and be currently eligible. Staged/quarantined,
    archived and superseded records are refused so a recommendation write
    cannot change review state or resurrect a retired record. If the record
    has no automatic neighbors, nothing is written.
    """
    record = store.get_record(memory_id)
    if record is None:
        return {"ok": False, "error": "not_found", "id": memory_id}
    if not is_eligible(record):
        return {
            "ok": False,
            "error": "ineligible",
            "id": memory_id,
            "status": record.status,
        }

    timestamp = at or utc_now_iso()
    generated = _recommendation_entries(record.id, store, timestamp)
    if not generated:
        return {
            "ok": True,
            "id": record.id,
            "scope": record.scope,
            "recorded": [],
            "changed": False,
        }

    authored = [
        dict(entry)
        for entry in (record.evolution or [])
        if isinstance(entry, dict) and entry.get("relation") != EVOLUTION_RELATION
    ]
    previous = [
        dict(entry)
        for entry in (record.evolution or [])
        if isinstance(entry, dict) and entry.get("relation") == EVOLUTION_RELATION
    ]
    if len(previous) == len(generated) and _same_recommendations(previous, generated):
        return {
            "ok": True,
            "id": record.id,
            "scope": record.scope,
            "recorded": previous,
            "changed": False,
        }

    record.evolution = [*authored, *generated]
    saved = store.upsert_record(record)
    return {
        "ok": True,
        "id": saved.id,
        "scope": saved.scope,
        "recorded": generated,
        "changed": True,
        "rel_path": saved.rel_path,
    }


def bounded_evolution_entries(
    record: MemoryRecord,
    *,
    limit: int = EVOLUTION_DISPLAY_LIMIT,
) -> list[dict[str, Any]]:
    """Return a redacted, size-bounded projection of authored evolution history.

    Only known metadata keys are exposed; free-form reasons are truncated and
    redacted. No record content, body, pending proposal or revision snapshot is
    read here, so graph metadata cannot leak unselected text.
    """
    allowed = ("target", "id", "from", "relation", "reason", "at", "score", "backend")
    entries: list[dict[str, Any]] = []
    for entry in (record.evolution or [])[-max(1, int(limit)) :]:
        if not isinstance(entry, dict):
            continue
        projected: dict[str, Any] = {}
        for key in allowed:
            if key not in entry:
                continue
            value = entry[key]
            if isinstance(value, str) and len(value) > _EVOLUTION_REASON_LIMIT:
                value = value[:_EVOLUTION_REASON_LIMIT]
            projected[key] = value
        if projected:
            entries.append(projected)
    redacted = redact_structure(entries)
    return list(redacted) if isinstance(redacted, list) else []
