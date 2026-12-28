"""Reconcile canonical Markdown and derived links with the scope index."""

from __future__ import annotations

import hashlib
import math
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import memory_links
from ._store_queries import _parse_json_list
from .core_ownership import reconcile_core_ownership
from .eligibility import is_eligible
from .skill_sidecars import reconcile_skill_artifacts

if TYPE_CHECKING:
    from .store import ScopeStore


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sync(self: ScopeStore, rebuild: bool = False) -> dict[str, Any]:
    """Reconcile ``memories/`` with ``memory.db``.

    - On a ``rebuild=True`` call, the entire ``memories``, ``memories_fts``,
      ``file_index``, ``entity_graph``, ``recall_events``, and
      ``vector_embeddings`` state is cleared and rebuilt from disk.
    - On an incremental call, only files whose ``mtime_ns`` or ``sha256``
      changed are re-parsed, and rows whose files no longer exist are
      removed.

    Returns ``{"added", "updated", "removed"}`` counts.
    """
    if rebuild:
        self._stat_hash_cache.clear()
        self._pair_cosine_cache.clear()
        self._vector_cache.clear()
        self._vector_seqs.clear()
        with self.conn:
            self.conn.execute("DELETE FROM memories")
            self.conn.execute("DELETE FROM file_index")
            # memories_fts and entity_graph rebuilt fresh below.
            self.conn.execute("DELETE FROM memories_fts")
            self.conn.execute("DELETE FROM entity_graph")
            self.conn.execute("DELETE FROM vector_embeddings")
            self.conn.execute("DELETE FROM memory_links")
            self.conn.execute("DELETE FROM memory_categories")

    existing: dict[str, tuple[int, str]] = {
        row["rel_path"]: (row["mtime_ns"], row["sha256"])
        for row in self.conn.execute("SELECT rel_path, mtime_ns, sha256 FROM file_index").fetchall()
    }

    seen_rel_paths: set[str] = set()
    added = 0
    updated = 0
    markdown_updated = 0
    touched_rel_paths: set[str] = set()
    touched_ids: set[str] = set()
    now_ns = time.time_ns()
    for abs_path, rel in self._walk_markdown():
        seen_rel_paths.add(rel)
        try:
            stat = abs_path.stat()
        except OSError:
            continue
        mtime_ns = stat.st_mtime_ns
        size = stat.st_size
        prior = existing.get(rel)
        cached_stat = self._stat_hash_cache.get(rel)
        if (
            not rebuild
            and prior is not None
            and prior[0] == mtime_ns
            and cached_stat is not None
            and cached_stat[0] == mtime_ns
            and cached_stat[1] == size
            and cached_stat[2] == prior[1]
        ):
            sha = cached_stat[2]
        else:
            try:
                sha = _sha256_file(abs_path)
            except OSError:
                continue
            if now_ns - mtime_ns > 100_000_000:
                self._stat_hash_cache[rel] = (mtime_ns, size, sha)
            else:
                self._stat_hash_cache.pop(rel, None)
        if prior is None:
            if self._index_markdown_file(abs_path, rel):
                added += 1
                touched_rel_paths.add(rel)
        elif prior[0] != mtime_ns or prior[1] != sha:
            # A file that cannot be parsed (corrupt frontmatter) is left
            # alone rather than counted as a change on every pass.
            if self._index_markdown_file(abs_path, rel, replace=True):
                updated += 1
                markdown_updated += 1
                touched_rel_paths.add(rel)

    removed = 0
    # Delete DB rows for files that no longer exist on disk.
    for rel in list(existing.keys()):
        if rel in seen_rel_paths:
            continue
        row = self.conn.execute(
            "SELECT memory_id FROM file_index WHERE rel_path = ?", (rel,)
        ).fetchone()
        if row is None:
            continue
        memory_id = row["memory_id"]
        touched_ids.add(memory_id)
        # The record may have moved (staging/archive) and left this stale
        # file_index row behind. Only purge the record itself when this
        # rel_path is still its canonical location, or when no other
        # file_index row references it; the stale row is always removed.
        current = self.conn.execute(
            "SELECT rel_path FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        current_rel = current["rel_path"] if current is not None else None
        other_refs = self.conn.execute(
            "SELECT COUNT(*) AS n FROM file_index WHERE memory_id = ? AND rel_path != ?",
            (memory_id, rel),
        ).fetchone()["n"]
        with self.conn:
            if current_rel == rel or other_refs == 0:
                gone = self.get_record(memory_id)
                if gone is not None and is_eligible(gone):
                    self._adjust_entity_graph(gone.entities, -1)
                self.conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
                self.conn.execute("DELETE FROM memories_fts WHERE id = ?", (memory_id,))
                self.conn.execute("DELETE FROM vector_embeddings WHERE memory_id = ?", (memory_id,))
                self.conn.execute("DELETE FROM memory_categories WHERE memory_id = ?", (memory_id,))
                removed += 1
            self.conn.execute("DELETE FROM file_index WHERE rel_path = ?", (rel,))
        self._stat_hash_cache.pop(rel, None)

    for _rel in touched_rel_paths:
        _row = self.conn.execute(
            "SELECT memory_id FROM file_index WHERE rel_path = ?", (_rel,)
        ).fetchone()
        if _row is not None:
            touched_ids.add(_row["memory_id"])

    # Sidecar-only changes never alter SKILL.md's mtime/hash, so scan the
    # exact owning skill's sibling check.sh after the Markdown pass.
    artifacts = reconcile_skill_artifacts(self)
    updated += int(artifacts.get("updated", 0))
    errors = [str(item) for item in artifacts.get("errors", [])]
    core = reconcile_core_ownership(self)
    errors.extend(str(item) for item in core.get("errors", []))
    refreshed = self.refresh_embeddings()
    # One pass per sync/rebuild, not per indexed file. Read-only passes
    # over an unchanged scope skip the rebuild entirely so search latency
    # does not scale with the derived graph. Embeddings were just
    # reconciled above.
    full_refresh_needed = (
        rebuild or bool(refreshed) or bool(errors) or memory_links.links_pending(self)
    )
    markdown_changed = bool(added or markdown_updated or removed)
    if full_refresh_needed:
        self.refresh_memory_links(refresh_embeddings=False)
    elif markdown_changed:
        if touched_ids:
            self._refresh_touched_memory_links(touched_ids)
        else:
            self.refresh_memory_links(refresh_embeddings=False)

    result: dict[str, Any] = {"added": added, "updated": updated, "removed": removed}
    if refreshed:
        result["embeddings_refreshed"] = refreshed
    if errors:
        result["errors"] = errors
    return result


def _refresh_touched_memory_links(self: ScopeStore, touched_ids: set[str]) -> None:
    """Rebuild derived edges only for records touched by an incremental sync.

    This avoids a scope-wide link rebuild on small incremental changes.
    Removed records are detached from the graph; touched survivors have
    their authored and outgoing automatic edges recomputed against the
    current scope, and stale dangling state is repaired.
    """
    ids = [str(value) for value in (touched_ids or set()) if value]
    if not ids:
        memory_links._mark_links_current(self)
        return

    placeholders = ",".join("?" for _ in ids)
    with self.conn:
        self.conn.execute(
            f"DELETE FROM memory_links WHERE source_id IN ({placeholders}) "
            f"OR target_id IN ({placeholders})",
            tuple(ids + ids),
        )

    entity_rows = self.conn.execute("SELECT id, entities FROM memories").fetchall()
    known_ids = {str(row["id"]) for row in entity_rows}
    touched_records = [
        self._row_to_record(row)
        for row in self.conn.execute(
            f"SELECT * FROM memories WHERE id IN ({placeholders})", tuple(ids)
        ).fetchall()
    ]

    # Repair dangling markers for authored rows that reference touched targets.
    with self.conn:
        self.conn.execute(
            f"UPDATE memory_links SET dangling = CASE WHEN target_id IN "
            f"(SELECT id FROM memories) THEN 0 ELSE 1 END "
            f"WHERE origin = ? AND target_id IN ({placeholders})",
            (memory_links.ORIGIN_EXPLICIT, *ids),
        )

    # Rebuild authored edges for surviving touched records.
    edges = list(
        memory_links._merge_edges(
            edge
            for record in touched_records
            for edge in memory_links.authored_edges(record, known_ids)
        )
    )
    memory_links._insert_edges(self, edges)

    # Rebuild outgoing automatic edges for touched survivors only.
    space = self.current_embedding_space()
    if space is not None:
        source_entities = set().union(
            *(memory_links.normalized_entities(record) for record in touched_records)
        )
        candidate_ids = set(ids)
        for row in entity_rows:
            entities = {
                memory_links.normalize_entity(str(entity))
                for entity in _parse_json_list(row["entities"])
            }
            if source_entities & entities:
                candidate_ids.add(str(row["id"]))
        try:
            candidates = memory_links._fresh_vector_rows(
                self,
                space_key=space.key,
                dimensions=int(space.dimensions),
                ids=candidate_ids,
            )
        except Exception:
            candidates = []
        by_id = {
            record.id: (record, vector, norm, fingerprint)
            for record, vector, norm, fingerprint in candidates
        }
        score_pair = memory_links._automatic_pair_scorer(int(space.dimensions))
        auto_edges: list[Any] = []
        touched_sources = [source_id for source_id in ids if source_id in by_id]
        for source_id in touched_sources:
            source_record, source_vector, source_norm, source_fp = by_id[source_id]
            source_entities = memory_links.normalized_entities(source_record)
            ranked: list[tuple[float, str]] = []
            for target_id, (target_record, target_vector, target_norm, _target_fp) in (
                (tid, by_id[tid]) for tid in by_id if tid != source_id
            ):
                if not (source_entities & memory_links.normalized_entities(target_record)):
                    continue
                score = score_pair(source_vector, target_vector, source_norm, target_norm)
                if not math.isfinite(score) or score < memory_links.AUTOMATIC_THRESHOLD:
                    continue
                ranked.append((score, target_id))
            ranked.sort(key=lambda item: (-item[0], item[1]))
            for score, target_id in ranked[: memory_links.AUTOMATIC_LIMIT]:
                target_record, _tvec, _tnorm, target_fp = by_id[target_id]
                auto_edges.append(
                    memory_links.DerivedEdge(
                        source_id=source_id,
                        target_id=target_id,
                        relation="similar",
                        origin=memory_links.ORIGIN_AUTOMATIC,
                        via=memory_links.VIA_EMBEDDING,
                        score=score,
                        backend=space.backend,
                        model=space.model,
                        dimensions=int(space.dimensions),
                        algorithm=space.algorithm,
                        space_key=space.key,
                        source_fingerprint=source_fp,
                        target_fingerprint=target_fp,
                    )
                )
        memory_links._insert_edges(self, auto_edges)

    memory_links._mark_links_current(self)


def walk_markdown(self: ScopeStore) -> Iterator[tuple[Path, str]]:
    """Yield ``(abs_path, rel_path)`` for every canonical Markdown file.

    The walk never leaves the scope: ``os.walk(followlinks=False)`` does not
    descend into a symlinked directory and symlinked files are skipped. That
    containment guarantee used to cost one ``Path.resolve(strict=True)`` per
    file, which dominated ``sync()`` on Windows — a 1000-record scope spent
    ~0.9 s in the walk alone, paid on every search because ``hybrid_search``
    syncs first.
    """
    memories_root = self.scope_dir / "memories"
    if memories_root.is_symlink() and not memories_root.resolve().is_relative_to(
        self.scope_dir.resolve()
    ):
        return
    prefix_length = len(self.scope_dir.as_posix().rstrip("/")) + 1
    for sub in self.MEMORY_FOLDERS:
        folder = memories_root / sub
        # A canonical folder that is itself a symlink would be walked from its
        # target: ``os.walk(followlinks=False)`` only refuses to descend into
        # symlinked *sub*directories of the root it is given.
        if folder.is_symlink() or not folder.is_dir():
            continue
        found: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
            dirnames.sort()
            for name in filenames:
                if not name.endswith(".md") or name == "core.md":
                    continue
                path = Path(dirpath) / name
                if path.is_symlink():
                    continue
                found.append(path)
        for path in sorted(found):
            yield path, path.as_posix()[prefix_length:]
