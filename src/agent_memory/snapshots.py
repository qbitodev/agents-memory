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

from pathlib import Path
from typing import Any

from agent_memory._snapshot_create import MAX_REASON_CHARS, create_snapshot
from agent_memory._snapshot_restore import RestoreKind, preview_restore, restore_snapshot
from agent_memory._snapshot_state import (
    CONFIG_REL,
    MANIFEST_VERSION,
    MAX_RELATIVE_PATH_CHARS,
    MEMORIES_DIRNAME,
    SNAPSHOTS_DIRNAME,
    SnapshotError,
    SnapshotFile,
    SnapshotManifest,
    _current_state,
    _load_manifest,
    _resolve_scope,
    _result_context,
    _ScopeContext,
)
from agent_memory.config import (
    MemoryConfig,
)
from agent_memory.models import MemoryScope

__all__ = [
    "CONFIG_REL",
    "MANIFEST_VERSION",
    "MAX_REASON_CHARS",
    "MAX_RELATIVE_PATH_CHARS",
    "MEMORIES_DIRNAME",
    "SNAPSHOTS_DIRNAME",
    "RestoreKind",
    "SnapshotError",
    "SnapshotFile",
    "SnapshotManifest",
    "create_snapshot",
    "diff_snapshot",
    "list_snapshots",
    "preview_restore",
    "restore_snapshot",
]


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
