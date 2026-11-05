"""Literal search over canonical memory Markdown.

Hybrid retrieval answers "what is relevant?" with ranked, fuzzy evidence.
Sometimes an agent needs the opposite: "where does this exact string appear?".
That question is answered better by the canonical Markdown itself than by an
index, because the Markdown *is* the source of truth — a grep cannot be stale,
cannot miss a hand-edited file, and needs no rebuild.

This module reads canonical files through the same bounded reader the doctor
uses, so it works on a scope that has never been indexed and never initializes
a missing vault. It is deliberately separate from ``hybrid_search``: no ranking,
no embeddings, no eligibility filtering. It reports literal line matches and
leaves relevance to the caller.

Every matched line is redacted before it is returned. Redaction already runs
before anything is written, so in practice this is idempotent; it is applied
again here because a grep result is quoted verbatim into an agent's context and
must not become the one path that echoes a secret that slipped through.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .canonical_files import iter_canonical_paths, parse_canonical_file
from .categories import normalize_categories
from .models import MemoryRecord
from .redaction import redact_secrets

MAX_RESULTS = 200
"""Maximum matched lines reported in one response."""

MAX_CONTEXT_LINES = 5
"""Maximum context lines reported before and after each match."""


@dataclass(frozen=True)
class GrepMatch:
    """One matched line inside one canonical memory file."""

    memory_id: str
    rel_path: str
    summary: str
    status: str
    categories: list[str]
    line: int
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "rel_path": self.rel_path,
            "summary": self.summary,
            "status": self.status,
            "categories": list(self.categories),
            "line": self.line,
            "text": self.text,
        }


def _compile(pattern: str, *, regex: bool, ignore_case: bool) -> re.Pattern[str]:
    flags = re.IGNORECASE if ignore_case else 0
    if regex:
        try:
            return re.compile(pattern, flags)
        except re.error as exc:
            raise ValueError(f"invalid regex: {exc}") from exc
    return re.compile(re.escape(pattern), flags)


def grep_memories(
    scope_dir: Path,
    pattern: str,
    *,
    regex: bool = False,
    ignore_case: bool = False,
    limit: int = MAX_RESULTS,
    context: int = 0,
    status: str | None = None,
) -> dict[str, Any]:
    """Search canonical memory Markdown for a literal (or regex) pattern.

    ``scope_dir`` is a single scope's directory. The scope is read directly from
    disk, so no index is opened, none is created and none is trusted: a file the
    index has never seen is still searched.

    Results are capped at ``limit`` matches (and therefore at ``limit`` files
    read to completion); ``truncated`` reports whether the cap was reached, so a
    caller never mistakes a bounded answer for a complete one. Malformed files
    are skipped with a stable reason rather than parsed permissively, which
    would invent an ID for a file that has none.
    """
    if not pattern:
        raise ValueError("empty pattern")
    limit = max(1, int(limit))
    context = max(0, min(int(context), MAX_CONTEXT_LINES))
    compiled = _compile(pattern, regex=regex, ignore_case=ignore_case)

    matches: list[GrepMatch] = []
    skipped: list[dict[str, str]] = []
    scanned = 0
    for abs_path, rel_path in iter_canonical_paths(scope_dir):
        parsed = parse_canonical_file(abs_path, rel_path)
        record: MemoryRecord | None = parsed.record
        if record is None:
            skipped.append({"path": rel_path, "reason": parsed.problem or "unparsable_record"})
            continue
        if status is not None and record.status != status:
            continue
        scanned += 1
        try:
            text = abs_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            skipped.append({"path": rel_path, "reason": "unreadable"})
            continue
        lines = text.splitlines()
        for index, line in enumerate(lines, start=1):
            if not compiled.search(line):
                continue
            if context:
                start = max(0, index - 1 - context)
                end = min(len(lines), index + context)
                excerpt = "\n".join(lines[start:end])
            else:
                excerpt = line
            matches.append(
                GrepMatch(
                    memory_id=record.id,
                    rel_path=rel_path,
                    summary=record.summary,
                    status=record.status,
                    categories=normalize_categories(record.categories),
                    line=index,
                    text=redact_secrets(excerpt),
                )
            )
            if len(matches) >= limit:
                break
        if len(matches) >= limit:
            break

    return {
        "ok": True,
        "pattern": pattern,
        "regex": bool(regex),
        "ignore_case": bool(ignore_case),
        "scanned_files": scanned,
        "matches": [match.to_dict() for match in matches],
        "truncated": len(matches) >= limit,
        "skipped": sorted(skipped, key=lambda item: item["path"]),
    }


__all__ = ["MAX_CONTEXT_LINES", "MAX_RESULTS", "GrepMatch", "grep_memories"]
