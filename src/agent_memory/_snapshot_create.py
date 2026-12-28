"""Capture and atomically publish a canonical snapshot."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_memory._fsio import write_text_lf
from agent_memory._snapshot_state import (
    _KIND_RE,
    MANIFEST_VERSION,
    SNAPSHOTS_DIRNAME,
    SnapshotError,
    SnapshotFile,
    SnapshotManifest,
    _capture,
    _iso_timestamp,
    _new_snapshot_id,
    _resolve_scope,
    _result_context,
    _ScopeContext,
    _sha256_bytes,
    _validate_snapshot_id,
)
from agent_memory.config import (
    DEFAULT_GITIGNORE,
    MemoryConfig,
)
from agent_memory.models import MemoryScope

MAX_REASON_CHARS = 1000
_IGNORE_ENTRY = "snapshots/"


def _normalize_reason(reason: Any) -> str | None:
    if reason is None:
        return None
    if not isinstance(reason, str):
        raise SnapshotError("invalid_reason", "reason must be a string")
    text = reason.strip()
    if not text:
        return None
    if len(text) > MAX_REASON_CHARS:
        raise SnapshotError("invalid_reason", f"reason exceeds {MAX_REASON_CHARS} characters")
    return text


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _ensure_snapshots_root(scope_dir: Path) -> Path:
    root = scope_dir / SNAPSHOTS_DIRNAME
    if root.is_symlink():
        raise SnapshotError("symlink_not_supported", "snapshots/ must not be a symlink")
    if root.exists() and not root.is_dir():
        raise SnapshotError("unsupported_file_type", "snapshots is not a directory")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _scope_in_git_worktree(scope_dir: Path) -> bool:
    """True when the scope (or an ancestor) belongs to a Git worktree.

    This is a filesystem check only: snapshot code never runs Git commands and
    never modifies Git metadata. It lets the narrow ``snapshots/`` ignore entry
    be added where a scope's own ``.gitignore`` would otherwise omit it.
    """
    current = scope_dir
    while True:
        if (current / ".git").exists():
            return True
        if current.parent == current:
            return False
        current = current.parent


def _ensure_snapshots_ignore(scope_dir: Path) -> str:
    """Preserve existing ignore text and add the narrow snapshots entry."""
    gitignore = scope_dir / ".gitignore"
    if gitignore.is_symlink():
        return "symlink"
    if gitignore.exists():
        try:
            raw = gitignore.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return "unreadable"
        lines = text.splitlines()
        normalized = {line.strip().rstrip("/") for line in lines if line.strip()}
        if SNAPSHOTS_DIRNAME in normalized:
            return "unchanged"
        suffix = b"" if not raw or raw.endswith(b"\n") else b"\n"
        # Append bytes rather than rewriting through universal-newline
        # translation so existing CRLF/LF content is preserved exactly.
        gitignore.write_bytes(raw + suffix + _IGNORE_ENTRY.encode("utf-8") + b"\n")
        return "updated"
    if _scope_in_git_worktree(scope_dir):
        write_text_lf(gitignore, f"{DEFAULT_GITIGNORE}{_IGNORE_ENTRY}\n")
        return "created"
    return "absent"


def _publish_snapshot(
    scope_dir: Path,
    *,
    captured: dict[str, bytes],
    absent: list[str],
    scope: MemoryScope,
    reason: str | None,
    kind: str,
    restores: str | None,
    now: datetime | None,
) -> SnapshotManifest:
    snapshots_root = _ensure_snapshots_root(scope_dir)
    snapshot_id = _new_snapshot_id(now)
    final_dir = snapshots_root / snapshot_id
    if final_dir.exists() or final_dir.is_symlink():
        raise SnapshotError("snapshot_exists", "generated snapshot ID already exists")
    temp_dir = Path(tempfile.mkdtemp(prefix=f".tmp-{snapshot_id}-", dir=str(snapshots_root)))
    try:
        payload_root = temp_dir / "payload"
        payload_root.mkdir()
        entries: list[SnapshotFile] = []
        for rel in sorted(captured):
            data = captured[rel]
            _write_bytes(payload_root / rel, data)
            entries.append(SnapshotFile(path=rel, size=len(data), sha256=_sha256_bytes(data)))
        manifest = SnapshotManifest(
            manifest_version=MANIFEST_VERSION,
            id=snapshot_id,
            created_at=_iso_timestamp(now),
            scope=scope,
            kind=kind,
            reason=reason,
            files=tuple(entries),
            absent=tuple(sorted(absent)),
            restores=restores,
        )
        manifest_bytes = (
            json.dumps(manifest.to_dict(), indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
        )
        _write_bytes(temp_dir / "manifest.json", manifest_bytes)
        os.replace(temp_dir, final_dir)
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return manifest


def _create_snapshot(
    ctx: _ScopeContext,
    *,
    reason: str | None,
    kind: str,
    restores: str | None,
    now: datetime | None,
) -> dict[str, Any]:
    if not _KIND_RE.match(kind):
        raise SnapshotError("invalid_kind", "snapshot kind must be a simple lowercase token")
    normalized_reason = _normalize_reason(reason)
    captured, absent = _capture(ctx.scope_dir)
    manifest = _publish_snapshot(
        ctx.scope_dir,
        captured=captured,
        absent=absent,
        scope=ctx.scope,
        reason=normalized_reason,
        kind=kind,
        restores=restores,
        now=now,
    )
    try:
        # Only an explicit user snapshot may add the narrow ignore entry. A
        # pre-restore safety backup must not mutate the working tree/Git state
        # while restore is in progress.
        gitignore_state = _ensure_snapshots_ignore(ctx.scope_dir) if kind == "manual" else "skipped"
    except OSError:
        # The snapshot is already published atomically; report the ignore
        # maintenance failure without pretending publication failed.
        gitignore_state = "error"
    return {
        "ok": True,
        "id": manifest.id,
        "snapshot": manifest.summary(),
        "scope": ctx.scope,
        "scope_dir": str(ctx.scope_dir),
        "file_count": len(manifest.files),
        "total_size": sum(entry.size for entry in manifest.files),
        "absent": list(manifest.absent),
        "excluded": [
            "memory.db",
            "memory.db-wal",
            "memory.db-shm",
            "snapshots/",
            "working/",
            "transcripts/",
            ".git/",
            ".gitignore",
            "adapter configuration",
            "unrelated root files",
        ],
        "gitignore": gitignore_state,
    }


def create_snapshot(
    *,
    scope: MemoryScope = "project",
    cwd: Path | str | None = None,
    global_dir: Path | str | None = None,
    project_dir: Path | str | None = None,
    config: MemoryConfig | None = None,
    reason: str | None = None,
    kind: str = "manual",
    restores: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Capture one immutable snapshot of the selected scope's canonical files."""
    ctx: _ScopeContext | None = None
    try:
        if restores is not None:
            _validate_snapshot_id(restores)
        ctx = _resolve_scope(
            scope=scope,
            cwd=cwd,
            global_dir=global_dir,
            project_dir=project_dir,
            config=config,
        )
        return _create_snapshot(ctx, reason=reason, kind=kind, restores=restores, now=now)
    except SnapshotError as exc:
        return exc.as_result(scope=scope, **_result_context(ctx))
    except OSError as exc:
        return SnapshotError("publish_failed", f"{type(exc).__name__}: {exc}").as_result(
            scope=scope, **_result_context(ctx)
        )
    except Exception as exc:
        return SnapshotError("internal_error", f"{type(exc).__name__}: {exc}").as_result(
            scope=scope, **_result_context(ctx)
        )
