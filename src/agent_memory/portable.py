"""Portable JSONL export/import bundles.

A bundle is one header line followed by one JSON object per memory. Only
eligible records are exported (never staged, archived, superseded or expired
ones) and every text field is passed through :func:`redact_secrets` on the way
out. Parsing is strict and bounded; the engine re-adds each parsed entry
through the normal ``add`` path so redaction and ingress scanning run again.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from typing import Any, Final

from agent_memory.eligibility import is_eligible
from agent_memory.models import MemoryRecord, utc_now_iso
from agent_memory.redaction import redact_secrets
from agent_memory.ttl import TTLValidationError, validate_expires_at, validate_ttl_policy

BUNDLE_FORMAT: Final = "agent-memory-export"
BUNDLE_VERSION: Final = 1
MAX_BUNDLE_RECORDS: Final = 10_000
MAX_LINE_CHARS: Final = 1_000_000

_TYPES: Final = frozenset({"semantic", "episodic", "procedural"})
_CONFIDENCES: Final = frozenset({"user-stated", "agent-inferred", "verified"})


def _portable_expiry(record: MemoryRecord) -> tuple[str | None, str]:
    """Return a validated ``(expires_at, ttl_policy)``; free text never leaves the vault."""
    try:
        expires_at = validate_expires_at(record.expires_at)
    except TTLValidationError:
        expires_at = None
    try:
        ttl_policy = validate_ttl_policy(record.ttl_policy)
    except TTLValidationError:
        ttl_policy = "permanent"
    return expires_at, ttl_policy


def record_to_entry(record: MemoryRecord) -> dict[str, Any]:
    """Return the redacted, portable form of ``record``."""
    return {
        "id": record.id,
        "type": record.type,
        "scope": record.scope,
        "summary": redact_secrets(record.summary),
        "body": redact_secrets(record.body or ""),
        "entities": [redact_secrets(e) for e in record.entities],
        "categories": list(record.categories),
        "confidence": record.source.confidence,
        "created_at": record.created_at,
        "expires_at": _portable_expiry(record)[0],
        "ttl_policy": _portable_expiry(record)[1],
    }


def export_lines(records: Iterable[MemoryRecord]) -> Iterator[str]:
    """Yield the bundle header then one JSON line per eligible record."""
    yield json.dumps(
        {"format": BUNDLE_FORMAT, "version": BUNDLE_VERSION, "exported_at": utc_now_iso()}
    )
    for record in records:
        if is_eligible(record):
            yield json.dumps(record_to_entry(record), ensure_ascii=False)


def _str_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{field} must be a list of strings")
    return list(value)


def _optional_str(value: Any, field: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    return value


def parse_entry(raw: Any) -> dict[str, Any]:
    """Validate one bundle entry and return the fields ``MemoryEngine.add`` needs."""
    if not isinstance(raw, dict):
        raise ValueError("entry must be a JSON object")
    summary = raw.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("summary must be a non-empty string")
    body = _optional_str(raw.get("body"), "body") or ""
    memory_type = raw.get("type", "semantic")
    if memory_type not in _TYPES:
        raise ValueError("type must be semantic, episodic or procedural")
    confidence = raw.get("confidence", "user-stated")
    if confidence not in _CONFIDENCES:
        raise ValueError("confidence must be user-stated, agent-inferred or verified")
    return {
        "content": summary.strip() + ("\n" + body.strip() if body.strip() else ""),
        "type": memory_type,
        "scope": raw.get("scope") if raw.get("scope") in ("project", "global") else "project",
        # Verification does not travel between vaults, and an imported skill is
        # always a staged proposal so it can never replace local instructions.
        "confidence": (
            "agent-inferred"
            if memory_type == "procedural"
            else "user-stated"
            if confidence == "verified"
            else confidence
        ),
        "entities": _str_list(raw.get("entities"), "entities"),
        "categories": _str_list(raw.get("categories"), "categories"),
        "expires_at": _optional_str(raw.get("expires_at"), "expires_at"),
        "ttl_policy": _optional_str(raw.get("ttl_policy"), "ttl_policy"),
    }


def parse_bundle(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(entries, rejected)``; raise ``ValueError`` for an invalid header or size.

    ``entries`` keep their 1-based ``line`` number; ``rejected`` lists
    ``{"line", "error"}`` for entries that failed validation.
    """
    lines = [(n, ln) for n, ln in enumerate(text.splitlines(), start=1) if ln.strip()]
    if not lines:
        raise ValueError("bundle is empty")
    if len(lines) - 1 > MAX_BUNDLE_RECORDS:
        raise ValueError(f"bundle exceeds {MAX_BUNDLE_RECORDS} records")
    try:
        header = json.loads(lines[0][1])
    except json.JSONDecodeError as exc:
        raise ValueError("bundle header is not JSON") from exc
    if not isinstance(header, dict) or header.get("format") != BUNDLE_FORMAT:
        raise ValueError(f"bundle header must declare format {BUNDLE_FORMAT!r}")
    if header.get("version") != BUNDLE_VERSION:
        raise ValueError(f"unsupported bundle version {header.get('version')!r}")
    entries: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for number, line in lines[1:]:
        try:
            if len(line) > MAX_LINE_CHARS:
                raise ValueError("line too long")
            entries.append({"line": number, **parse_entry(json.loads(line))})
        except (json.JSONDecodeError, ValueError) as exc:
            rejected.append({"line": number, "error": str(exc)})
    return entries, rejected
