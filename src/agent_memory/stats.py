"""Read-only vault statistics for ``memory stats`` / ``memory_stats``.

Counts come from the derived SQLite index after a sync, so they reflect the
canonical Markdown. Nothing here mutates a store.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from agent_memory.eligibility import expiry_has_elapsed
from agent_memory.history import parse_timestamp
from agent_memory.retrieval import _invalidated_ids
from agent_memory.store import ScopeStore

DEFAULT_STALE_DAYS: Final = 90
_INACTIVE: Final = ("archived", "staged")


def _grouped(store: ScopeStore, column: str) -> dict[str, int]:
    rows = store.conn.execute(
        f"SELECT {column}, COUNT(*) FROM memories GROUP BY {column} ORDER BY {column}"
    ).fetchall()
    return {str(row[0]): int(row[1]) for row in rows}


def scope_stats(
    store: ScopeStore, *, stale_days: int = DEFAULT_STALE_DAYS, now: datetime | None = None
) -> dict[str, Any]:
    """Return counts, lifecycle health and recall telemetry for one scope."""
    current = now or datetime.now(UTC)
    stale_before = current - timedelta(days=stale_days)
    store.sync()
    expired = stale = active = 0
    rows = store.conn.execute(
        "SELECT id, status, superseded_by, expires_at, ttl_policy, created_at, last_recalled_at "
        "FROM memories"
    ).fetchall()
    invalidated = _invalidated_ids(store)
    for mem_id, status, superseded_by, expires_at, ttl_policy, created_at, last_recalled_at in rows:
        if status in _INACTIVE or superseded_by or mem_id in invalidated:
            continue
        if expiry_has_elapsed(expires_at, ttl_policy, created_at, current):
            expired += 1
            continue
        active += 1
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
        },
        "recall": {
            "used": labels["used"],
            "ignored": labels["ignored"],
            "harmful": labels["harmful"],
            "used_rate": round(labels["used"] / judged, 3) if judged else None,
        },
    }
