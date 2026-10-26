"""Scoped canonical snapshots with immutable manifests and safe restore.

A snapshot is a point-in-time copy of one vault's canonical files:

* ``memories/**`` — semantic, episodic, skill assets (including sibling
  scripts), staging, archive and ``core.md``, preserving malformed files;
* ``config.yaml`` — its content when present, or a recorded absence.

Everything else is deliberately excluded: the rebuildable SQLite index and
its WAL/SHM files, ``working/`` and ``transcripts/`` runtime state, Git
metadata and ``.gitignore`` content, snapshots themselves, adapter
configuration (which lives outside the scope) and unrelated root files.

Each snapshot is published atomically under ``<scope>/snapshots/<id>/`` with a
versioned ``manifest.json`` and a ``payload/`` tree that mirrors the owned
relative paths. Publication happens by renaming a fully written temporary
directory, so a list operation never sees a half-written snapshot.

Read-only operations (``list``/``diff``/``preview``) never construct a
:class:`~agent_memory.store.ScopeStore`, create runtime directories or write a
database. Restore validates the manifest and payload first, publishes a
mandatory pre-restore safety snapshot, replaces exactly the owned canonical
set (including deletions and configuration absence), reloads the effective
configuration and rebuilds the selected derived index. The shared safety
ingress runs during that rebuild, so a restored suspicious payload is
quarantined instead of becoming active merely because it came from a
snapshot.

The module intentionally uses no Git commands and never touches host Git
metadata. The cooperative ``scope_mutation`` lock (the same lock used by
correction transitions) serializes restore against other multi-file writes;
it may create the usual runtime lock file but never rewrites runtime content.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from agent_memory.config import (
    DEFAULT_GITIGNORE,
    MemoryConfig,
    load_config,
)
from agent_memory.corrections import scope_mutation
from agent_memory.embeddings import get_embedding_provider
from agent_memory.models import MemoryRecord, MemoryScope
from agent_memory.store import ScopeStore

MANIFEST_VERSION = 1
SNAPSHOTS_DIRNAME = "snapshots"
MEMORIES_DIRNAME = "memories"
CONFIG_REL = "config.yaml"
MAX_REASON_CHARS = 1000
MAX_RELATIVE_PATH_CHARS = 2048
_SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]{0,32}$")
_ABSENT_ROOTS = (CONFIG_REL, MEMORIES_DIRNAME)
_IGNORE_ENTRY = "snapshots/"

RestoreKind = Literal["add", "replace", "delete"]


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


@dataclass(frozen=True)
class _RestoreOperation:
    kind: RestoreKind
    path: str
    dest: Path
    payload: Path | None
    snapshot_sha256: str | None
    snapshot_size: int | None
    current_sha256: str | None
    current_size: int | None

    def to_plan_dict(self) -> dict[str, Any]:
        if self.kind == "delete":
            return {
                "path": self.path,
                "kind": self.kind,
                "current_sha256": self.current_sha256,
                "current_size": self.current_size,
            }
        if self.kind == "add":
            return {
                "path": self.path,
                "kind": self.kind,
                "sha256": self.snapshot_sha256,
                "size": self.snapshot_size,
            }
        return {
            "path": self.path,
            "kind": self.kind,
            "snapshot_sha256": self.snapshot_sha256,
            "snapshot_size": self.snapshot_size,
            "current_sha256": self.current_sha256,
            "current_size": self.current_size,
        }


@dataclass(frozen=True)
class _RestorePlan:
    manifest: SnapshotManifest
    operations: tuple[_RestoreOperation, ...]
    unchanged: int
    current_hashes: dict[str, str]
    config_after_present: bool

    def additions(self) -> list[dict[str, Any]]:
        return [op.to_plan_dict() for op in self.operations if op.kind == "add"]

    def replacements(self) -> list[dict[str, Any]]:
        return [op.to_plan_dict() for op in self.operations if op.kind == "replace"]

    def deletions(self) -> list[dict[str, Any]]:
        return [op.to_plan_dict() for op in self.operations if op.kind == "delete"]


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


# ---------------------------------------------------------------------------
# Publication
# ---------------------------------------------------------------------------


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
        gitignore.write_text(f"{DEFAULT_GITIGNORE}{_IGNORE_ENTRY}\n", encoding="utf-8")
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


# ---------------------------------------------------------------------------
# Public: create / list / diff
# ---------------------------------------------------------------------------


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


def list_snapshots(
    *,
    scope: MemoryScope = "project",
    cwd: Path | str | None = None,
    global_dir: Path | str | None = None,
    project_dir: Path | str | None = None,
    config: MemoryConfig | None = None,
) -> dict[str, Any]:
    """List published snapshots without initializing, syncing or writing anything."""
    ctx: _ScopeContext | None = None
    try:
        ctx = _resolve_scope(
            scope=scope,
            cwd=cwd,
            global_dir=global_dir,
            project_dir=project_dir,
            config=config,
        )
        root = ctx.scope_dir / SNAPSHOTS_DIRNAME
        snapshots: list[dict[str, Any]] = []
        ignored: list[str] = []
        if root.is_symlink():
            raise SnapshotError("symlink_not_supported", "snapshots/ must not be a symlink")
        if root.is_dir():
            for entry in sorted(root.iterdir(), key=lambda item: item.name):
                if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                    ignored.append(entry.name)
                    continue
                try:
                    manifest = _load_manifest(
                        ctx.scope_dir,
                        entry.name,
                        expected_scope=ctx.scope,
                        verify_payload=False,
                    )
                except SnapshotError:
                    ignored.append(entry.name)
                    continue
                payload_root = entry / "payload"
                if payload_root.is_symlink() or not payload_root.is_dir():
                    # A manifest without its payload is not a finished
                    # publication and must never appear in the list.
                    ignored.append(entry.name)
                    continue
                snapshots.append(manifest.summary())
        snapshots.sort(key=lambda item: (str(item["created_at"]), str(item["id"])), reverse=True)
        return {
            "ok": True,
            "scope": ctx.scope,
            "scope_dir": str(ctx.scope_dir),
            "snapshots": snapshots,
            "ignored": ignored,
        }
    except SnapshotError as exc:
        extra = _result_context(ctx)
        return exc.as_result(scope=scope, **extra)
    except OSError as exc:
        extra = _result_context(ctx)
        return SnapshotError("snapshot_read_failed", f"{type(exc).__name__}: {exc}").as_result(
            scope=scope, **extra
        )
    except Exception as exc:
        extra = _result_context(ctx)
        return SnapshotError("internal_error", f"{type(exc).__name__}: {exc}").as_result(
            scope=scope, **extra
        )


def _diff_inventories(
    base_files: dict[str, tuple[int, str]],
    target_files: dict[str, tuple[int, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    added = [
        {"path": path, "size": target_files[path][0], "sha256": target_files[path][1]}
        for path in sorted(set(target_files) - set(base_files))
    ]
    removed = [
        {"path": path, "size": base_files[path][0], "sha256": base_files[path][1]}
        for path in sorted(set(base_files) - set(target_files))
    ]
    changed = [
        {
            "path": path,
            "base_size": base_files[path][0],
            "target_size": target_files[path][0],
            "base_sha256": base_files[path][1],
            "target_sha256": target_files[path][1],
        }
        for path in sorted(set(base_files) & set(target_files))
        if base_files[path][1] != target_files[path][1]
    ]
    return added, changed, removed


def _snapshot_descriptor(manifest: SnapshotManifest) -> dict[str, Any]:
    """Describe a snapshot as a diff endpoint without hiding its authored kind."""
    summary = manifest.summary()
    summary["snapshot_kind"] = summary["kind"]
    summary["kind"] = "snapshot"
    return summary


def diff_snapshot(
    snapshot_id: str | None = None,
    *,
    against: str | None = None,
    scope: MemoryScope = "project",
    cwd: Path | str | None = None,
    global_dir: Path | str | None = None,
    project_dir: Path | str | None = None,
    config: MemoryConfig | None = None,
) -> dict[str, Any]:
    """Directionally compare a base snapshot with current state or another snapshot."""
    ctx: _ScopeContext | None = None
    try:
        ctx = _resolve_scope(
            scope=scope,
            cwd=cwd,
            global_dir=global_dir,
            project_dir=project_dir,
            config=config,
        )
        base_id = snapshot_id or _latest_snapshot_id(ctx)
        base = _load_manifest(ctx.scope_dir, base_id, expected_scope=ctx.scope, verify_payload=True)
        base_files = {entry.path: (entry.size, entry.sha256) for entry in base.files}
        target_ref = None if against in (None, "", "current") else against
        if target_ref is None:
            target_files = _current_state(ctx.scope_dir)
            target_info: dict[str, Any] = {
                "kind": "current",
                "scope": ctx.scope,
                "file_count": len(target_files),
                "total_size": sum(size for size, _digest in target_files.values()),
            }
        else:
            target = _load_manifest(
                ctx.scope_dir, target_ref, expected_scope=ctx.scope, verify_payload=True
            )
            target_files = {entry.path: (entry.size, entry.sha256) for entry in target.files}
            target_info = _snapshot_descriptor(target)
        added, changed, removed = _diff_inventories(base_files, target_files)
        return {
            "ok": True,
            "scope": ctx.scope,
            "scope_dir": str(ctx.scope_dir),
            "base": _snapshot_descriptor(base),
            "target": target_info,
            "direction": "base->target",
            "direction_note": (
                "added = present in target and absent from base; "
                "removed = present in base and absent from target"
            ),
            "added": added,
            "changed": changed,
            "removed": removed,
        }
    except SnapshotError as exc:
        extra = _result_context(ctx)
        return exc.as_result(scope=scope, **extra)
    except OSError as exc:
        extra = _result_context(ctx)
        return SnapshotError("snapshot_read_failed", f"{type(exc).__name__}: {exc}").as_result(
            scope=scope, **extra
        )
    except Exception as exc:
        extra = _result_context(ctx)
        return SnapshotError("internal_error", f"{type(exc).__name__}: {exc}").as_result(
            scope=scope, **extra
        )


def _latest_snapshot_id(ctx: _ScopeContext) -> str:
    listing = list_snapshots(
        scope=ctx.scope,
        cwd=None,
        global_dir=ctx.config.global_dir,
        project_dir=ctx.config.project_dir,
        config=ctx.config,
    )
    snapshots = listing.get("snapshots") or []
    if not listing.get("ok") or not snapshots:
        raise SnapshotError("snapshot_not_found", "no published snapshots exist in this scope")
    return str(snapshots[0]["id"])


# ---------------------------------------------------------------------------
# Restore planning
# ---------------------------------------------------------------------------


def _plan_restore(ctx: _ScopeContext, manifest: SnapshotManifest) -> _RestorePlan:
    current_state = _current_state(ctx.scope_dir)
    current = {path: digest for path, (_size, digest) in current_state.items()}
    snapshot_files = {entry.path: entry for entry in manifest.files}
    operations: list[_RestoreOperation] = []
    unchanged = 0

    for path in sorted(snapshot_files):
        entry = snapshot_files[path]
        _assert_no_symlink_ancestors(ctx.scope_dir, path, code="symlink_ancestry")
        dest = ctx.scope_dir / path
        if dest.is_symlink():
            raise SnapshotError("symlink_ancestry", f"destination is a symlink: {path}")
        if dest.exists() and not dest.is_file():
            raise SnapshotError("invalid_destination_path", f"destination is not a file: {path}")
        payload = ctx.scope_dir / SNAPSHOTS_DIRNAME / manifest.id / "payload" / path
        current_digest = current.get(path)
        if current_digest == entry.sha256:
            unchanged += 1
            continue
        kind: RestoreKind = "add" if current_digest is None else "replace"
        operations.append(
            _RestoreOperation(
                kind=kind,
                path=path,
                dest=dest,
                payload=payload,
                snapshot_sha256=entry.sha256,
                snapshot_size=entry.size,
                current_sha256=current_digest,
                current_size=current_state[path][0] if current_digest is not None else None,
            )
        )

    for path in sorted(set(current) - set(snapshot_files)):
        _assert_no_symlink_ancestors(ctx.scope_dir, path, code="symlink_ancestry")
        dest = ctx.scope_dir / path
        if dest.is_symlink():
            raise SnapshotError("symlink_ancestry", f"destination is a symlink: {path}")
        operations.append(
            _RestoreOperation(
                kind="delete",
                path=path,
                dest=dest,
                payload=None,
                snapshot_sha256=None,
                snapshot_size=None,
                current_sha256=current[path],
                current_size=current_state[path][0],
            )
        )

    config_after_present = CONFIG_REL not in manifest.absent and CONFIG_REL in snapshot_files
    return _RestorePlan(
        manifest=manifest,
        operations=tuple(operations),
        unchanged=unchanged,
        current_hashes=current,
        config_after_present=config_after_present,
    )


def _plan_payload(plan: _RestorePlan, *, preview: bool) -> dict[str, Any]:
    return {
        "snapshot": plan.manifest.summary(),
        "preview": preview,
        "scope_dir_note": (
            "operations describe applying this snapshot over current state: "
            "additions are created, replacements overwrite, deletions remove"
        ),
        "additions": plan.additions(),
        "replacements": plan.replacements(),
        "deletions": plan.deletions(),
        "unchanged": plan.unchanged,
        "config": {
            "present_after_restore": plan.config_after_present,
            "captured_absent": list(plan.manifest.absent),
        },
        "backup_required": True,
        "derived_rebuild_required": True,
    }


def preview_restore(
    snapshot_id: str,
    *,
    scope: MemoryScope = "project",
    cwd: Path | str | None = None,
    global_dir: Path | str | None = None,
    project_dir: Path | str | None = None,
    config: MemoryConfig | None = None,
) -> dict[str, Any]:
    """Report a restore plan without writing, backing up or rebuilding anything."""
    ctx: _ScopeContext | None = None
    try:
        ctx = _resolve_scope(
            scope=scope,
            cwd=cwd,
            global_dir=global_dir,
            project_dir=project_dir,
            config=config,
        )
        manifest = _load_manifest(
            ctx.scope_dir, snapshot_id, expected_scope=ctx.scope, verify_payload=True
        )
        plan = _plan_restore(ctx, manifest)
        return {
            "ok": True,
            "id": plan.manifest.id,
            "scope": ctx.scope,
            "scope_dir": str(ctx.scope_dir),
            **_plan_payload(plan, preview=True),
        }
    except SnapshotError as exc:
        extra = _result_context(ctx)
        return exc.as_result(scope=scope, **extra)
    except OSError as exc:
        extra = _result_context(ctx)
        return SnapshotError("restore_preview_failed", f"{type(exc).__name__}: {exc}").as_result(
            scope=scope, **extra
        )
    except Exception as exc:
        extra = _result_context(ctx)
        return SnapshotError("internal_error", f"{type(exc).__name__}: {exc}").as_result(
            scope=scope, **extra
        )


# ---------------------------------------------------------------------------
# Restore application / recovery / rebuild
# ---------------------------------------------------------------------------


def _apply_operation(store: Any, operation: _RestoreOperation) -> None:
    """Apply one planned operation after re-verifying the current state."""
    dest = operation.dest
    if operation.kind == "delete":
        if dest.is_symlink():
            raise SnapshotError(
                "symlink_ancestry", f"destination became a symlink: {operation.path}"
            )
        if not dest.is_file():
            raise SnapshotError(
                "conflicting_write", f"file disappeared before deletion: {operation.path}"
            )
        if _sha256_file(dest) != operation.current_sha256:
            raise SnapshotError(
                "conflicting_write", f"file changed before deletion: {operation.path}"
            )
        dest.unlink()
        return

    if dest.is_symlink():
        raise SnapshotError("symlink_ancestry", f"destination became a symlink: {operation.path}")
    if operation.kind == "add":
        if dest.exists():
            raise SnapshotError(
                "conflicting_write", f"file appeared before creation: {operation.path}"
            )
    else:
        if not dest.is_file():
            raise SnapshotError(
                "conflicting_write", f"file disappeared before replacement: {operation.path}"
            )
        if _sha256_file(dest) != operation.current_sha256:
            raise SnapshotError(
                "conflicting_write", f"file changed before replacement: {operation.path}"
            )

    if operation.payload is None:
        raise SnapshotError("payload_missing", f"no payload for {operation.path}")
    data = operation.payload.read_bytes()
    if len(data) != operation.snapshot_size or _sha256_bytes(data) != operation.snapshot_sha256:
        raise SnapshotError(
            "payload_hash_mismatch", f"payload changed during restore: {operation.path}"
        )
    _assert_no_symlink_ancestors(store.scope_dir, operation.path, code="symlink_ancestry")
    _write_bytes(dest, data)


def _prune_empty_directories(scope_dir: Path, *, remove_memories_root: bool) -> None:
    memories = scope_dir / MEMORIES_DIRNAME
    if not memories.is_dir() or memories.is_symlink():
        return
    protected = (
        set()
        if remove_memories_root
        else {
            memories / folder for folder in ("semantic", "episodic", "skills", "staging", "archive")
        }
    )
    for dirpath, _dirnames, _filenames in os.walk(memories, topdown=False, followlinks=False):
        path = Path(dirpath)
        if path == memories or path in protected:
            continue
        try:
            path.rmdir()
        except OSError:
            pass
    if remove_memories_root:
        try:
            memories.rmdir()
        except OSError:
            pass


def _restore_backup_state(
    ctx: _ScopeContext,
    plan: _RestorePlan,
    backup_id: str,
    applied: list[_RestoreOperation],
) -> dict[str, Any]:
    """Recover the canonical state touched by a failed application/rebuild."""
    errors: list[str] = []
    try:
        backup = _load_manifest(
            ctx.scope_dir, backup_id, expected_scope=ctx.scope, verify_payload=True
        )
    except SnapshotError as exc:
        return {"recovered": False, "errors": [f"backup-unavailable:{exc.code}"]}
    backup_files = {entry.path: entry for entry in backup.files}
    payload_root = ctx.scope_dir / SNAPSHOTS_DIRNAME / backup_id / "payload"
    for operation in applied:
        dest = operation.dest
        current_digest: str | None = None
        if dest.is_symlink():
            errors.append(f"external-symlink:{operation.path}")
            continue
        if dest.is_file():
            try:
                current_digest = _sha256_file(dest)
            except OSError:
                errors.append(f"unreadable-current:{operation.path}")
                continue
        if operation.kind in ("add", "replace"):
            if current_digest == operation.current_sha256:
                continue  # untouched; still at baseline
            if current_digest != operation.snapshot_sha256:
                errors.append(f"external-edit:{operation.path}")
                continue
        else:
            # Deleted by us (current is absent); anything still present is external.
            if current_digest == operation.current_sha256:
                continue
            if current_digest is not None:
                errors.append(f"external-edit:{operation.path}")
                continue
        entry = backup_files.get(operation.path)
        try:
            if entry is None:
                if dest.exists() and not dest.is_symlink():
                    dest.unlink()
            else:
                data = (payload_root / operation.path).read_bytes()
                if len(data) != entry.size or _sha256_bytes(data) != entry.sha256:
                    errors.append(f"backup-payload-mismatch:{operation.path}")
                    continue
                _write_bytes(dest, data)
        except OSError as exc:
            errors.append(f"recovery-write:{operation.path}:{type(exc).__name__}")
    _prune_empty_directories(ctx.scope_dir, remove_memories_root=MEMORIES_DIRNAME in backup.absent)
    return {"recovered": not errors, "errors": errors, "recovery_errors": errors}


def _config_projection(
    config: MemoryConfig,
    *,
    config_present: bool,
    space: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "reloaded": True,
        "present": config_present,
        "embedding": {
            "enabled": config.embedding.enabled,
            "provider": config.embedding.provider,
            "model": config.embedding.model_name,
            "dimension": config.embedding.dimension,
        },
        "effective_space": space,
    }


def _rebuild_selected_scope(
    scope_dir: Path,
    scope: MemoryScope,
    config: MemoryConfig,
    *,
    track_ids: set[str],
) -> dict[str, Any]:
    """Reload the index for the restored scope only, without creating layout."""
    provider = get_embedding_provider(config.embedding)
    store = ScopeStore(
        scope_dir,
        scope=scope,
        is_project=(scope == "project"),
        embedding_provider=provider,
        initialize_layout=False,
    )
    try:
        stats = store.sync(rebuild=True)
        space = store.current_embedding_space()
        tracked: dict[str, dict[str, Any]] = {}
        for memory_id in sorted(track_ids):
            record = store.get_record(memory_id)
            if record is None:
                continue
            tracked[memory_id] = {
                "id": record.id,
                "status": record.status,
                "rel_path": record.rel_path,
            }
        return {
            "ok": True,
            "sync": stats,
            "effective_space": space.to_dict() if space is not None else None,
            "tracked": tracked,
        }
    finally:
        store.conn.close()


def _restored_memory_ids(snapshot_dir: Path, manifest: SnapshotManifest) -> dict[str, str]:
    """Map restored canonical Markdown paths to their record IDs (best effort)."""
    payload_root = snapshot_dir / "payload"
    mapping: dict[str, str] = {}
    for entry in manifest.files:
        if not entry.path.endswith(".md") or entry.path.endswith("/core.md"):
            continue
        try:
            text = (payload_root / entry.path).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not text.lstrip().startswith("---"):
            continue
        try:
            record = MemoryRecord.from_markdown(text, rel_path=entry.path)
        except Exception:
            continue
        if record.id:
            mapping[entry.path] = record.id
    return mapping


def _post_restore_changes(
    ctx: _ScopeContext,
    manifest: SnapshotManifest,
) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for entry in manifest.files:
        path = ctx.scope_dir / entry.path
        if path.is_symlink():
            changes.append(
                {
                    "path": entry.path,
                    "before_sha256": entry.sha256,
                    "after_sha256": None,
                    "reason": "replaced-by-symlink",
                }
            )
            continue
        if not path.is_file():
            changes.append(
                {
                    "path": entry.path,
                    "before_sha256": entry.sha256,
                    "after_sha256": None,
                    "reason": "moved-by-safety-gating",
                }
            )
            continue
        try:
            digest = _sha256_file(path)
        except OSError:
            changes.append(
                {
                    "path": entry.path,
                    "before_sha256": entry.sha256,
                    "after_sha256": None,
                    "reason": "unreadable-after-rebuild",
                }
            )
            continue
        if digest != entry.sha256:
            changes.append(
                {
                    "path": entry.path,
                    "before_sha256": entry.sha256,
                    "after_sha256": digest,
                    "reason": "rewritten-by-safety-gating",
                }
            )
    return changes


def _restore_locked(
    ctx: _ScopeContext,
    plan: _RestorePlan,
    *,
    reason: str | None,
) -> dict[str, Any]:
    backup_reason = f"pre-restore backup before {plan.manifest.id}"
    if reason:
        backup_reason = f"{backup_reason}: {reason[:200]}"
    try:
        backup = create_snapshot(
            scope=ctx.scope,
            cwd=None,
            global_dir=ctx.config.global_dir,
            project_dir=ctx.config.project_dir,
            config=ctx.config,
            reason=backup_reason,
            kind="pre-restore",
            restores=plan.manifest.id,
        )
    except Exception as exc:
        raise SnapshotError(
            "backup_failed",
            f"pre-restore safety snapshot raised {type(exc).__name__}",
        ) from exc
    if not backup.get("ok"):
        raise SnapshotError(
            "backup_failed",
            "pre-restore safety snapshot could not be published",
            backup_error=backup.get("error"),
            backup_detail=backup.get("detail"),
        )
    backup_id = str(backup["id"])

    try:
        current = _current_hashes(ctx.scope_dir)
    except SnapshotError as exc:
        raise SnapshotError(
            exc.code, exc.detail, backup=backup.get("snapshot"), backup_id=backup_id
        ) from exc
    except OSError as exc:
        raise SnapshotError(
            "snapshot_read_failed",
            f"{type(exc).__name__}: {exc}",
            backup=backup.get("snapshot"),
            backup_id=backup_id,
        ) from exc
    if current != plan.current_hashes:
        raise SnapshotError(
            "conflicting_write",
            "canonical files changed after the restore plan was computed",
            backup=backup.get("snapshot"),
            backup_id=backup_id,
            recovered=True,
        )

    store = _ScopeContext(scope=ctx.scope, scope_dir=ctx.scope_dir, config=ctx.config)
    applied: list[_RestoreOperation] = []
    try:
        for operation in plan.operations:
            _apply_operation(store, operation)
            applied.append(operation)
    except SnapshotError as exc:
        recovery = _restore_backup_state(ctx, plan, backup_id, applied)
        if exc.code == "conflicting_write":
            return {
                "ok": False,
                "error": "conflicting_write",
                "detail": exc.detail,
                "scope": ctx.scope,
                "scope_dir": str(ctx.scope_dir),
                "backup": backup.get("snapshot"),
                "backup_id": backup_id,
                "applied": [op.path for op in applied],
                **recovery,
            }
        return {
            "ok": False,
            "error": "apply_failed",
            "detail": exc.detail or exc.code,
            "scope": ctx.scope,
            "scope_dir": str(ctx.scope_dir),
            "backup": backup.get("snapshot"),
            "backup_id": backup_id,
            "applied": [op.path for op in applied],
            "derived_state": "unchanged",
            **recovery,
        }
    except Exception as exc:
        recovery = _restore_backup_state(ctx, plan, backup_id, applied)
        return {
            "ok": False,
            "error": "apply_failed",
            "detail": f"{type(exc).__name__}: {exc}",
            "scope": ctx.scope,
            "scope_dir": str(ctx.scope_dir),
            "backup": backup.get("snapshot"),
            "backup_id": backup_id,
            "applied": [op.path for op in applied],
            "derived_state": "unchanged",
            **recovery,
        }

    _prune_empty_directories(
        ctx.scope_dir, remove_memories_root=MEMORIES_DIRNAME in plan.manifest.absent
    )

    snapshot_dir = ctx.scope_dir / SNAPSHOTS_DIRNAME / plan.manifest.id
    restored_ids = _restored_memory_ids(snapshot_dir, plan.manifest)
    try:
        new_config = load_config(
            cwd=None,
            global_dir=ctx.config.global_dir,
            project_dir=ctx.config.project_dir,
        )
        rebuild = _rebuild_selected_scope(
            ctx.scope_dir,
            ctx.scope,
            new_config,
            track_ids=set(restored_ids.values()),
        )
    except Exception as exc:
        recovery = _restore_backup_state(ctx, plan, backup_id, list(plan.operations))
        return {
            "ok": False,
            "error": "rebuild_failed",
            "detail": f"{type(exc).__name__}: {exc}",
            "scope": ctx.scope,
            "scope_dir": str(ctx.scope_dir),
            "backup": backup.get("snapshot"),
            "backup_id": backup_id,
            "applied": [op.path for op in plan.operations],
            "derived_state": "incomplete",
            "recovery_hint": "run `memory sync --rebuild` after inspecting the error",
            **recovery,
        }

    changes = _post_restore_changes(ctx, plan.manifest)
    tracked = rebuild.pop("tracked", {})
    restaged: list[dict[str, Any]] = []
    for path, memory_id in sorted(restored_ids.items()):
        info = tracked.get(memory_id)
        if info is None:
            continue
        if info.get("status") == "staged" or info.get("rel_path") != path:
            restaged.append(
                {
                    "id": memory_id,
                    "path": path,
                    "status": info.get("status"),
                    "rel_path": info.get("rel_path"),
                }
            )
    config_path = ctx.scope_dir / CONFIG_REL
    config_projection = _config_projection(
        new_config,
        config_present=config_path.is_file(),
        space=rebuild.get("effective_space"),
    )
    payload = {
        "ok": True,
        "id": plan.manifest.id,
        "scope": ctx.scope,
        "scope_dir": str(ctx.scope_dir),
        **_plan_payload(plan, preview=False),
        "backup": backup.get("snapshot"),
        "backup_id": backup_id,
        "config_after": config_projection,
        "rebuild": rebuild,
        "derived_state": "rebuilt",
        "post_restore_changes": changes,
        "safety_restaged": restaged,
        "recovered": False,
    }
    return payload


@dataclass
class _LockTarget:
    scope_dir: Path


def _restore(ctx: _ScopeContext, plan: _RestorePlan, *, reason: str | None) -> dict[str, Any]:
    lock_target = _LockTarget(scope_dir=ctx.scope_dir)
    with scope_mutation(lock_target):
        return _restore_locked(ctx, plan, reason=reason)


def restore_snapshot(
    snapshot_id: str,
    *,
    scope: MemoryScope = "project",
    cwd: Path | str | None = None,
    global_dir: Path | str | None = None,
    project_dir: Path | str | None = None,
    config: MemoryConfig | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Validate, back up, apply and rebuild one snapshot restore."""
    ctx: _ScopeContext | None = None
    try:
        ctx = _resolve_scope(
            scope=scope,
            cwd=cwd,
            global_dir=global_dir,
            project_dir=project_dir,
            config=config,
        )
        manifest = _load_manifest(
            ctx.scope_dir, snapshot_id, expected_scope=ctx.scope, verify_payload=True
        )
        plan = _plan_restore(ctx, manifest)
        return _restore(ctx, plan, reason=_normalize_reason(reason))
    except SnapshotError as exc:
        extra = _result_context(ctx)
        return exc.as_result(scope=scope, **extra)
    except OSError as exc:
        extra = _result_context(ctx)
        return SnapshotError("restore_failed", f"{type(exc).__name__}: {exc}").as_result(
            scope=scope, **extra
        )
    except Exception as exc:
        extra = _result_context(ctx)
        return SnapshotError("internal_error", f"{type(exc).__name__}: {exc}").as_result(
            scope=scope, **extra
        )
