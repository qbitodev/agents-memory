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

import importlib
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


MAX_PATTERN_LENGTH = 256
"""Maximum authored regular-expression length."""

MAX_LINE_LENGTH = 4096
"""Maximum line length subjected to regular-expression matching."""

MAX_SCAN_CHARS = 2_000_000
"""Maximum canonical text examined by one grep request."""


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
        if len(pattern) > MAX_PATTERN_LENGTH:
            raise ValueError("regex pattern too long")
        try:
            return re.compile(pattern, flags)
        except re.error as exc:
            raise ValueError(f"invalid regex: {exc}") from exc
    return re.compile(re.escape(pattern), flags)


def _validate_safe_regex(pattern: str) -> None:
    """Reject nested variable-length repetitions in Python regex patterns.

    The :mod:`re` engine has no portable timeout. Patterns such as ``(a+)+``
    can backtrack catastrophically on a short non-matching line, so grep rejects
    a variable-length quantifier nested inside another variable-length group.
    Literals, classes, anchors, alternation, and ordinary quantifiers remain
    available. This conservative policy does not claim to detect every possible
    pathological Python regular expression.
    """
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise ValueError("regex pattern too long")
    try:
        parsed = importlib.import_module("re._parser").parse(pattern, 0)
    except (ImportError, re.error) as exc:
        raise ValueError(f"invalid regex: {exc}") from exc
    regex_constants = importlib.import_module("re._constants")

    def walk(tokens: Any, *, inside_repeat: bool = False) -> None:
        for opcode, argument in tokens:
            if opcode is regex_constants.SUBPATTERN:
                _, _, _, child = argument
                walk(child, inside_repeat=inside_repeat)
            elif opcode is regex_constants.BRANCH:
                for child in argument[1]:
                    walk(child, inside_repeat=inside_repeat)
            elif opcode in (
                regex_constants.MAX_REPEAT,
                regex_constants.MIN_REPEAT,
                regex_constants.POSSESSIVE_REPEAT,
            ):
                if inside_repeat and argument[1] != 0:
                    raise ValueError("unsafe regex: nested quantifiers")
                walk(argument[2], inside_repeat=True)
            elif opcode is regex_constants.ATOMIC_GROUP:
                walk(argument, inside_repeat=inside_repeat)
            elif opcode in (
                regex_constants.ASSERT,
                regex_constants.ASSERT_NOT,
            ):
                walk(argument[1], inside_repeat=inside_repeat)
            elif opcode is regex_constants.GROUPREF_EXISTS:
                for child in argument[1:]:
                    if child is not None:
                        walk(child, inside_repeat=inside_repeat)

    walk(parsed)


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
    if regex:
        _validate_safe_regex(pattern)
    elif len(pattern) > MAX_PATTERN_LENGTH:
        raise ValueError("pattern too long")
    limit = max(1, min(int(limit), MAX_RESULTS))
    context = max(0, min(int(context), MAX_CONTEXT_LINES))
    compiled = _compile(pattern, regex=regex, ignore_case=ignore_case)

    matches: list[GrepMatch] = []
    skipped: list[dict[str, str]] = []
    scanned = 0
    scan_chars = 0
    truncated = False
    for abs_path, rel_path in iter_canonical_paths(scope_dir):
        try:
            if abs_path.stat().st_size > MAX_SCAN_CHARS:
                skipped.append({"path": rel_path, "reason": "file_too_large"})
                truncated = True
                continue
        except OSError:
            continue
        parsed = parse_canonical_file(abs_path, rel_path)
        record: MemoryRecord | None = parsed.record
        if record is None:
            skipped.append({"path": rel_path, "reason": parsed.problem or "unparsable_record"})
            continue
        if status is not None and record.status != status:
            continue
        scanned += 1
        if scan_chars >= MAX_SCAN_CHARS:
            truncated = True
            break
        lines = parsed.text.splitlines()
        for index, line in enumerate(lines, start=1):
            scan_chars += len(line)
            if scan_chars > MAX_SCAN_CHARS:
                truncated = True
                break
            # Long lines cannot be fed to Python's backtracking engine. Literal
            # search remains safe and is not subject to this regex-only cap.
            if regex and len(line) > MAX_LINE_LENGTH:
                continue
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
                truncated = True
                break
        if len(matches) >= limit or truncated:
            break

    return {
        "ok": True,
        "pattern": pattern,
        "regex": bool(regex),
        "ignore_case": bool(ignore_case),
        "scanned_files": scanned,
        "matches": [match.to_dict() for match in matches],
        "truncated": truncated,
        "skipped": sorted(skipped, key=lambda item: item["path"]),
    }


__all__ = [
    "MAX_CONTEXT_LINES",
    "MAX_LINE_LENGTH",
    "MAX_PATTERN_LENGTH",
    "MAX_RESULTS",
    "MAX_SCAN_CHARS",
    "GrepMatch",
    "grep_memories",
]
