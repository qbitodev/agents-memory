"""Durable ownership for generated ``core.md`` bullets.

Generated bullets carry a hidden ``<!-- memory:<id> -->`` marker. Review
approval appends or heat-swaps only the owned line; when the owning record
becomes ineligible (staged/quarantined/archived) or disappears, the sync pass
retracts exactly that line and leaves every human-authored line untouched.

Legacy bullets without a marker are associated by exact summary match only
when unambiguous: if more than one record shares the summary, the bullet is
left in place and the ambiguity is not guessed away.
"""

from __future__ import annotations

import re
from typing import Any

from agent_memory.eligibility import is_eligible
from agent_memory.models import MemoryRecord

OWNER_MARKER_RE = re.compile(r"<!--\s*memory:(?P<id>[A-Za-z][A-Za-z0-9_\-]*)\s*-->")
CORE_BULLET_MAX_LINES = 20

__all__ = [
    "CORE_BULLET_MAX_LINES",
    "append_core_bullet",
    "core_content_lines",
    "match_bullet_record",
    "owner_id",
    "reconcile_core_ownership",
    "render_owned_bullet",
    "strip_owner_marker",
    "summary_in_core_md",
    "update_owned_bullet",
]


def owner_id(line: str) -> str | None:
    match = OWNER_MARKER_RE.search(line)
    return match.group("id") if match else None


def strip_owner_marker(line: str) -> str:
    return OWNER_MARKER_RE.sub("", line).rstrip()


def render_owned_bullet(summary: str, memory_id: str) -> str:
    text = str(summary or "").strip().strip("-").strip()
    return f"- {text} <!-- memory:{memory_id} -->"


def core_content_lines(content: str) -> list[str]:
    """Non-comment, non-empty core lines that count against the budget."""
    return [
        line
        for line in content.splitlines()
        if line.strip() and not line.strip().startswith("#") and not line.strip().startswith("<!--")
    ]


def match_bullet_record(line: str, active_records: list[MemoryRecord]) -> MemoryRecord | None:
    """Find the record that owns a core bullet, preferring its durable marker."""
    marker = owner_id(line)
    if marker is not None:
        return next((record for record in active_records if record.id == marker), None)
    phrase = line.strip().lstrip("-").strip().lower()
    if not phrase:
        return None
    best: MemoryRecord | None = None
    for record in active_records:
        record_summary = record.summary.strip().lstrip("-").strip().lower()
        if record_summary and (
            record_summary == phrase or phrase in record_summary or record_summary in phrase
        ):
            if best is None or (record.level == "L3" and best.level != "L3"):
                best = record
    return best


def update_owned_bullet(store: Any, record: MemoryRecord) -> dict[str, Any]:
    """Rewrite exactly the generated core bullet owned by ``record``.

    An approved same-ID amendment may change the record's summary, so the
    owned bullet must follow it. Only a line carrying this record's durable
    ``<!-- memory:<id> -->`` marker is rewritten; manual text and legacy
    unmarked bullets are never modified. Missing ownership is a no-op rather
    than an implicit append (the review flow decides promotion separately).

    Returns ``{"updated": bool, "error": str | None}`` so callers can report a
    recoverable persistence failure instead of a false success.
    """
    try:
        current = store.read_core_md()
    except Exception:
        return {"updated": False, "error": "core-read-failed"}
    lines = current.splitlines()
    changed = False
    for index, line in enumerate(lines):
        if owner_id(line) != record.id:
            continue
        replacement = render_owned_bullet(record.summary, record.id)
        if line != replacement:
            lines[index] = replacement
            changed = True
    if not changed:
        return {"updated": False, "error": None}
    try:
        store.write_core_md("\n".join(lines).rstrip("\n") + "\n")
    except Exception:
        return {"updated": False, "error": "core-write-failed"}
    return {"updated": True, "error": None}


def append_core_bullet(
    store: Any, record: MemoryRecord, force_swap: bool = False
) -> dict[str, Any]:
    """Append or heat-swap a concise, durably owned bullet in ``core.md``.

    Generated bullets carry a hidden ownership marker so a later eligibility
    change can retract exactly this line. Persistence failures return
    ``{"error": ...}`` instead of being presented as a successful promotion.
    """
    # Imported lazily: consolidate imports this module for review approval.
    from agent_memory.consolidate import compute_record_heat

    empty: dict[str, Any] = {
        "promoted": False,
        "evicted_bullet": None,
        "demoted_record_id": None,
        "error": None,
    }
    try:
        current = store.read_core_md()
    except Exception:
        return {**empty, "error": "core-read-failed"}
    non_comment = core_content_lines(current)
    bullet = render_owned_bullet(record.summary, record.id)
    summary_text = record.summary.strip().strip("-").strip()
    for line in non_comment:
        if owner_id(line) == record.id:
            # Already owned: keep the durable line, but bring its text in line
            # with the current summary (an approved amendment may have changed
            # it) without touching any other core content.
            updated = update_owned_bullet(store, record)
            if updated.get("error"):
                return {**empty, "error": updated["error"]}
            return {
                "promoted": True,
                "evicted_bullet": None,
                "demoted_record_id": None,
                "error": None,
            }
        if line.strip().lstrip("-").strip() == summary_text:
            return {
                "promoted": True,
                "evicted_bullet": None,
                "demoted_record_id": None,
                "error": None,
            }
    if len(non_comment) < CORE_BULLET_MAX_LINES:
        try:
            store.write_core_md(current.rstrip("\n") + f"\n{bullet}\n")
        except Exception:
            return {**empty, "error": "core-write-failed"}
        return {"promoted": True, "evicted_bullet": None, "demoted_record_id": None, "error": None}

    try:
        records = store.list_records(include_archived=False)
    except TypeError:
        records = store.list_records()
    except Exception:
        records = []
    active = [
        item
        for item in (records or [])
        if isinstance(item, MemoryRecord)
        and item.status not in ("archived", "staged")
        and not item.superseded_by
        and item.id != record.id
    ]
    coldest_line = non_comment[0]
    coldest_record: MemoryRecord | None = None
    coldest_heat = float("inf")
    for line in non_comment:
        matched = match_bullet_record(line, active)
        line_heat = compute_record_heat(matched) if matched is not None else 0.5
        if line_heat < coldest_heat:
            coldest_heat = line_heat
            coldest_line = line
            coldest_record = matched

    candidate_heat = compute_record_heat(record) + (10.0 if force_swap else 0.0)
    if candidate_heat <= coldest_heat:
        return empty

    replaced = False
    out_lines: list[str] = []
    for raw_line in current.splitlines():
        if not replaced and raw_line.strip() == coldest_line.strip():
            out_lines.append(bullet)
            replaced = True
        else:
            out_lines.append(raw_line)
    try:
        store.write_core_md("\n".join(out_lines).rstrip("\n") + "\n")
    except Exception:
        return {**empty, "error": "core-write-failed"}

    demoted_id: str | None = None
    if coldest_record is not None and coldest_record.level == "L3":
        coldest_record.level = "L2"
        coldest_record.status = "verified"
        coldest_record.version += 1
        try:
            store.upsert_record(coldest_record)
            demoted_id = coldest_record.id
        except Exception:
            pass
    return {
        "promoted": True,
        "evicted_bullet": coldest_line.strip(),
        "demoted_record_id": demoted_id,
        "error": None,
    }


def summary_in_core_md(store: Any, summary: str) -> bool:
    """True when ``summary`` is already promoted into ``core.md``."""
    phrase = str(summary or "").strip().lower()
    if not phrase:
        return False
    try:
        content = store.read_core_md()
    except Exception:
        return False
    for line in core_content_lines(content):
        bullet = strip_owner_marker(line).strip().lstrip("-").strip().lower()
        if bullet and (bullet == phrase or phrase in bullet or bullet in phrase):
            return True
    return False


def reconcile_core_ownership(store: Any) -> dict[str, Any]:
    """Retract generated core bullets whose owning record is no longer eligible.

    Returns ``{"removed": int, "errors": [...]}``. Only lines carrying a
    durable ownership marker are ever removed. An unmarked legacy bullet is
    ambiguous (it may be manual text), so it is always preserved.
    """
    errors: list[str] = []
    try:
        content = store.read_core_md()
    except Exception as exc:
        return {"removed": 0, "errors": [f"read-core:{type(exc).__name__}"]}
    marked_ids = list(
        dict.fromkeys(marker for line in content.splitlines() if (marker := owner_id(line)))
    )
    if not marked_ids:
        return {"removed": 0, "errors": []}

    try:
        records = store.get_records(marked_ids)
    except Exception as exc:
        return {"removed": 0, "errors": [f"get-records:{type(exc).__name__}"]}
    typed = [record for record in records.values() if isinstance(record, MemoryRecord)]
    eligible_ids = {record.id for record in typed if is_eligible(record)}

    kept: list[str] = []
    removed = 0
    for line in content.splitlines(keepends=True):
        marker_owner = owner_id(line)
        if marker_owner is None:
            kept.append(line)
        elif marker_owner in eligible_ids:
            kept.append(line)
        else:
            removed += 1

    if removed:
        try:
            store.write_core_md("".join(kept))
        except Exception as exc:
            return {"removed": 0, "errors": [f"write-core:{type(exc).__name__}"]}
    return {"removed": removed, "errors": errors}
