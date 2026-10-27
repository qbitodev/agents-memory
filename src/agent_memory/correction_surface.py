"""Public correction surface shared by the engine, CLI and MCP server.

The guarded transitions themselves live in :mod:`agent_memory.corrections`.
This module adds the user-facing part: resolving a target from an exact ID or
a query that matches exactly one eligible record, deciding the error to return
when resolution is not unique, and forwarding an ``amend`` or ``supersede``
request while keeping the response safe for public serialization.

Resolution rules
----------------
* An exact memory ID always wins over query matching.
* The same ID in both scopes is ambiguous unless the caller names a scope.
* A query must match exactly one eligible record across the candidate scopes.
  Matching is deterministic (case-insensitive phrase or full token-set
  containment) and never picks the top-ranked search result.
* An explicit ``project`` scope that does not exist is an error; it never
  falls back to the global scope.

Only active canonical content is considered for matching, so a pending
proposal or a historical revision can never be targeted accidentally.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal

from agent_memory.corrections import amend_record, supersede_record
from agent_memory.eligibility import is_eligible
from agent_memory.models import TRUST_LEVELS, MemoryRecord, MemoryScope, TrustLevel
from agent_memory.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - avoids a runtime import cycle
    from agent_memory.engine import MemoryEngine
    from agent_memory.store import ScopeStore

__all__ = [
    "CorrectMode",
    "correct_memory",
    "resolve_correction_target",
]

CorrectMode = Literal["amend", "supersede"]

_TEXT_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_AMBIGUOUS_CANDIDATE_LIMIT = 10


def _failure(code: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": code, **extra}


def _normalize(text: str) -> str:
    return " ".join(str(text or "").casefold().split())


def _query_tokens(text: str) -> set[str]:
    return {token.casefold() for token in _TEXT_TOKEN_RE.findall(str(text or ""))}


def _record_tokens(record: MemoryRecord) -> set[str]:
    parts = [record.summary, record.body, *[str(entity) for entity in record.entities]]
    return _query_tokens("\n".join(parts))


def _candidate_payload(store: ScopeStore, record: MemoryRecord) -> dict[str, Any]:
    """Publicly safe identifying metadata for an ambiguity error."""
    return {"id": record.id, "scope": store.scope, "type": record.type}


def _bounded_candidates(matches: list[tuple[ScopeStore, MemoryRecord]]) -> dict[str, Any]:
    ordered = sorted(matches, key=lambda pair: (str(pair[0].scope), pair[1].id))
    payload: dict[str, Any] = {
        "candidate_count": len(ordered),
        "candidates": [
            _candidate_payload(store, record)
            for store, record in ordered[:_AMBIGUOUS_CANDIDATE_LIMIT]
        ],
    }
    if len(ordered) > _AMBIGUOUS_CANDIDATE_LIMIT:
        payload["truncated"] = True
    return payload


def _stores_for_scope(
    engine: MemoryEngine, scope: MemoryScope | None
) -> tuple[list[ScopeStore] | None, dict[str, Any] | None]:
    if scope is not None and scope not in ("project", "global"):
        return None, _failure("invalid_scope", scope=str(scope))
    if scope == "project":
        if engine.project_store is None:
            return None, _failure(
                "project_scope_unavailable",
                scope="project",
                detail="no project scope is configured; refusing to use the global scope",
            )
        return [engine.project_store], None
    if scope == "global":
        return [engine.global_store], None
    stores: list[ScopeStore] = []
    if engine.project_store is not None:
        stores.append(engine.project_store)
    stores.append(engine.global_store)
    return stores, None


def _record_matches(record: MemoryRecord, normalized_query: str, tokens: set[str]) -> bool:
    if not normalized_query:
        return False
    if len(normalized_query) >= 3 and normalized_query in _normalize(
        "\n".join([record.summary, record.body, *[str(entity) for entity in record.entities]])
    ):
        return True
    return bool(tokens) and tokens.issubset(_record_tokens(record))


def resolve_correction_target(
    engine: MemoryEngine,
    target: str,
    scope: MemoryScope | None = None,
) -> tuple[ScopeStore | None, MemoryRecord | None, dict[str, Any] | None]:
    """Resolve an exact ID or uniquely matching query without guessing.

    Returns ``(store, record, None)`` on success and ``(None, None, error)``
    on failure. Resolution reads canonical/index state but never mutates it.
    """
    raw = str(target or "").strip()
    if not raw:
        return None, None, _failure("missing_target")

    stores, error = _stores_for_scope(engine, scope)
    if error is not None or stores is None:
        return None, None, error or _failure("invalid_scope")

    exact: list[tuple[ScopeStore, MemoryRecord]] = []
    for store in stores:
        record = store.get_record(raw)
        if record is not None:
            exact.append((store, record))
    if exact:
        if len(exact) > 1:
            return (
                None,
                None,
                _failure(
                    "ambiguous_scope",
                    reason="cross_scope_id_collision",
                    scopes=sorted({str(store.scope) for store, _ in exact}),
                    **_bounded_candidates(exact),
                ),
            )
        return exact[0][0], exact[0][1], None

    normalized = _normalize(raw)
    tokens = _query_tokens(raw)
    matches: list[tuple[ScopeStore, MemoryRecord]] = []
    for store in stores:
        try:
            records = store.list_records()
        except Exception:  # pragma: no cover - defensive for maintenance contexts
            records = []
        for record in records or []:
            if not isinstance(record, MemoryRecord) or not is_eligible(record):
                continue
            if _record_matches(record, normalized, tokens):
                matches.append((store, record))

    if not matches:
        return None, None, _failure("target_not_found", target=redact_secrets(raw))
    if len(matches) > 1:
        return (
            None,
            None,
            _failure(
                "ambiguous_target",
                target=redact_secrets(raw),
                **_bounded_candidates(matches),
            ),
        )
    store, record = matches[0]
    return store, record, None


def _content_payload(
    *,
    summary: str | None,
    body: str | None,
    content: str | None,
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    if content is not None and summary is not None:
        return (
            None,
            None,
            _failure(
                "conflicting_content",
                detail="pass either positional content or --summary/--body, not both",
            ),
        )
    if content is not None and body is not None and str(body).strip():
        return (
            None,
            None,
            _failure(
                "conflicting_content",
                detail="pass either positional content or --body, not both",
            ),
        )
    if summary is not None:
        summary_line = str(summary).strip().lstrip("#").strip()
        if not summary_line:
            return None, None, _failure("missing_content")
        return summary_line, body, None
    if content is None and body is None and summary is None:
        # Partial patch: no content change; caller resolves existing values.
        return None, None, None
    if content is not None:
        lines = [line for line in str(content).strip().splitlines() if line.strip()]
        if not lines:
            return None, None, _failure("missing_content")
        summary_line = lines[0].lstrip("#").strip()
        if not summary_line:
            return None, None, _failure("missing_content")
        return summary_line, "\n".join(lines[1:]).strip(), None
    # body-only patch
    if body is not None:
        return None, body, None
    return None, None, _failure("missing_content")


def _preserved_trust(predecessor: TrustLevel, requested: TrustLevel) -> TrustLevel:
    """Never upgrade provenance trust while creating a new-ID replacement."""
    order = {level: index for index, level in enumerate(TRUST_LEVELS)}
    requested_rank = order.get(requested, len(TRUST_LEVELS) - 1)
    predecessor_rank = order.get(predecessor, len(TRUST_LEVELS) - 1)
    if predecessor_rank > requested_rank:
        return predecessor
    return requested


def correct_memory(
    engine: MemoryEngine,
    target: str,
    *,
    mode: CorrectMode = "amend",
    scope: MemoryScope | None = None,
    content: str | None = None,
    summary: str | None = None,
    body: str | None = None,
    entities: list[str] | None = None,
    categories: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    reason: str = "",
    actor: str = "user",
    session_id: str = "manual",
    agent: str = "cli",
    trust: TrustLevel = "user",
) -> dict[str, Any]:
    """Amend a record in place or supersede it with a new ID."""
    if mode not in ("amend", "supersede"):
        return _failure("invalid_mode", mode=str(mode))

    store, record, resolution_error = resolve_correction_target(engine, target, scope)
    if resolution_error is not None or store is None or record is None:
        return resolution_error or _failure("target_not_found")

    summary_text, body_text, content_error = _content_payload(
        summary=summary, body=body, content=content
    )
    if content_error is not None:
        return content_error
    if summary_text is None:
        summary_text = record.summary
    if body_text is None:
        body_text = record.body

    effective_entities = (
        list(dict.fromkeys(entities)) if entities is not None else list(record.entities)
    )
    effective_categories = (
        list(dict.fromkeys(categories)) if categories is not None else list(record.categories)
    )
    effective_metadata = metadata if metadata is not None else dict(record.metadata)
    base = {
        "mode": mode,
        "scope": store.scope,
        "target_id": record.id,
        "query_resolved": str(target).strip() != record.id,
    }

    if mode == "amend":
        result = amend_record(
            store,
            record.id,
            summary=summary_text,
            body=body_text,
            entities=effective_entities,
            categories=effective_categories,
            metadata=effective_metadata,
            reason=reason,
            actor=actor,
            session_id=session_id,
        )
        return {**result, **base}

    result = supersede_record(
        store,
        record.id,
        summary=summary_text,
        body=body_text,
        entities=effective_entities,
        categories=effective_categories,
        metadata=effective_metadata,
        reason=reason,
        actor=actor,
        session_id=session_id,
        agent=agent,
        trust=_preserved_trust(record.source.trust, trust),
    )
    merged = {**result, **base}
    if result.get("ok") and result.get("id"):
        merged["memory_id"] = result.get("id")
    return merged
