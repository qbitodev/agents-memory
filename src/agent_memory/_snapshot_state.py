"""Canonical snapshot inventory, manifests and validation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from agent_memory.config import (
    MemoryConfig,
    load_config,
)
from agent_memory.models import MemoryScope

MANIFEST_VERSION = 1
SNAPSHOTS_DIRNAME = "snapshots"
MEMORIES_DIRNAME = "memories"
CONFIG_REL = "config.yaml"
MAX_RELATIVE_PATH_CHARS = 2048
_SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]{0,32}$")
_ABSENT_ROOTS = (CONFIG_REL, MEMORIES_DIRNAME)


class SnapshotError(Exception):
    """A snapshot operation failed with a stable, inspectable code."""

    def __init__(self, code: str, detail: str | None = None, **extra: Any) -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail
        self.extra = extra

    def as_result(
        self,
        *,
        scope: str | None = None,
        scope_dir: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": self.code,
            "detail": self.detail,
        }
        if scope is not None:
            payload["scope"] = scope
        if scope_dir is not None:
            payload["scope_dir"] = scope_dir
        payload.update(self.extra)
        return payload


@dataclass(frozen=True)
class SnapshotFile:
    path: str
    size: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "size": self.size, "sha256": self.sha256}


@dataclass(frozen=True)
class SnapshotManifest:
    manifest_version: int
    id: str
    created_at: str
    scope: str
    kind: str
    reason: str | None
    files: tuple[SnapshotFile, ...]
    absent: tuple[str, ...]
    restores: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "manifest_version": self.manifest_version,
            "id": self.id,
            "created_at": self.created_at,
            "scope": self.scope,
            "kind": self.kind,
            "reason": self.reason,
            "files": [entry.to_dict() for entry in self.files],
            "absent": list(self.absent),
        }
        if self.restores is not None:
            payload["restores"] = self.restores
        return payload

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "scope": self.scope,
            "kind": self.kind,
            "reason": self.reason,
            "file_count": len(self.files),
            "total_size": sum(entry.size for entry in self.files),
            "absent": list(self.absent),
            "restores": self.restores,
        }


@dataclass(frozen=True)
class _ScopeContext:
    scope: MemoryScope
    scope_dir: Path
    config: MemoryConfig


# ---------------------------------------------------------------------------
# Scope resolution
# ---------------------------------------------------------------------------


def _resolve_scope(
    *,
    scope: MemoryScope,
    cwd: Path | str | None,
    global_dir: Path | str | None,
    project_dir: Path | str | None,
    config: MemoryConfig | None,
) -> _ScopeContext:
    if scope not in ("project", "global"):
        raise SnapshotError("invalid_scope", f"unsupported scope: {scope}")
    cfg = config or load_config(cwd=cwd, global_dir=global_dir, project_dir=project_dir)
    if scope == "project":
        if cfg.project_dir is None or not Path(cfg.project_dir).is_dir():
            raise SnapshotError(
                "project_scope_unavailable",
                "no project vault exists; snapshots never initialize one",
            )
        scope_dir = Path(cfg.project_dir)
    else:
        scope_dir = Path(cfg.global_dir)
        if not scope_dir.is_dir():
            raise SnapshotError(
                "scope_not_found",
                "global vault does not exist; snapshots never initialize one",
            )
    return _ScopeContext(scope=scope, scope_dir=scope_dir.resolve(), config=cfg)


def _result_context(ctx: _ScopeContext | None) -> dict[str, Any]:
    if ctx is None:
        return {}
    return {"scope_dir": str(ctx.scope_dir)}


# ---------------------------------------------------------------------------
# Inventory / capture helpers
# ---------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _read_stable_bytes(path: Path) -> bytes:
    """Read one regular file, rejecting symlinks/specials and mid-read churn."""
    before = path.lstat()
    if stat.S_ISLNK(before.st_mode):
        raise SnapshotError(
            "symlink_not_supported", f"symlink is not snapshot content: {path.name}"
        )
    if not stat.S_ISREG(before.st_mode):
        raise SnapshotError(
            "unsupported_file_type", f"special file is not snapshot content: {path}"
        )
    before_stat = (before.st_size, before.st_mtime_ns)
    data = path.read_bytes()
    after = path.lstat()
    if (after.st_size, after.st_mtime_ns) != before_stat:
        raise SnapshotError("conflicting_write", f"file changed while being captured: {path.name}")
    return data


def _walk_error(exc: OSError) -> None:
    raise SnapshotError("unreadable_path", f"cannot read canonical path: {type(exc).__name__}")


def _inventory(scope_dir: Path) -> tuple[dict[str, tuple[Path, int, int]], list[str]]:
    """List owned canonical files and captured absences.

    Only ``memories/**`` regular files and ``config.yaml`` are owned. In-flight
    ``.tmp_*`` files left by the atomic writer are not published content.
    """
    memories = scope_dir / MEMORIES_DIRNAME
    out: dict[str, tuple[Path, int, int]] = {}
    absent: list[str] = []
    if memories.is_symlink():
        raise SnapshotError("symlink_ancestry", "memories/ must not be a symlink")
    if memories.exists() and not memories.is_dir():
        raise SnapshotError("unsupported_file_type", "memories is not a directory")
    if not memories.exists():
        absent.append(MEMORIES_DIRNAME)
    else:
        for dirpath, dirnames, filenames in os.walk(
            memories, followlinks=False, onerror=_walk_error
        ):
            root = Path(dirpath)
            for dirname in list(dirnames):
                candidate = root / dirname
                if candidate.is_symlink():
                    rel = candidate.relative_to(scope_dir).as_posix()
                    raise SnapshotError(
                        "symlink_ancestry", f"symlinked directory in canonical tree: {rel}"
                    )
            for filename in filenames:
                path = root / filename
                if filename.startswith(".tmp_"):
                    continue
                rel = path.relative_to(scope_dir).as_posix()
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    raise SnapshotError(
                        "symlink_ancestry", f"symlinked file in canonical tree: {rel}"
                    )
                if not stat.S_ISREG(info.st_mode):
                    raise SnapshotError("unsupported_file_type", f"special file: {rel}")
                out[rel] = (path, info.st_size, info.st_mtime_ns)

    config_path = scope_dir / CONFIG_REL
    if config_path.is_symlink():
        raise SnapshotError("symlink_ancestry", "config.yaml must not be a symlink")
    if config_path.exists():
        info = config_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise SnapshotError("unsupported_file_type", "config.yaml is not a regular file")
        out[CONFIG_REL] = (config_path, info.st_size, info.st_mtime_ns)
    else:
        absent.append(CONFIG_REL)
    return out, sorted(absent)


def _inventory_stats(inventory: dict[str, tuple[Path, int, int]]) -> dict[str, tuple[int, int]]:
    return {rel: (size, mtime) for rel, (_path, size, mtime) in inventory.items()}


def _capture(scope_dir: Path) -> tuple[dict[str, bytes], list[str]]:
    """Read a stable inventory, detecting conflicting writes."""
    inventory, absent = _inventory(scope_dir)
    captured: dict[str, bytes] = {}
    for rel in sorted(inventory):
        path = inventory[rel][0]
        captured[rel] = _read_stable_bytes(path)
    after, absent_after = _inventory(scope_dir)
    if absent_after != absent or _inventory_stats(after) != _inventory_stats(inventory):
        raise SnapshotError(
            "conflicting_write",
            "canonical files changed while the snapshot was being captured",
        )
    return captured, absent


def _current_state(scope_dir: Path) -> dict[str, tuple[int, str]]:
    """Return owned relative paths mapped to ``(size, sha256)`` from disk."""
    inventory, _absent = _inventory(scope_dir)
    state: dict[str, tuple[int, str]] = {}
    for rel in sorted(inventory):
        data = _read_stable_bytes(inventory[rel][0])
        state[rel] = (len(data), _sha256_bytes(data))
    after, _ = _inventory(scope_dir)
    if _inventory_stats(after) != _inventory_stats(inventory):
        raise SnapshotError(
            "conflicting_write", "canonical files changed while the plan was computed"
        )
    return state


def _current_hashes(scope_dir: Path) -> dict[str, str]:
    return {path: digest for path, (_size, digest) in _current_state(scope_dir).items()}


# ---------------------------------------------------------------------------
# ID / path / manifest validation
# ---------------------------------------------------------------------------


def _validate_snapshot_id(snapshot_id: Any) -> str:
    if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID_RE.match(snapshot_id):
        raise SnapshotError("invalid_snapshot_id", "snapshot IDs are single safe path names")
    if snapshot_id.strip() != snapshot_id or ".." in snapshot_id:
        raise SnapshotError("invalid_snapshot_id", "snapshot IDs must not contain '..'")
    return snapshot_id


def _new_snapshot_id(now: datetime | None = None) -> str:
    instant = now or datetime.now(UTC)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    stamp = instant.astimezone(UTC).strftime("%Y%m%dT%H%M%S%f")
    return f"snap-{stamp}-{uuid.uuid4().hex[:8]}"


def _iso_timestamp(now: datetime | None = None) -> str:
    instant = now or datetime.now(UTC)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    return instant.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _validate_relative_path(path: Any) -> str:
    if not isinstance(path, str) or not path:
        raise SnapshotError("path_invalid", "manifest paths must be non-empty strings")
    if len(path) > MAX_RELATIVE_PATH_CHARS:
        raise SnapshotError("path_invalid", "manifest path is too long")
    if "\x00" in path or "\\" in path:
        raise SnapshotError("path_invalid", "manifest paths use POSIX separators only")
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise SnapshotError("path_invalid", "absolute manifest paths are not allowed")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise SnapshotError("path_invalid", f"traversing or empty path component: {path}")
    if PurePosixPath(path).is_absolute() or str(PurePosixPath(path)) != path:
        raise SnapshotError("path_invalid", f"non-normalized manifest path: {path}")
    if path == CONFIG_REL:
        return path
    if not path.startswith(f"{MEMORIES_DIRNAME}/") or path == MEMORIES_DIRNAME:
        raise SnapshotError("path_invalid", f"path is outside the owned canonical set: {path}")
    return path


def _assert_no_symlink_ancestors(root: Path, rel: str, *, code: str) -> None:
    current = root
    for part in PurePosixPath(rel).parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise SnapshotError(code, f"symlinked path ancestor for {rel}")
        if current.exists() and not current.is_dir():
            raise SnapshotError("invalid_destination_path", f"non-directory ancestor for {rel}")
        if not current.exists():
            break


def _parse_manifest(
    raw: Any,
    *,
    snapshot_id: str,
    expected_scope: MemoryScope,
) -> SnapshotManifest:
    if not isinstance(raw, dict):
        raise SnapshotError("manifest_invalid", "manifest root must be an object")
    version = raw.get("manifest_version")
    if isinstance(version, bool) or version != MANIFEST_VERSION:
        raise SnapshotError(
            "unsupported_manifest_version",
            f"supported manifest version is {MANIFEST_VERSION}",
        )
    if raw.get("id") != snapshot_id:
        raise SnapshotError("manifest_id_mismatch", "manifest ID does not match its directory")
    if raw.get("scope") != expected_scope:
        raise SnapshotError("scope_mismatch", "manifest scope does not match the selected scope")
    created_at = raw.get("created_at")
    if not isinstance(created_at, str) or not created_at.strip():
        raise SnapshotError("manifest_invalid", "created_at must be an ISO timestamp")
    try:
        parsed_created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SnapshotError("manifest_invalid", f"invalid created_at: {exc}") from exc
    if parsed_created.tzinfo is None:
        raise SnapshotError("manifest_invalid", "created_at must include a timezone")
    kind = raw.get("kind")
    if not isinstance(kind, str) or not _KIND_RE.match(kind):
        raise SnapshotError("manifest_invalid", "invalid snapshot kind")
    reason = raw.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise SnapshotError("manifest_invalid", "reason must be a string or null")
    restores = raw.get("restores")
    if restores is not None:
        if not isinstance(restores, str):
            raise SnapshotError("manifest_invalid", "restores must be a snapshot ID or null")
        _validate_snapshot_id(restores)

    raw_files = raw.get("files")
    if not isinstance(raw_files, list):
        raise SnapshotError("manifest_invalid", "files must be a list")
    files: list[SnapshotFile] = []
    seen: set[str] = set()
    for item in raw_files:
        if not isinstance(item, dict):
            raise SnapshotError("manifest_invalid", "file entries must be objects")
        path = _validate_relative_path(item.get("path"))
        if path in seen:
            raise SnapshotError("duplicate_path", f"duplicate manifest path: {path}")
        seen.add(path)
        size = item.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise SnapshotError("manifest_invalid", f"invalid size for {path}")
        digest = item.get("sha256")
        if not isinstance(digest, str) or not _SHA256_RE.match(digest):
            raise SnapshotError("manifest_invalid", f"invalid sha256 for {path}")
        entry_type = item.get("type", "file")
        if entry_type != "file":
            raise SnapshotError("unsupported_entry_type", f"unsupported entry type for {path}")
        files.append(SnapshotFile(path=path, size=size, sha256=digest))

    raw_absent = raw.get("absent", [])
    if not isinstance(raw_absent, list):
        raise SnapshotError("manifest_invalid", "absent must be a list")
    absent: list[str] = []
    for item in raw_absent:
        if not isinstance(item, str) or item not in _ABSENT_ROOTS:
            raise SnapshotError("manifest_invalid", "absent entries must be owned root paths")
        if item in absent:
            raise SnapshotError("duplicate_path", f"duplicate absent entry: {item}")
        absent.append(item)
    if MEMORIES_DIRNAME in absent and any(
        entry.path.startswith(f"{MEMORIES_DIRNAME}/") for entry in files
    ):
        raise SnapshotError("manifest_invalid", "memories is recorded absent but has file entries")
    if CONFIG_REL in absent and any(entry.path == CONFIG_REL for entry in files):
        raise SnapshotError("manifest_invalid", "config.yaml is recorded both present and absent")

    return SnapshotManifest(
        manifest_version=MANIFEST_VERSION,
        id=snapshot_id,
        created_at=created_at,
        scope=expected_scope,
        kind=kind,
        reason=reason,
        files=tuple(files),
        absent=tuple(sorted(absent)),
        restores=restores,
    )


def _walk_payload(payload_root: Path) -> set[str]:
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(
        payload_root, followlinks=False, onerror=_walk_error
    ):
        root = Path(dirpath)
        for dirname in dirnames:
            candidate = root / dirname
            if candidate.is_symlink():
                found.add(candidate.relative_to(payload_root).as_posix())
        for filename in filenames:
            found.add((root / filename).relative_to(payload_root).as_posix())
    return found


def _load_manifest(
    scope_dir: Path,
    snapshot_id: str,
    *,
    expected_scope: MemoryScope,
    verify_payload: bool,
) -> SnapshotManifest:
    _validate_snapshot_id(snapshot_id)
    snapshots_root = scope_dir / SNAPSHOTS_DIRNAME
    if snapshots_root.is_symlink():
        raise SnapshotError("symlink_not_supported", "snapshots/ must not be a symlink")
    snapshot_dir = snapshots_root / snapshot_id
    if snapshot_dir.is_symlink() or not snapshot_dir.is_dir():
        raise SnapshotError("snapshot_not_found", f"snapshot not found: {snapshot_id}")
    manifest_path = snapshot_dir / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise SnapshotError("manifest_invalid", "snapshot has no readable manifest")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotError(
            "manifest_invalid", f"manifest is unreadable: {type(exc).__name__}"
        ) from exc
    manifest = _parse_manifest(raw, snapshot_id=snapshot_id, expected_scope=expected_scope)
    payload_root = snapshot_dir / "payload"
    if payload_root.is_symlink() or not payload_root.is_dir():
        raise SnapshotError("payload_missing", "snapshot payload directory is missing")
    if verify_payload:
        _verify_payload(snapshot_dir, manifest)
    return manifest


def _verify_payload(snapshot_dir: Path, manifest: SnapshotManifest) -> None:
    payload_root = snapshot_dir / "payload"
    if payload_root.is_symlink() or not payload_root.is_dir():
        raise SnapshotError("payload_missing", "snapshot payload directory is missing")
    expected = {entry.path for entry in manifest.files}
    for entry in manifest.files:
        _assert_no_symlink_ancestors(payload_root, entry.path, code="symlink_ancestry")
        path = payload_root / entry.path
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            raise SnapshotError("payload_missing", f"missing payload file: {entry.path}") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise SnapshotError(
                "payload_not_regular_file", f"payload is not a regular file: {entry.path}"
            )
        data = path.read_bytes()
        if len(data) != entry.size:
            raise SnapshotError("payload_size_mismatch", f"payload size mismatch: {entry.path}")
        if _sha256_bytes(data) != entry.sha256:
            raise SnapshotError("payload_hash_mismatch", f"payload hash mismatch: {entry.path}")
    extra = _walk_payload(payload_root) - expected
    if extra:
        raise SnapshotError(
            "unexpected_payload_file", f"unexpected payload file: {sorted(extra)[0]}"
        )
