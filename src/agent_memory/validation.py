"""Validation primitives for identifiers and scope-contained filesystem paths."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class ValidationError(ValueError):
    """An identifier or path failed a security boundary check."""


def validate_identifier(value: Any, *, kind: str = "identifier") -> str:
    """Accept one non-empty path component, never an absolute or traversing path."""
    if (
        not isinstance(value, str)
        or not _ID_RE.fullmatch(value)
        or value in {".", ".."}
        or ".." in value
    ):
        raise ValidationError(f"invalid_{kind}")
    return value


def validate_memory_id(value: Any) -> str:
    return validate_identifier(value, kind="memory_id")


def validate_session_id(value: Any) -> str:
    return validate_identifier(value, kind="session_id")


def resolve_contained(root: Path, relative: Path | str, *, kind: str = "path") -> Path:
    """Resolve a path and reject escapes, including symlinked ancestors."""
    root_resolved = root.resolve()
    candidate = root_resolved / relative
    try:
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(root_resolved)
    except (OSError, ValueError) as exc:
        raise ValidationError(f"invalid_{kind}") from exc
    return resolved
