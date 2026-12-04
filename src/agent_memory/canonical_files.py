"""Strict, side-effect-free parsing of canonical Markdown files.

Maintenance diagnostics must inspect what is actually on disk. The everyday
:meth:`MemoryRecord.from_markdown` parser is deliberately permissive: it
tolerates missing frontmatter and generates a fresh ID or timestamp when a file
omits one. That is convenient for ingestion, but a doctor that reused it would
silently turn a malformed file into a synthetic healthy record.

This module exposes one bounded reader used by the doctor and by the
derived-only rebuild. It validates the raw frontmatter envelope, YAML mapping,
stable identity and creation timestamp before constructing a record. Files that
fail validation are returned with a stable problem code instead of a record, so
callers can report them explicitly and leave them untouched.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from .models import MemoryRecord, load_frontmatter

CANONICAL_FOLDERS = ("semantic", "episodic", "skills", "staging", "archive")
"""Directories scanned for canonical records (``memories/core.md`` is excluded)."""

PROBLEM_CODES = frozenset(
    {
        "unreadable",
        "invalid_encoding",
        "missing_frontmatter",
        "unterminated_frontmatter",
        "invalid_yaml",
        "invalid_frontmatter",
        "missing_id",
        "invalid_id",
        "missing_created_at",
        "unparsable_record",
        "identity_mismatch",
    }
)


@dataclass(frozen=True)
class CanonicalFile:
    """One Markdown file under ``memories/`` with its parse outcome."""

    rel_path: str
    path: Path
    meta: dict[str, Any]
    record: MemoryRecord | None
    problem: str | None
    text: str = ""

    @property
    def valid(self) -> bool:
        return self.record is not None


def iter_canonical_paths(scope_dir: Path | str) -> Iterator[tuple[Path, str]]:
    """Yield ``(absolute path, scope-relative POSIX path)`` in stable order."""
    root = Path(scope_dir)
    memories = root / "memories"
    for sub in CANONICAL_FOLDERS:
        folder = memories / sub
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*.md")):
            if path.name == "core.md" or path.is_symlink() or not path.is_file():
                continue
            try:
                path.resolve(strict=True).relative_to(root.resolve())
            except (OSError, ValueError):
                continue
            yield path, path.relative_to(root).as_posix()


def parse_canonical_file(path: Path, rel_path: str) -> CanonicalFile:
    """Read and strictly parse one canonical file without writing anything."""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return CanonicalFile(rel_path, path, {}, None, "invalid_encoding")
    except OSError:
        return CanonicalFile(rel_path, path, {}, None, "unreadable")
    return parse_canonical_text(text, rel_path=rel_path, path=path)


def parse_canonical_text(
    text: str,
    *,
    rel_path: str,
    path: Path | None = None,
) -> CanonicalFile:
    """Validate a file's raw frontmatter envelope before trusting its record."""
    location = path or Path(rel_path)
    body = text.lstrip("\ufeff")
    lines = body.splitlines()
    if not lines or lines[0].strip() != "---":
        return CanonicalFile(rel_path, location, {}, None, "missing_frontmatter")
    closing = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
    if closing is None:
        return CanonicalFile(rel_path, location, {}, None, "unterminated_frontmatter")
    try:
        loaded = load_frontmatter("\n".join(lines[1:closing]))
    except yaml.YAMLError:
        return CanonicalFile(rel_path, location, {}, None, "invalid_yaml")
    if not isinstance(loaded, dict):
        return CanonicalFile(rel_path, location, {}, None, "invalid_frontmatter")

    raw_id = loaded.get("id")
    if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
        return CanonicalFile(rel_path, location, loaded, None, "missing_id")
    if not isinstance(raw_id, str):
        return CanonicalFile(rel_path, location, loaded, None, "invalid_id")
    created_at = loaded.get("created_at")
    if isinstance(created_at, (date, datetime)):
        # YAML 1.1 parses an unquoted ISO timestamp into a datetime. That is an
        # explicit authored value, not a missing one.
        pass
    elif not isinstance(created_at, str) or not created_at.strip():
        return CanonicalFile(rel_path, location, loaded, None, "missing_created_at")

    stripped = body.lstrip()
    raw_yaml = stripped.split("\n---", 1)[0][4:]
    same_frontmatter = stripped.startswith(("---\n", "---\r\n")) and raw_yaml.replace(
        "\r\n", "\n"
    ).strip("\n") == "\n".join(lines[1:closing]).strip("\n")
    try:
        record = MemoryRecord.from_markdown(
            body, rel_path=rel_path, frontmatter=loaded if same_frontmatter else None
        )
    except Exception:
        return CanonicalFile(rel_path, location, loaded, None, "unparsable_record")
    if record.id != raw_id.strip():
        return CanonicalFile(rel_path, location, loaded, None, "identity_mismatch")
    return CanonicalFile(rel_path, location, loaded, record, None, text)


__all__ = [
    "CANONICAL_FOLDERS",
    "PROBLEM_CODES",
    "CanonicalFile",
    "iter_canonical_paths",
    "parse_canonical_file",
    "parse_canonical_text",
]
