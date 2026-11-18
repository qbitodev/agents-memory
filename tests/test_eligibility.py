"""Shared active-memory eligibility and TTL expiry rules."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agent_memory.eligibility import is_eligible, is_expired
from agent_memory.models import MemoryRecord


def _record(
    *,
    created_at: datetime | None = None,
    expires_at: str | None = None,
    ttl_policy: str = "permanent",
) -> MemoryRecord:
    return MemoryRecord(
        id="mem_test",
        type="semantic",
        summary="test record",
        status="verified",
        created_at=(created_at or datetime.now(UTC)).isoformat(),
        expires_at=expires_at,
        ttl_policy=ttl_policy,  # type: ignore[arg-type]
    )


def test_relative_ttl_excludes_expired_records_from_active_knowledge() -> None:
    record = _record(created_at=datetime.now(UTC) - timedelta(days=31), ttl_policy="30d")

    assert is_expired(record)
    assert not is_eligible(record)


def test_relative_ttl_keeps_unexpired_records_eligible() -> None:
    record = _record(ttl_policy="30d")

    assert not is_expired(record)
    assert is_eligible(record)


def test_session_ttl_expires_after_one_day() -> None:
    now = datetime.now(UTC)
    record = _record(created_at=now - timedelta(days=2), ttl_policy="session")

    assert is_expired(record, now)


def test_explicit_expiry_applies_even_with_permanent_ttl() -> None:
    now = datetime.now(UTC)
    record = _record(expires_at=(now - timedelta(seconds=1)).isoformat())

    assert is_expired(record, now)


def test_permanent_and_unknown_ttl_policies_do_not_expire() -> None:
    now = datetime.now(UTC)

    assert not is_expired(_record(created_at=now - timedelta(days=500)), now)
    assert not is_expired(_record(created_at=now - timedelta(days=500), ttl_policy="unknown"), now)
