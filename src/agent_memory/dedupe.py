"""Exact-duplicate detection for explicit ``memory add`` writes.

Two memories are exact duplicates when their redacted summary and body match
after collapsing whitespace and case-folding. Only eligible (active) records
of the same type in the target scope count, so archived, superseded, staged,
expired or temporary (TTL-bound) records never absorb a new write.
"""

from __future__ import annotations

import hashlib

from agent_memory.eligibility import is_eligible
from agent_memory.models import MemoryRecord
from agent_memory.redaction import redact_secrets
from agent_memory.retrieval import _invalidated_ids
from agent_memory.store import ScopeStore


def split_content(content: str) -> tuple[str, str]:
    """Split raw ``add`` content into ``(summary, body)`` exactly as the engine stores it."""
    lines = [ln for ln in content.strip().splitlines() if ln.strip()]
    summary = lines[0].lstrip("#").strip() if lines else content.strip()
    body = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
    return summary, body


def content_fingerprint(summary: str, body: str) -> str:
    """Return the sha256 of the normalized, redacted ``summary``/``body`` pair."""
    parts = (" ".join(redact_secrets(text or "").split()).casefold() for text in (summary, body))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def find_exact_duplicate(
    store: ScopeStore, memory_type: str, summary: str, body: str
) -> MemoryRecord | None:
    """Return the oldest eligible ``memory_type`` record in ``store`` matching the content."""
    try:
        store.sync()
    except (OSError, UnicodeDecodeError):
        # Dedupe is best effort: an unreadable file must not block the write.
        pass
    wanted = content_fingerprint(summary, body)
    invalidated = _invalidated_ids(store)
    rows = store.conn.execute(
        "SELECT id, summary, body FROM memories WHERE type = ? ORDER BY created_at, id",
        (memory_type,),
    ).fetchall()
    for row in rows:
        if row[0] in invalidated or content_fingerprint(row[1], row[2]) != wanted:
            continue
        record = store.get_record(row[0])
        if (
            record is not None
            and is_eligible(record)
            and record.expires_at is None
            and record.ttl_policy == "permanent"
            and (store.scope_dir / (record.rel_path or store.target_rel_path(record))).is_file()
        ):
            return record
    return None
