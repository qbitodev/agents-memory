"""Read-only vault statistics for ``memory stats`` / ``memory_stats``.

Counts come from the derived SQLite index after a sync, so they reflect the
canonical Markdown. Nothing here mutates a store.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from agent_memory.eligibility import expiry_has_elapsed
from agent_memory.embeddings import jaccard_from_sets, jaccard_token_set
from agent_memory.history import parse_timestamp
from agent_memory.retrieval import _invalidated_ids
from agent_memory.store import ScopeStore

DEFAULT_STALE_DAYS: Final = 90
_INACTIVE: Final = ("archived", "staged")
MAX_PAIRWISE_RECORDS: Final = 2000


def near_duplicate_pairs(texts: list[tuple[str, list[str]]], threshold: float) -> int | None:
    """Count pairs at or above the Jaccard ``threshold``; ``None`` past the size cap."""
    if len(texts) > MAX_PAIRWISE_RECORDS:
        return None
    sets = [jaccard_token_set(text, entities) for text, entities in texts]
    return sum(
        1
        for i, left in enumerate(sets)
        for right in sets[i + 1 :]
        if jaccard_from_sets(left, right) >= threshold
    )


def _entities(raw: object) -> list[str]:
    try:
        value = json.loads(str(raw or "[]"))
    except ValueError:
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def _grouped(store: ScopeStore, column: str) -> dict[str, int]:
    rows = store.conn.execute(
        f"SELECT {column}, COUNT(*) FROM memories GROUP BY {column} ORDER BY {column}"
    ).fetchall()
    return {str(row[0]): int(row[1]) for row in rows}


def scope_stats(
    store: ScopeStore,
    *,
    stale_days: int = DEFAULT_STALE_DAYS,
    near_duplicate_jaccard: float = 0.75,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return counts, lifecycle health and recall telemetry for one scope."""
    current = now or datetime.now(UTC)
    stale_before = current - timedelta(days=stale_days)
    store.sync()
    expired = stale = active = 0
    rows = store.conn.execute(
        "SELECT id, status, superseded_by, expires_at, ttl_policy, created_at, last_recalled_at, "
        "summary, body, entities FROM memories"
    ).fetchall()
    active_texts: list[tuple[str, list[str]]] = []
    invalidated = _invalidated_ids(store)
    for row in rows:
        mem_id, status, superseded_by, expires_at, ttl_policy, created_at, last_recalled_at = row[
            :7
        ]
        if status in _INACTIVE or superseded_by or mem_id in invalidated:
            continue
        if expiry_has_elapsed(expires_at, ttl_policy, created_at, current):
            expired += 1
            continue
        active += 1
        active_texts.append((f"{row[7]}\n{row[8]}", _entities(row[9])))
        last_touch = parse_timestamp(last_recalled_at) or parse_timestamp(created_at)
        if last_touch is not None and last_touch < stale_before:
            stale += 1
    categories = store.conn.execute(
        "SELECT path, COUNT(DISTINCT memory_id) FROM memory_categories "
        "WHERE instr(path, '/') = 0 GROUP BY path ORDER BY path"
    ).fetchall()
    labels = Counter(
        {
            str(row[0]): int(row[1])
            for row in store.conn.execute(
                "SELECT label, COUNT(*) FROM recall_events GROUP BY label"
            ).fetchall()
        }
    )
    judged = labels["used"] + labels["ignored"] + labels["harmful"]
    return {
        "scope": store.scope,
        "total": len(rows),
        "active": active,
        "by_type": _grouped(store, "type"),
        "by_level": _grouped(store, "level"),
        "by_status": _grouped(store, "status"),
        "by_category": {str(row[0]): int(row[1]) for row in categories},
        "health": {
            "expired": expired,
            "stale": stale,
            "stale_days": stale_days,
            "staged": _grouped(store, "status").get("staged", 0),
            "near_duplicates": near_duplicate_pairs(active_texts, near_duplicate_jaccard),
        },
        "recall": {
            "used": labels["used"],
            "ignored": labels["ignored"],
            "harmful": labels["harmful"],
            "used_rate": round(labels["used"] / judged, 3) if judged else None,
        },
    }
