"""Contained working-state file discovery and parsing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import SessionWorkingState


def sorted_working_files(working: Path) -> list[Path]:
    """Return regular, scope-contained JSON state files, newest first."""
    candidates: list[Path] = []
    for candidate in working.iterdir():
        if candidate.suffix != ".json" or candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            candidate.resolve(strict=True).relative_to(working.resolve())
        except (OSError, ValueError):
            continue
        candidates.append(candidate)
    candidates.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    return candidates


def read_working_state_file(path: Path) -> SessionWorkingState | None:
    """Read one working-state file, ignoring malformed or unreadable JSON."""
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return SessionWorkingState.from_dict(data)
