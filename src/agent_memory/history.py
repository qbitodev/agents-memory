"""As-of revision selection for historical retrieval.

Canonical Markdown keeps a nonrecursive snapshot of every superseded
revision plus half-open ``effective_from``/``effective_to`` activation
intervals. A historical read must return the content that was valid at the
requested instant: never the current body when an older revision was active,
and never an unapproved proposal or a replacement that had not been approved
yet.

The SQLite FTS and vector indexes only describe the *current* revision, so
this module is deliberately index-free. As-of search scans canonical records
in one batch and matches the selected revision's own summary, body and
entities; no historical vector index or extra public API is required.

Intervals are half-open: a revision is valid for ``start <= as_of < end``.
Legacy files that predate the correction fields read as
``[created_at, open)``. Records closed without an explicit ``effective_to``
(the pre-correction archive path) fall back to their successor's activation
time, or its creation time for legacy L3/clone links that never replace the
source.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast

from agent_memory.models import MemoryLevel, MemoryRecord, MemoryStatus, MemoryType
from agent_memory.redaction import redact_secrets

__all__ = [
    "HistoricalRevision",
    "parse_timestamp",
    "revision_at",
    "select_revision",
    "validity_end",
]


@dataclass(frozen=True)
class HistoricalRevision:
    """One revision selected for an ``as_of`` instant."""

    record: MemoryRecord
    revision: int
    valid_from: datetime | None
    valid_to: datetime | None
    is_current: bool


def parse_timestamp(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp, normalizing naive values to UTC."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _snapshot_start(record: MemoryRecord, snapshot: Mapping[str, Any]) -> datetime | None:
    return parse_timestamp(snapshot.get("effective_from")) or parse_timestamp(record.created_at)


def _successor_activation(successor: MemoryRecord) -> datetime | None:
    """Return when ``successor`` began replacing its predecessor.

    A correction replacement records its own activation in ``effective_from``;
    an L3 promotion clone never replaces its source, so it contributes no
    closing bound at all. Staged candidates have not activated anything yet.
    """
    if successor.status == "staged":
        return None
    if successor.correction_kind == "supersede":
        activation = parse_timestamp(successor.effective_from)
        if activation is not None:
            return activation
    if successor.level == "L3" and successor.correction_kind is None:
        return None
    return parse_timestamp(successor.created_at)


def validity_end(
    record: MemoryRecord,
    by_id: Mapping[str, MemoryRecord] | None = None,
) -> datetime | None:
    """Return the exclusive end of ``record``'s current-revision interval."""
    explicit = parse_timestamp(record.effective_to)
    if explicit is not None:
        return explicit
    if record.superseded_by and by_id is not None:
        successor = by_id.get(record.superseded_by)
        if successor is not None:
            activation = _successor_activation(successor)
            if activation is not None:
                return activation
    return None


def _coerce_type(record: MemoryRecord, raw: object) -> MemoryType:
    value = str(raw or "")
    if value in ("semantic", "episodic", "procedural"):
        return cast(MemoryType, value)
    return record.type


def _coerce_level(record: MemoryRecord, raw: object) -> MemoryLevel:
    value = str(raw or "")
    if value in ("L1", "L2", "L3"):
        return cast(MemoryLevel, value)
    return record.level


def _coerce_status(record: MemoryRecord, raw: object) -> MemoryStatus:
    value = str(raw or "")
    if value in ("provisional", "verified", "staged", "archived"):
        return cast(MemoryStatus, value)
    return record.status


def _project(record: MemoryRecord, snapshot: Mapping[str, Any]) -> MemoryRecord:
    """Build the record view for one historical snapshot (history stripped)."""
    metadata = snapshot.get("metadata")
    return replace(
        record,
        type=_coerce_type(record, snapshot.get("type")),
        summary=redact_secrets(str(snapshot.get("summary") or "")),
        body=redact_secrets(str(snapshot.get("body") or "")),
        entities=[str(entity) for entity in (snapshot.get("entities") or [])],
        metadata=dict(metadata) if isinstance(metadata, dict) else {},
        level=_coerce_level(record, snapshot.get("level")),
        status=_coerce_status(record, snapshot.get("status")),
        version=max(1, int(snapshot.get("revision") or record.version)),
        revisions=[],
        pending_amendment=None,
    )


def select_revision(
    record: MemoryRecord,
    as_of: datetime,
    *,
    by_id: Mapping[str, MemoryRecord] | None = None,
) -> HistoricalRevision | None:
    """Return the revision of ``record`` valid at ``as_of`` (or ``None``).

    Staged records (quarantine or a pending replacement) never participate.
    Snapshots are considered before the current revision; if legacy or
    malformed data overlaps, the revision with the latest start wins so the
    newest activated content is chosen deterministically.
    """
    if record.status == "staged":
        return None

    candidates: list[tuple[datetime, int, Mapping[str, Any] | None]] = []
    for index, snapshot in enumerate(record.revisions):
        if not isinstance(snapshot, dict):
            continue
        start = _snapshot_start(record, snapshot)
        if start is None:
            continue
        revision = int(snapshot.get("revision") or index + 1)
        candidates.append((start, revision, snapshot))

    current_start = parse_timestamp(record.valid_from)
    if current_start is not None:
        candidates.append((current_start, int(record.version), None))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for start, revision, candidate in candidates:
        if candidate is None:
            end = validity_end(record, by_id)
        else:
            end = parse_timestamp(candidate.get("effective_to"))
        if start > as_of:
            continue
        if end is not None and as_of >= end:
            continue
        if candidate is None:
            projected = record
        else:
            projected = _project(record, candidate)
        return HistoricalRevision(
            record=projected,
            revision=revision,
            valid_from=start,
            valid_to=end,
            is_current=candidate is None,
        )
    return None


def revision_at(
    record: MemoryRecord,
    as_of: datetime,
    *,
    by_id: Mapping[str, MemoryRecord] | None = None,
) -> MemoryRecord | None:
    """Convenience wrapper returning only the projected record."""
    selected = select_revision(record, as_of, by_id=by_id)
    return None if selected is None else selected.record
