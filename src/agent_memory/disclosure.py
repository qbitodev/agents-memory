"""Shared progressive-disclosure projection and memory-content line slicing.

Disclosure tiers are deliberately independent of the record's distillation
level (``L0``-``L3``) and of the legacy raw-transcript drill-down:

* ``l0`` — compact derived abstract plus identifying metadata; never the body.
* ``outline`` — the body's Markdown heading structure (level, text, line
  number) without any body prose, for orienting in long records cheaply.
* ``l1`` — bounded deterministic overview plus entities/anchors and an
  explicit truncation marker.
* ``l2`` — the full selected revision's redacted memory content, never the
  embedded revision history or a pending proposal.

Every projection and every slice is redacted before it is returned. Abstract
and line count are derived from canonical memory content (summary plus body,
without frontmatter) on every read, so legacy Markdown needs no rewrite and
the values stay stable across rebuilds.
"""

from __future__ import annotations

import re
from typing import Any, Final, Literal

from agent_memory.models import MemoryRecord, SearchResult
from agent_memory.redaction import redact_secrets

__all__ = [
    "ABSTRACT_MAX_CHARS",
    "ANCHOR_LIMIT",
    "DISCLOSURE_TIERS",
    "DisclosureError",
    "DisclosureTier",
    "ENTITY_LIMIT",
    "MAX_SLICE_LINES",
    "OVERVIEW_MAX_CHARS",
    "OUTLINE_HEADING_MAX_CHARS",
    "OUTLINE_MAX_HEADINGS",
    "OVERVIEW_MAX_LINES",
    "derive_abstract",
    "derive_line_count",
    "derive_outline",
    "format_memory_record",
    "memory_content_lines",
    "parse_disclosure_tier",
    "project_record",
    "project_search_results",
    "record_anchors",
    "slice_memory_content",
    "validate_memory_id",
]

DisclosureTier = Literal["l0", "outline", "l1", "l2"]
DISCLOSURE_TIERS: Final[tuple[DisclosureTier, ...]] = ("l0", "outline", "l1", "l2")
_INVALID_TIER_DETAIL: Final = "tier must be one of l0, outline, l1, l2"

# Documented finite bounds. ``MAX_SLICE_LINES`` caps one memory-content slice;
# larger requests are clipped to this many lines and report ``truncated`` plus
# ``next_start`` so callers can page deterministically.
ABSTRACT_MAX_CHARS: Final = 200
OVERVIEW_MAX_LINES: Final = 12
OVERVIEW_MAX_CHARS: Final = 600
ENTITY_LIMIT: Final = 20
ANCHOR_LIMIT: Final = 20
MAX_SLICE_LINES: Final = 200
OUTLINE_MAX_HEADINGS: Final = 40
OUTLINE_HEADING_MAX_CHARS: Final = 120

_HEADING_RE: Final = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE_RE: Final = re.compile(r"^ {0,3}(`{3,}|~{3,})")

_MEMORY_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class DisclosureError(ValueError):
    """A rejected disclosure tier, line range or memory identifier.

    ``code`` is the stable machine-readable error code used by the CLI/MCP
    envelopes (for example ``invalid_tier`` or ``reversed_range``).
    """

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail or code
        super().__init__(self.detail)


def parse_disclosure_tier(value: str | None) -> DisclosureTier | None:
    """Validate an optional ``l0``/``outline``/``l1``/``l2`` tier.

    ``None`` preserves the legacy surface. Unknown values fail with
    ``invalid_tier`` rather than silently falling back.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise DisclosureError("invalid_tier", _INVALID_TIER_DETAIL)
    normalized = value.strip().lower()
    if normalized == "l0":
        return "l0"
    if normalized == "outline":
        return "outline"
    if normalized == "l1":
        return "l1"
    if normalized == "l2":
        return "l2"
    raise DisclosureError("invalid_tier", _INVALID_TIER_DETAIL)


def validate_memory_id(memory_id: Any) -> str:
    """Validate an exact memory ID without ever treating it as a path."""
    if not isinstance(memory_id, str):
        raise DisclosureError("invalid_memory_id", "memory ID must be a string")
    if memory_id != memory_id.strip() or not _MEMORY_ID_RE.match(memory_id):
        raise DisclosureError("invalid_memory_id", "memory ID must be an exact ID, not a path")
    if ".." in memory_id:
        raise DisclosureError("invalid_memory_id", "memory ID must be an exact ID, not a path")
    return memory_id


def memory_content_lines(record: MemoryRecord) -> list[str]:
    """Return the redacted canonical content lines (no frontmatter).

    Line 1 is the summary, line 2 is the blank separator inserted by
    :attr:`MemoryRecord.content`, and body lines follow. Blank lines inside
    the content are preserved so slicing and derived line counts agree.
    """
    content = redact_secrets(record.content)
    if not content:
        return []
    return content.splitlines()


def derive_line_count(record: MemoryRecord) -> int:
    """Derive the canonical memory-content line count without rewriting files."""
    return len(memory_content_lines(record))


def _truncate_compact(text: str, limit: int) -> tuple[str, bool]:
    compact = " ".join(redact_secrets(text).split())
    if len(compact) <= limit:
        return compact, False
    return f"{compact[: limit - 1].rstrip()}…", True


def derive_abstract(record: MemoryRecord) -> tuple[str, bool]:
    """Derive a compact, redacted l0 abstract from the summary line.

    Returns ``(abstract, truncated)``. The abstract never includes body text.
    """
    summary = record.summary.strip()
    if not summary:
        return record.id, False
    return _truncate_compact(summary, ABSTRACT_MAX_CHARS)


def derive_outline(lines: list[str]) -> tuple[list[dict[str, Any]], bool]:
    """Return ``(headings, truncated)`` for ATX headings outside fenced code.

    Each heading is ``{"line", "level", "heading"}`` with a 1-based content
    line number usable with :func:`slice_memory_content`. Line 1 (the summary)
    is never a heading; body prose is never included.
    """
    headings: list[dict[str, Any]] = []
    fence: str | None = None
    for number, line in enumerate(lines[1:], start=2):
        if fence is not None:
            closing = _FENCE_RE.match(line)
            if closing and closing.group(1).startswith(fence) and not line[closing.end() :].strip():
                fence = None
            continue
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            fence = marker[0] * len(marker)
            continue
        match = _HEADING_RE.match(line)
        if not match:
            continue
        if len(headings) >= OUTLINE_MAX_HEADINGS:
            return headings, True
        text, _ = _truncate_compact(match.group(2), OUTLINE_HEADING_MAX_CHARS)
        headings.append({"line": number, "level": len(match.group(1)), "heading": text})
    return headings, False


def record_anchors(record: MemoryRecord) -> list[dict[str, str]]:
    """Return bounded authored anchors (IDs and relations only, never bodies)."""
    anchors: dict[str, str] = {}
    for entry in record.links or []:
        if not isinstance(entry, dict):
            continue
        target = ""
        for key in ("target", "id", "from"):
            candidate = entry.get(key)
            if isinstance(candidate, str) and candidate.strip():
                target = redact_secrets(candidate.strip())
                break
        if not target:
            continue
        relation = entry.get("relation") or entry.get("via") or "link"
        anchors.setdefault(target, redact_secrets(str(relation)))
    if isinstance(record.supersedes, str) and record.supersedes.strip():
        anchors.setdefault(redact_secrets(record.supersedes.strip()), "supersedes")
    if isinstance(record.superseded_by, str) and record.superseded_by.strip():
        anchors.setdefault(redact_secrets(record.superseded_by.strip()), "superseded_by")
    return [
        {"id": anchor_id, "relation": relation}
        for anchor_id, relation in sorted(anchors.items())[:ANCHOR_LIMIT]
    ]


def _bounded_entities(record: MemoryRecord) -> list[str]:
    seen: list[str] = []
    for entity in record.entities or []:
        value = redact_secrets(str(entity).strip())
        if value and value not in seen:
            seen.append(value)
    return seen[:ENTITY_LIMIT]


def _overview(lines: list[str]) -> tuple[str, int, bool]:
    """Build a deterministic line-bounded, character-bounded overview."""
    selected: list[str] = []
    used_chars = 0
    truncated = False
    for line in lines:
        if len(selected) >= OVERVIEW_MAX_LINES:
            truncated = True
            break
        extra = len(line) + (1 if selected else 0)
        if used_chars + extra > OVERVIEW_MAX_CHARS:
            selected.append(line[:OVERVIEW_MAX_CHARS])
            truncated = True
            break
        selected.append(line)
        used_chars += extra
    return "\n".join(selected), len(selected), truncated


def _identity(record: MemoryRecord, tier: DisclosureTier) -> dict[str, Any]:
    return {
        "id": record.id,
        "type": record.type,
        "level": record.level,
        "status": record.status,
        "scope": record.scope,
        "version": record.version,
        "created_at": record.created_at,
        "valid_from": record.valid_from,
        "summary": redact_secrets(record.summary).strip(),
        "tier": tier,
        "line_count": derive_line_count(record),
    }


def project_record(record: MemoryRecord, tier: DisclosureTier) -> dict[str, Any]:
    """Project one record at ``l0``/``outline``/``l1``/``l2``.

    The projection never contains ``revisions``, ``pending_amendment``,
    ``links`` or ``evolution``; ``l2`` uses the record's selected current
    summary/body only. Distillation ``level`` and eligibility are unchanged.
    """
    lines = memory_content_lines(record)
    total_lines = len(lines)
    abstract, abstract_truncated = derive_abstract(record)
    payload = _identity(record, tier)
    payload["abstract"] = abstract
    payload["abstract_truncated"] = abstract_truncated

    if tier == "l0":
        return payload
    if tier == "outline":
        headings, truncated = derive_outline(lines)
        payload.update({"outline": headings, "total_lines": total_lines, "truncated": truncated})
        return payload
    if tier == "l1":
        overview, overview_lines, truncated = _overview(lines)
        payload.update(
            {
                "overview": overview,
                "overview_lines": overview_lines,
                "total_lines": total_lines,
                "truncated": truncated,
                "entities": _bounded_entities(record),
                "anchors": record_anchors(record),
            }
        )
        return payload
    if tier == "l2":
        payload["content"] = "\n".join(lines)
        return payload
    raise DisclosureError("invalid_tier", _INVALID_TIER_DETAIL)


def project_search_results(
    results: list[SearchResult], tier: DisclosureTier
) -> list[dict[str, Any]]:
    """Project ranked search results while keeping score/channel metadata."""
    payloads: list[dict[str, Any]] = []
    for result in results:
        payload = project_record(result.record, tier)
        payload["score"] = round(result.score, 6)
        payload["matched_channels"] = list(result.matched_channels)
        payloads.append(payload)
    return payloads


def _header(record: MemoryRecord, line_count: int, project_name: str | None) -> str:
    scope = (
        f"project:{project_name}" if record.scope == "project" and project_name else record.scope
    )
    return (
        f"[memory:{record.type} | status:{record.status} | {scope} | "
        f"v{record.version} | lines {line_count} | id:{record.id}]"
    )


def format_memory_record(
    record: MemoryRecord, tier: DisclosureTier, project_name: str | None = None
) -> str:
    """Render one record as disclosure-tier text for the CLI/MCP wire surfaces."""
    lines = memory_content_lines(record)
    total_lines = len(lines)
    header = _header(record, total_lines, project_name)
    abstract, _abstract_truncated = derive_abstract(record)

    if tier == "l0":
        return f"{header}\n{abstract}"
    if tier == "outline":
        headings, truncated = derive_outline(lines)
        blocks = [header, abstract]
        blocks.extend(
            f"{'  ' * (item['level'] - 1)}L{item['line']} {'#' * item['level']} {item['heading']}"
            for item in headings
        )
        if not headings:
            blocks.append("[outline: no headings]")
        if truncated:
            blocks.append(f"[truncated: showing {len(headings)} headings]")
        return "\n".join(blocks)
    if tier == "l1":
        overview, overview_lines, truncated = _overview(lines)
        blocks = [header, overview]
        if truncated:
            blocks.append(f"[truncated: showing {overview_lines} of {total_lines} lines]")
        entities = _bounded_entities(record)
        if entities:
            blocks.append(f"entities: {', '.join(entities)}")
        anchors = record_anchors(record)
        if anchors:
            blocks.append(
                "anchors: "
                + ", ".join(f"{anchor['id']} ({anchor['relation']})" for anchor in anchors)
            )
        return "\n".join(blocks)
    if tier == "l2":
        content = "\n".join(lines)
        return f"{header}\n{content}"
    raise DisclosureError("invalid_tier", _INVALID_TIER_DETAIL)


def _coerce_line(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DisclosureError("invalid_range", f"{field} must be an integer")
    return value


def slice_memory_content(
    record: MemoryRecord,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
) -> dict[str, Any]:
    """Slice canonical memory content with 1-based inclusive line numbers.

    Redaction runs before lines are split, so the returned line numbers and
    content always agree. Ranges past EOF clip (``clipped_at_eof``); a start
    past EOF returns an empty slice (``empty``, ``lines: []``). A request
    wider than :data:`MAX_SLICE_LINES` is clipped to the documented bound and
    reports ``truncated`` plus ``next_start``. Malformed, zero, negative and
    reversed ranges raise :class:`DisclosureError`.
    """
    lines = memory_content_lines(record)
    total_lines = len(lines)

    start = 1 if start_line is None else _coerce_line(start_line, "start_line")
    if start < 1:
        raise DisclosureError("invalid_range", "start_line must be >= 1")

    requested_end = (
        start + MAX_SLICE_LINES - 1 if end_line is None else _coerce_line(end_line, "end_line")
    )
    explicit_end = end_line is not None
    if requested_end < 1:
        raise DisclosureError("invalid_range", "end_line must be >= 1")
    if requested_end < start:
        raise DisclosureError("reversed_range", "end_line must be >= start_line")

    bound_truncated = requested_end - start + 1 > MAX_SLICE_LINES
    bounded_end = start + MAX_SLICE_LINES - 1 if bound_truncated else requested_end
    last_selected = min(bounded_end, total_lines)
    selected = [] if start > total_lines else lines[start - 1 : last_selected]
    empty = not selected

    return {
        "ok": True,
        "id": record.id,
        "scope": record.scope,
        "version": record.version,
        "type": record.type,
        "status": record.status,
        "total_lines": total_lines,
        "start_line": start,
        "end_line": last_selected if not empty else None,
        "requested_end_line": requested_end,
        "max_lines": MAX_SLICE_LINES,
        "line_count": len(selected),
        "truncated": bound_truncated,
        "clipped_at_eof": explicit_end and (not bound_truncated) and requested_end > total_lines,
        "empty": empty,
        "next_start": (
            last_selected + 1 if bound_truncated and last_selected < total_lines else None
        ),
        "lines": selected,
        "content": "\n".join(selected),
    }
