"""One eligibility policy shared by retrieval, session injection and skills.

A record participates in active knowledge only when it is not archived, not
staged for explicit review (quarantine, provisional skill, pending patch) and
not superseded by a successor. Historical/as-of reads apply their own temporal
rules on top of this baseline.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agent_memory.history import parse_timestamp
from agent_memory.models import MemoryRecord

__all__ = ["is_eligible", "is_expired"]


def is_expired(record: MemoryRecord, now: datetime | None = None) -> bool:
    """Return True when an explicit expiry or relative TTL has elapsed."""
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    else:
        current = current.astimezone(UTC)

    expires = parse_timestamp(record.expires_at)
    if expires is not None and expires <= current:
        return True

    policy = record.ttl_policy
    if not policy or policy == "permanent":
        return False

    created = parse_timestamp(record.created_at)
    if created is None:
        return False

    days: int | None
    if policy == "session":
        days = 1
    else:
        text = str(policy)
        days = int(text[:-1]) if text.endswith("d") and text[:-1].isdigit() else None
    return days is not None and created + timedelta(days=days) <= current


def is_eligible(record: MemoryRecord) -> bool:
    """Return True when ``record`` may influence active retrieval or injection."""
    if record.status in ("archived", "staged"):
        return False
    if record.superseded_by:
        return False
    if is_expired(record):
        return False
    return True
