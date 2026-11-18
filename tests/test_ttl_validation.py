"""TTL and expiry validation at the shared engine boundary."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_memory.engine import MemoryEngine
from agent_memory.ttl import (
    TTLValidationError,
    validate_expires_at,
    validate_ttl_policy,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "permanent"),
        ("permanent", "permanent"),
        ("session", "session"),
        ("1d", "1d"),
        ("30d", "30d"),
        ("365d", "365d"),
        ("0002d", "0002d"),
    ],
)
def test_validate_ttl_policy_accepts_supported_values(value: str | None, expected: str) -> None:
    assert validate_ttl_policy(value) == expected


@pytest.mark.parametrize("value", ["", "never", "30", "30D", "1.5d", "0d", "-1d", " 30d"])
def test_validate_ttl_policy_rejects_invalid_values(value: str) -> None:
    with pytest.raises(TTLValidationError) as caught:
        validate_ttl_policy(value)

    assert caught.value.code == "invalid_ttl_input"
    assert caught.value.field == "ttl_policy"
    assert caught.value.as_result()["error"] == "invalid_ttl_input"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-10-30T12:00:00Z", "2026-10-30T12:00:00Z"),
        ("2026-10-30T15:30:00+03:30", "2026-10-30T12:00:00Z"),
        ("2026-10-30T12:00:00", "2026-10-30T12:00:00Z"),
        ("2026-10-30", "2026-10-30T00:00:00Z"),
        ("2026-10-30T12:00:00.125-02:00", "2026-10-30T14:00:00.125000Z"),
    ],
)
def test_validate_expires_at_normalizes_to_utc(value: str, expected: str) -> None:
    assert validate_expires_at(value) == expected


@pytest.mark.parametrize("value", ["", "not-a-timestamp", "2026-13-01T00:00:00Z"])
def test_validate_expires_at_rejects_invalid_values(value: str) -> None:
    with pytest.raises(TTLValidationError) as caught:
        validate_expires_at(value)

    assert caught.value.code == "invalid_ttl_input"
    assert caught.value.field == "expires_at"


def test_engine_add_persists_validated_ttl_and_utc_expiry(tmp_path: Path) -> None:
    engine = MemoryEngine(
        cwd=tmp_path,
        global_dir=tmp_path / "global",
        project_dir=tmp_path / "project",
    )

    record = engine.add(
        "A valid expiring memory",
        ttl_policy="30d",
        expires_at="2026-10-30T15:30:00+03:30",
    )

    assert record.ttl_policy == "30d"
    assert record.expires_at == "2026-10-30T12:00:00Z"


def test_engine_add_rejects_invalid_ttl_and_expiry_before_record_or_index_writes(
    tmp_path: Path,
) -> None:
    engine = MemoryEngine(
        cwd=tmp_path,
        global_dir=tmp_path / "global",
        project_dir=tmp_path / "project",
    )
    assert engine.project_store is not None
    store = engine.project_store
    memories_dir = store.scope_dir / "memories"
    before_files = {
        path.relative_to(memories_dir): path.read_bytes()
        for path in memories_dir.rglob("*")
        if path.is_file()
    }

    with pytest.raises(TTLValidationError) as bad_ttl:
        engine.add("Reject zero TTL", ttl_policy="0d")
    with pytest.raises(TTLValidationError) as bad_expiry:
        engine.add("Reject invalid expiry", expires_at="not-a-timestamp")

    assert bad_ttl.value.field == "ttl_policy"
    assert bad_expiry.value.field == "expires_at"
    assert store.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM file_index").fetchone()[0] == 0
    after_files = {
        path.relative_to(memories_dir): path.read_bytes()
        for path in memories_dir.rglob("*")
        if path.is_file()
    }
    assert after_files == before_files
