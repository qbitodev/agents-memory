"""Plan and apply safe snapshot restores with rollback."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from agent_memory._snapshot_create import _normalize_reason, _write_bytes, create_snapshot
from agent_memory._snapshot_state import (
    CONFIG_REL,
    MEMORIES_DIRNAME,
    SNAPSHOTS_DIRNAME,
    SnapshotError,
    SnapshotManifest,
    _assert_no_symlink_ancestors,
    _current_hashes,
    _current_state,
    _load_manifest,
    _resolve_scope,
    _result_context,
    _ScopeContext,
    _sha256_bytes,
    _sha256_file,
)
from agent_memory.config import (
    MemoryConfig,
    load_config,
)
from agent_memory.corrections import scope_mutation
from agent_memory.embeddings import get_embedding_provider
from agent_memory.models import MemoryRecord, MemoryScope
from agent_memory.store import ScopeStore

RestoreKind = Literal["add", "replace", "delete"]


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
