"""Auditable erasure receipts written when a memory is forgotten.

Receipts live in ``<scope>/receipts/erasures.jsonl`` (outside ``memories/`` so
they are never indexed, retrieved or snapshotted as memories) and record *that*
a memory was erased, never *what* it said: no summary, body, entities or
content digest is persisted.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_memory.models import MemoryRecord, utc_now_iso
from agent_memory.redaction import redact_secrets

RECEIPTS_DIR = "receipts"
RECEIPTS_FILE = "erasures.jsonl"
MAX_REASON_CHARS = 200


def receipts_path(scope_dir: Path | str) -> Path:
    return Path(scope_dir) / RECEIPTS_DIR / RECEIPTS_FILE


def build_erasure_receipt(
    record: MemoryRecord, *, reason: str | None = None, agent: str = "cli"
) -> dict[str, Any]:
    """Return the content-free receipt for erasing ``record``."""
    return {
        "event": "memory.erased",
        "memory_id": record.id,
        "scope": record.scope,
        "type": record.type,
        "level": record.level,
        "status": record.status,
        "created_at": record.created_at,
        "erased_at": utc_now_iso(),
        "erased_by": redact_secrets(str(agent))[:MAX_REASON_CHARS],
        "reason": redact_secrets(reason)[:MAX_REASON_CHARS] if reason else None,
    }


def prepare_receipts_path(scope_dir: Path | str) -> Path:
    """Create and validate the receipt log location before anything is erased."""
    path = receipts_path(scope_dir)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("invalid_receipt_path")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not path.is_file():
        raise ValueError("invalid_receipt_path")
    with open(path, "a", encoding="utf-8"):
        pass
    return path


def append_erasure_receipt(scope_dir: Path | str, receipt: dict[str, Any]) -> Path:
    """Append ``receipt`` as one JSONL line, refusing symlinked receipt paths."""
    path = prepare_receipts_path(scope_dir)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(receipt, ensure_ascii=False, sort_keys=True) + "\n")
    return path


def read_erasure_receipts(scope_dir: Path | str) -> list[dict[str, Any]]:
    """Return every parseable receipt in append order (missing file -> empty list)."""
    path = receipts_path(scope_dir)
    if not path.is_file() or path.is_symlink():
        return []
    receipts: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            receipts.append(item)
    return receipts
