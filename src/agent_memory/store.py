"""Markdown-backed SQLite scope store for Agent Memory.

The :class:`ScopeStore` is the persistence boundary: every ``MemoryRecord`` is
written to disk as a canonical Markdown file (atomic ``tempfile + os.replace``)
and indexed into SQLite for hybrid retrieval (FTS5 over summary/body/entities,
an entity co-occurrence graph, and an optional sqlite-vec ANN). The contract
honoured by this module is the Worker 1 slice of ``INTERFACES.md``.

SQLite is opened in WAL mode with a 5 s busy timeout so multiple MCP ``stdio``
servers or CLI invocations can share the same database without lock-step
serialisation, and writes to the canonical Markdown files are atomic on POSIX
filesystems, so a crash mid-write cannot corrupt the on-disk source of truth.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import tempfile
import time
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

from . import (
    _store_queries,
    _store_schema,
    _store_sync,
    category_index,
    derived_rebuild,
    embedding_index,
    memory_links,
)
from ._store_queries import (
    row_to_record,
)
from ._store_queries import (
    tokenize_entities_and_terms as tokenize_entities_and_terms,
)
from ._store_query_budget import QueryCounter
from ._store_sync import _sha256_file
from .config import ensure_scope_layout
from .core_ownership import reconcile_core_ownership
from .eligibility import is_eligible
from .embeddings import EmbeddingProvider, HashEmbeddingProvider
from .models import (
    MemoryRecord,
    MemoryScope,
    SessionWorkingState,
    utc_now_iso,
)
from .redaction import redact_secrets, redact_structure
from .security import (
    apply_quarantine,
    bind_payload_approval,
    enforce_payload_approval,
    has_current_scan,
    invalidate_payload_approval,
    merge_findings,
    payload_approval_matches,
    scan_record,
)
from .skill_sidecars import carry_script_on_relocation

__all__ = ["ScopeStore", "tokenize_entities_and_terms"]


def _split_year_month(iso_ts: str) -> tuple[str, str]:
    """Extract ``YYYY`` and ``MM`` from an ISO timestamp, defaulting if missing."""
    if not iso_ts:
        return "1970", "01"
    head = iso_ts[:10]  # "2026-10-20..."
    parts = head.split("-")
    if len(parts) >= 2:
        return parts[0] or "1970", parts[1] or "01"
    return "1970", "01"


def _atomic_write_text(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` atomically via ``tempfile`` + ``os.replace``.

    The temporary file lives in the destination directory so the final rename
    is a single-filesystem operation (atomic on POSIX) and never leaves a
    half-written file visible. ``fsync`` is called before ``os.replace`` to
    limit the window in which a power-cut could leave an empty destination.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                # Some filesystems / environments don't support fsync; safe
                # to skip rather than fail the entire write.
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _canonical_entity_pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


# ============================================================================
# ScopeStore
# ============================================================================


class ScopeStore:
    """A single scope (project or global) memory store.

    A scope is a directory rooted at ``scope_dir`` containing:

    * ``memory.db`` — SQLite WAL index (FTS5, entity graph, vectors).
    * ``memories/{semantic,episodic,skills,staging,archive}/`` — canonical Markdown.
    * ``working/`` — per-session crash-recovery JSON state.
    * ``transcripts/`` — append-only L0 JSONL (used by ``consolidate``).
    * ``config.yaml`` — scope configuration.
    * ``core.md`` — hand-curated L3 core memory (≤ 20 lines).

    The Markdown is the source of truth; SQLite is rebuildable via
    :meth:`sync`. ``is_project=True`` scopes also receive a ``.gitignore``
    covering ephemeral index files so the canonical memories can be committed.
    """

    MEMORY_FOLDERS = ("semantic", "episodic", "skills", "staging", "archive")
    """Markdown subdirectories scanned by :meth:`sync`."""

    def __init__(
        self,
        scope_dir: Path | str,
        scope: MemoryScope = "project",
        is_project: bool = True,
        embedding_provider: EmbeddingProvider | None = None,
        initialize_layout: bool = True,
    ) -> None:
        self.scope = scope
        self.scope_dir = Path(scope_dir).resolve()
        # Maintenance rebuilds (for example a snapshot restore that captured
        # the absence of ``config.yaml``) must be able to index an existing
        # scope without recreating default layout files.
        if initialize_layout:
            ensure_scope_layout(self.scope_dir, is_project=is_project)
        self.db_path = self.scope_dir / "memory.db"
        # Standalone stores (tests, eval seeding, maintenance) get the offline
        # deterministic provider. Engine-owned stores inject the configured
        # provider so every surface shares one effective embedding space.
        self.embedding_provider: EmbeddingProvider = (
            embedding_provider if embedding_provider is not None else HashEmbeddingProvider()
        )

        # ``isolation_level=None`` puts sqlite3 in autocommit, but we still
        # wrap write groups with explicit ``with self.conn:`` transactions.
        self.conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self.conn.row_factory = sqlite3.Row
        _store_schema.configure_connection(self.conn)
        self._vec_available = _store_schema.attempt_sqlite_vec(self.conn)
        self._vector_cache: dict[str, tuple[str, list[float], float]] = {}
        self._vector_seq_counter: int = 0
        self._vector_seqs: dict[str, int] = {}
        self._fingerprint_cache: dict[str, tuple[str, str, str]] = {}
        self._pair_cosine_cache: dict[tuple[str, str, int, str, int], float] = {}
        self._stat_hash_cache: dict[str, tuple[int, int, str]] = {}
        self._vec_available = _store_schema.init_schema(self.conn, self._vec_available)

    # ----------------------------------------------------------------- lifecycle

    def count_queries(
        self,
        max_queries: int | None = None,
        max_n_plus_one: int = 10,
    ) -> QueryCounter:
        """Context manager that counts executed SQL queries and detects N+1 loops."""
        return QueryCounter(
            self.conn,
            max_queries=max_queries,
            max_n_plus_one=max_n_plus_one,
        )

    def close(self) -> None:
        if getattr(self, "conn", None) is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> ScopeStore:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ----------------------------------------------------------------- paths

    def target_rel_path(self, record: MemoryRecord) -> str:
        """Return the canonical relative path under ``memories/`` for ``record``.

        The order of checks is significant: status-based overrides take
        precedence over type-based folders so that staged records never end
        up under ``semantic/`` and archived records always land under
        ``archive/`` regardless of type.
        """
        if record.status == "staged":
            if record.type == "procedural" and self._is_skill_record(record):
                # Staged *skills* live under ``memories/staging/skills/<slug>/SKILL.md``
                # (see ``skills._skill_rel_path``), not ``memories/staging/<id>.md``.
                # Using the wrong layout makes ``sync()`` re-index the file on
                # every pass, so the index never converges. Other staged
                # procedural records keep the flat ``<id>.md`` layout.
                slug = self._skill_slug(record)
                if (
                    record.supersedes
                    and record.version > 1
                    and not slug.endswith(f"-v{record.version}")
                ):
                    slug = f"{slug}-v{record.version}"
                return f"memories/staging/skills/{slug}/SKILL.md"
            return f"memories/staging/{record.id}.md"
        if record.status == "archived" or record.superseded_by:
            return f"memories/archive/{record.id}.md"
        if record.type == "procedural":
            slug = self._skill_slug(record)
            return f"memories/skills/{slug}/SKILL.md"
        if record.type == "episodic":
            yyyy, mm = _split_year_month(record.created_at)
            return f"memories/episodic/{yyyy}/{mm}/{record.id}.md"
        return f"memories/semantic/{record.id}.md"

    @staticmethod
    def _is_skill_record(record: MemoryRecord) -> bool:
        """True for records created through the skill writer.

        The skill writer tags its records with a ``skill:<slug>`` entity and
        lays them out as ``<scope>/skills/<slug>/SKILL.md``; every other
        procedural record uses the flat ``<id>.md`` layout.
        """
        return any(
            str(entity).strip().lower().startswith("skill:") for entity in (record.entities or [])
        )

    @staticmethod
    def _skill_slug(record: MemoryRecord) -> str:
        """Derive a stable directory slug for a procedural record.

        Prefers the ``skill:<slug>`` entity (set by the skill creator and used
        by ``skills._skill_slug``), then an explicit ``trigger['name']``, then
        falls back to the record id. The result is always filesystem-safe and
        must agree with the directory the skill file actually lives in.
        """
        for entity in record.entities or []:
            text = str(entity).strip().lower()
            if text.startswith("skill:"):
                slug = re.sub(r"[^A-Za-z0-9_\-]+", "-", text[len("skill:") :]).strip("-").lower()
                if slug:
                    return slug
        trigger = record.trigger or {}
        candidate: Any = trigger.get("name") if isinstance(trigger, dict) else None
        if not candidate:
            candidate = record.id
        slug = re.sub(r"[^A-Za-z0-9_\-]+", "-", str(candidate)).strip("-").lower()
        return slug or record.id

    # --------------------------------------------------------------- record ops

    def upsert_record(
        self,
        record: MemoryRecord,
        embedding: list[float] | None = None,
    ) -> MemoryRecord:
        """Insert or update a memory record, keeping markdown + SQLite in sync.

        Secrets in ``summary`` and ``body`` are redacted before persistence.
        The canonical on-disk location is always derived from
        :meth:`target_rel_path` (based on status / type / superseded_by),
        so a status flip from ``provisional`` to ``archived`` (or any other
        field that triggers a different folder) is followed by a physical
        file move: the new file is written, then the previous one is removed.
        """
        # 1. Redact secrets first so they never touch the index.
        #    ``summary`` and ``body`` cover the human-readable surfaces; the
        #    ``entities`` list also lands in Markdown YAML frontmatter and in
        #    the ``entity_graph`` rows, so each entry must be redacted too —
        #    otherwise a token appearing as ``path:src/foo.sk-abcdef...``
        #    would be persisted in cleartext on disk and indexed for graph
        #    expansion. We redact each entity in-place (preserving the typed
        #    ``kind:value`` prefix) before any code reads them.
        record.summary = redact_secrets(record.summary or "")
        record.body = redact_secrets(record.body or "")
        record.entities = [
            redact_secrets(str(entity)) if isinstance(entity, str) else entity
            for entity in (record.entities or [])
        ]
        record.categories = [
            redact_secrets(str(c)) if isinstance(c, str) else c for c in (record.categories or [])
        ]
        if isinstance(record.metadata, dict):
            record.metadata = redact_structure(record.metadata)  # type: ignore[assignment]
        # Nested frontmatter (trigger, provenance, findings, scan metadata)
        # can also carry secret material — a recovered command in a trigger or
        # a merged summary in provenance. Redact the whole structure.
        if record.trigger is not None:
            record.trigger = redact_structure(record.trigger)  # type: ignore[assignment]
        record.extra_provenance = redact_structure(list(record.extra_provenance or []))  # type: ignore[assignment]
        record.security_findings = redact_structure(list(record.security_findings or []))  # type: ignore[assignment]
        if record.security_scan is not None:
            record.security_scan = redact_structure(record.security_scan)  # type: ignore[assignment]
        # Canonical revision snapshots and pending proposals are persisted in
        # frontmatter, so they need the same recursive redaction as triggers
        # and provenance. This is the last line of defence if a caller built a
        # proposal by hand.
        record.revisions = redact_structure(list(record.revisions or []))  # type: ignore[assignment]
        if record.pending_amendment is not None:
            record.pending_amendment = redact_structure(record.pending_amendment)  # type: ignore[assignment]
        record.links = redact_structure(list(record.links or []))  # type: ignore[assignment]
        record.evolution = redact_structure(list(record.evolution or []))  # type: ignore[assignment]

        # 1b. Payload-bound review. An approval covers the exact payload the
        #     reviewer accepted; a meaningful edit restages it. Telemetry,
        #     scope relocation and rebuilds do not participate in the
        #     fingerprint, so unchanged approvals survive them.
        enforce_payload_approval(record)

        # 2. Resolve canonical path (always — callers may set
        #    ``record.rel_path`` for round-tripping, but the canonical path
        #    is dictated by status/type).
        new_rel = self.target_rel_path(record)
        previous_rel = self._existing_rel_path(record.id)
        prior_graph = self._entity_graph_state(record.id)
        record.rel_path = new_rel

        # 3. Write the new markdown file atomically.
        target_abs = self.scope_dir / new_rel
        _atomic_write_text(target_abs, record.to_markdown())

        # 4. Remove the previous file if the canonical path differs and no
        #    other record owns previous_rel.
        other_owner_row = (
            self.conn.execute(
                "SELECT id FROM memories WHERE rel_path = ? AND id != ?",
                (previous_rel, record.id),
            ).fetchone()
            if (previous_rel and previous_rel != new_rel)
            else None
        )
        if previous_rel and previous_rel != new_rel and other_owner_row is None:
            old_abs = self.scope_dir / previous_rel
            if old_abs.exists() and old_abs != target_abs:
                with contextlib.suppress(OSError):
                    old_abs.unlink()

        # 5. Update SQLite.
        self._replace_db_row(record)
        self._replace_fts_row(record)
        # Clean up stale file_index rows from the previous location so
        # subsequent sync() passes don't see a deleted file entry pointing
        # at the (now gone) old path and purge the live memory row.
        if previous_rel and previous_rel != new_rel and other_owner_row is None:
            with self.conn:
                self.conn.execute("DELETE FROM file_index WHERE rel_path = ?", (previous_rel,))
        self._replace_file_index_row(record, target_abs)
        self._update_entity_graph(record, prior_graph)

        # 6. Embedding. Derived vectors are always produced from the single
        #    normalized redacted document input. A fresh vector survives
        #    telemetry-only writes; meaningful content changes, legacy rows
        #    without space/fingerprint metadata and backend changes are
        #    recomputed. An explicit vector is accepted for compatibility but
        #    still tagged with the store's effective space and content
        #    fingerprint so it cannot masquerade as another space.
        if embedding is not None:
            self._store_explicit_embedding(record, embedding)
        else:
            self.refresh_embedding(record)

        # 7. Derived graph edges. Authored links resolve by exact same-scope
        #    ID; automatic neighbors are selected scope-wide because this
        #    record's content, entities or lifecycle can change *other*
        #    records' top-three rankings. Nothing here writes Markdown.
        self.refresh_memory_links()

        return record

    def get_record(self, memory_id: str) -> MemoryRecord | None:
        row = self.conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return self._row_to_record(row) if row else None

    def get_records(self, memory_ids: Sequence[str]) -> dict[str, MemoryRecord]:
        """Fetch several records in one batched query, keyed by ID.

        Missing IDs are simply absent from the mapping. Graph expansion and
        inspection use this to recheck every endpoint without a per-neighbor
        SQLite round trip.
        """
        ordered = list(dict.fromkeys(str(memory_id) for memory_id in memory_ids if memory_id))
        if not ordered:
            return {}
        out: dict[str, MemoryRecord] = {}
        chunk = 500
        for start in range(0, len(ordered), chunk):
            batch = ordered[start : start + chunk]
            placeholders = ",".join("?" for _ in batch)
            rows = self.conn.execute(
                f"SELECT * FROM memories WHERE id IN ({placeholders})",
                tuple(batch),
            ).fetchall()
            for row in rows:
                record = self._row_to_record(row)
                out[record.id] = record
        return out

    def list_records(
        self,
        status: str | None = None,
        type: str | None = None,
        include_archived: bool = False,
        filters: Any = None,
        filter: Any = None,
    ) -> list[MemoryRecord]:
        if filter is not None and filters is None:
            filters = filter
        clauses: list[str] = []
        params: list[Any] = []
        if not include_archived:
            clauses.append("status != 'archived'")
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if type is not None:
            clauses.append("type = ?")
            params.append(type)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM memories{where} ORDER BY created_at DESC",
            tuple(params),
        ).fetchall()
        records = [self._row_to_record(row) for row in rows]
        if filters is not None:
            from .filters import matches

            records = [r for r in records if matches(r, filters)]
        return records

    def list_ranking_records(self) -> list[MemoryRecord]:
        """Return non-archived records, newest first, with only their ranking columns.

        Session-start ranking reads identity, text, entities, recall count and
        lifecycle fields (status, supersession, TTL, expiry) for every record
        but needs provenance and history only for the few it injects. These
        records leave the JSON-heavy columns (source, metadata, revisions,
        links, provenance, security) at their defaults: hydrate the selected
        IDs with :meth:`get_records` before formatting or returning them.
        """
        rows = self.conn.execute(
            "SELECT id, type, level, status, scope, summary, body, entities, created_at, "
            "recall_count, supersedes, superseded_by, ttl_policy, expires_at "
            "FROM memories WHERE status != 'archived' ORDER BY created_at DESC"
        ).fetchall()
        return [
            MemoryRecord(
                id=row["id"],
                type=row["type"],
                summary=row["summary"],
                body=row["body"] or "",
                level=row["level"],
                status=row["status"],
                scope=row["scope"],
                entities=[str(e) for e in self._parse_json_list(row["entities"])],
                created_at=row["created_at"] or utc_now_iso(),
                recall_count=int(row["recall_count"] or 0),
                supersedes=row["supersedes"],
                superseded_by=row["superseded_by"],
                ttl_policy=row["ttl_policy"],
                expires_at=row["expires_at"],
            )
            for row in rows
        ]

    @contextlib.contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """Serve every read inside the block from one consistent WAL snapshot.

        Opens a deferred read transaction unless one is already active, in
        which case the caller's transaction already pins the snapshot. Do not
        write inside the block.
        """
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN")
        try:
            yield
        finally:
            if self.conn.in_transaction:
                self.conn.execute("COMMIT")

    def delete_record(self, memory_id: str) -> bool:
        """Remove a record, its Markdown file, and all related DB rows.

        Returns ``True`` when a record was actually deleted (and ``False``
        when no row with ``memory_id`` existed). File deletion is
        best-effort: a missing file is treated as success.
        """
        record = self.get_record(memory_id)
        if record is None:
            return False
        rel = record.rel_path or self.target_rel_path(record)
        abs_path = self.scope_dir / rel
        with self.conn:
            self.conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            # ``memories_fts`` is not a foreign-keyed table since it's a
            # virtual FTS5 module; delete from it explicitly.
            self.conn.execute("DELETE FROM memories_fts WHERE id = ?", (memory_id,))
            self.conn.execute("DELETE FROM vector_embeddings WHERE memory_id = ?", (memory_id,))
            self.conn.execute("DELETE FROM recall_events WHERE memory_id = ?", (memory_id,))
            self.conn.execute("DELETE FROM memory_categories WHERE memory_id = ?", (memory_id,))
            # Decrement entity_graph weights for the co-occurring pairs to
            # keep the graph from drifting upward across deletes. Staged or
            # superseded records never contributed, so leave the graph alone.
            if is_eligible(record):
                entities = list(dict.fromkeys(record.entities))
                pairs = [
                    _canonical_entity_pair(entities[i], entities[j])
                    for i in range(len(entities))
                    for j in range(i + 1, len(entities))
                ]
                if pairs:
                    self.conn.executemany(
                        "UPDATE entity_graph SET weight = MAX(0, weight - 1) "
                        "WHERE entity_a = ? AND entity_b = ?",
                        pairs,
                    )
                    self.conn.executemany(
                        "DELETE FROM entity_graph WHERE weight = 0 AND entity_a = ? AND entity_b = ?",
                        pairs,
                    )
        # File removal last so partial DB deletes do not orphan files.
        other_owner = self.conn.execute(
            "SELECT id FROM memories WHERE rel_path = ? AND id != ?",
            (rel, memory_id),
        ).fetchone()
        if other_owner is None:
            with self.conn:
                self.conn.execute("DELETE FROM file_index WHERE rel_path = ?", (rel,))
            self._stat_hash_cache.pop(rel, None)
            with contextlib.suppress(OSError):
                if abs_path.exists():
                    abs_path.unlink()
        with contextlib.suppress(Exception):
            reconcile_core_ownership(self)
        # Derived endpoints must never retain a deleted record, and authored
        # links from other records to it become dangling rather than wrong.
        self.refresh_memory_links()
        return True

    def archive_record(
        self,
        memory_id: str,
        superseded_by: str | None = None,
    ) -> MemoryRecord | None:
        """Move ``memory_id`` to ``memories/archive/`` and mark ``status=archived``.

        ``superseded_by`` is propagated to the record's frontmatter and the
        file is moved via :meth:`upsert_record`, which handles the previous
        rel-path transition (remove old file, write new file, update index)
        uniformly.
        """
        record = self.get_record(memory_id)
        if record is None:
            return None
        record.status = "archived"
        record.superseded_by = superseded_by
        record.version = int(record.version) + 1
        return self.upsert_record(record)

    # ----------------------------------------------------------------- sync

    sync = _store_sync.sync
    _refresh_touched_memory_links = _store_sync._refresh_touched_memory_links

    # --------------------------------------------------------------- search

    search_fts = _store_queries.search_fts
    get_related_entities = _store_queries.get_related_entities

    def recall_by_entity(self, entity: str, limit: int = 20) -> list[MemoryRecord]:
        """Return all non-archived, non-staged records tagging ``entity``."""
        return self.recall_by_entities([entity], limit=limit).get(entity.strip(), [])

    def recall_by_entities(
        self, entities: Sequence[str], limit: int = 20
    ) -> dict[str, list[MemoryRecord]]:
        """Fetch entity candidates in batches, with an independent limit per entity."""
        needles = list(dict.fromkeys(entity.strip() for entity in entities if entity.strip()))
        out: dict[str, list[MemoryRecord]] = {}
        chunk = min(500, self.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - 1)
        for start in range(0, len(needles), chunk):
            batch = needles[start : start + chunk]
            values = ", ".join("(?)" for _ in batch)
            rows = self.conn.execute(
                f"""
                WITH requested(needle) AS (VALUES {values})
                SELECT m.*, requested.needle AS _needle
                FROM requested CROSS JOIN memories AS m
                WHERE m.rowid IN (
                    SELECT rowid FROM memories
                    WHERE status NOT IN ('archived', 'staged')
                      AND superseded_by IS NULL
                      AND entities LIKE '%"' || requested.needle || '"%'
                    ORDER BY created_at DESC, rowid
                    LIMIT ?
                )
                ORDER BY requested.needle, m.created_at DESC, m.rowid
                """,
                (*batch, int(limit)),
            )
            # Preserve exact JSON membership checks after the per-entity SQL limit.
            for row in rows:
                needle = row["_needle"]
                if needle in json.loads(row["entities"]):
                    out.setdefault(needle, []).append(self._row_to_record(row))
        return out

    # ---------------------------------------------------------------- vectors
    # Vector-index operations live in ``embedding_index`` so this module
    # stays focused on canonical Markdown/SQLite persistence. Assigning the
    # functions as methods keeps the public store API unchanged.

    _store_explicit_embedding = embedding_index.store_explicit_embedding
    current_embedding_space = embedding_index.current_embedding_space
    upsert_embedding = embedding_index.upsert_embedding
    refresh_embedding = embedding_index.refresh_embedding
    refresh_embeddings = embedding_index.refresh_embeddings
    embedding_status = embedding_index.embedding_status
    search_vectors = embedding_index.search_vectors
    # Derived-only repair (doctor ``--fix``): rebuild index/vector/link rows
    # without any canonical Markdown, core or skill-script side effects.
    rebuild_derived_state = derived_rebuild.rebuild_derived_state

    # ---------------------------------------------------------------- links
    # Derived explicit/automatic graph edges live in ``memory_links`` so this
    # module stays focused on canonical Markdown/SQLite persistence.
    refresh_memory_links = memory_links.refresh_scope_links
    recompute_automatic_links = memory_links.recompute_automatic_links
    get_memory_links = memory_links.get_memory_links
    get_automatic_neighbors = memory_links.get_automatic_neighbors
    get_dangling_memory_links = memory_links.get_dangling_memory_links
    link_status = memory_links.link_status

    # ------------------------------------------------------------ categories
    # Derived category namespace paths live in ``memory_categories`` so this
    # module stays focused on canonical Markdown/SQLite persistence.
    replace_category_index = category_index.replace_category_index
    category_subtree_ids = category_index.category_subtree_ids
    category_namespace = category_index.category_namespace

    # ------------------------------------------------------------------ core

    def read_core_md(self) -> str:
        path = self.scope_dir / "memories" / "core.md"
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    def write_core_md(self, content: str) -> None:
        """Persist the L3 core memory file.

        ``content`` is written verbatim. A soft warning is logged for callers
        pushing more than 20 non-comment lines but the write proceeds — the
        human curator is the final authority and ``write_core_md`` should
        never lose their work.
        """
        path = self.scope_dir / "memories" / "core.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(path, content)

    # -------------------------------------------------------- working state

    def save_working_state(self, state: SessionWorkingState) -> Path:
        """Mirror the given ``SessionWorkingState`` to ``working/<session_id>.json``.

        Returns the path the state was written to. The JSON is also updated
        by hooks on a periodic cadence for crash-recovery purposes.
        """
        state.updated_at = utc_now_iso()
        working = self.scope_dir / "working"
        working.mkdir(parents=True, exist_ok=True)
        path = working / f"{state.session_id}.json"
        payload = redact_structure(state.to_dict())
        _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=False))
        return path

    @staticmethod
    def _sorted_working_files(working: Path) -> list[Path]:
        candidates = [p for p in working.iterdir() if p.suffix == ".json" and p.is_file()]
        candidates.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        return candidates

    @staticmethod
    def _read_working_state_file(path: Path) -> SessionWorkingState | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        return SessionWorkingState.from_dict(data)

    def load_working_state(self, session_id: str = "latest") -> SessionWorkingState | None:
        """Load a session's working state.

        ``session_id="latest"`` resolves to the most-recently-modified
        ``working/*.json`` file. Otherwise the file matching
        ``working/<session_id>.json`` is loaded.
        """
        working = self.scope_dir / "working"
        if not working.is_dir():
            return None
        if session_id == "latest":
            candidates = self._sorted_working_files(working)
            if not candidates:
                return None
            path = candidates[0]
        else:
            path = working / f"{session_id}.json"
            if not path.exists():
                return None
        return self._read_working_state_file(path)

    def list_working_states(self, limit: int = 5) -> list[SessionWorkingState]:
        """Return up to ``limit`` most-recent working states across sessions."""
        if limit <= 0:
            return []
        working = self.scope_dir / "working"
        if not working.is_dir():
            return []
        out: list[SessionWorkingState] = []
        for path in self._sorted_working_files(working):
            state = self._read_working_state_file(path)
            if state is not None:
                out.append(state)
                if len(out) >= limit:
                    break
        return out

    # ---------------------------------------------------------------- telemetry

    def log_recall_event(
        self,
        session_id: str,
        memory_id: str,
        label: str,
        reason: str | None = None,
    ) -> None:
        """Append a recall telemetry row to ``recall_events``.

        See ``models.TelemetryLabel`` for the three valid ``label`` values
        (``used``, ``ignored``, ``harmful``). Unknown labels are accepted as
        raw strings so future pipelines can extend the taxonomy.
        """
        with self.conn:
            self.conn.execute(
                "INSERT INTO recall_events(session_id, memory_id, label, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (session_id, memory_id, label, reason, utc_now_iso()),
            )

    def get_recent_ignored_ids(self, last_n_sessions: int = 2) -> set[str]:
        """Distinct set of memory IDs labelled ``ignored`` in the last N sessions.

        "Recent" is operationalised as: of all sessions that have at least
        one recall event, take the ``last_n_sessions`` distinct sessions
        whose **latest recall event** has the highest ``rowid`` (the
        autoincrement primary key). Ordering by ``MAX(rowid) DESC`` is used
        in preference to ordering by ``MAX(created_at) DESC`` because
        back-to-back calls within the same millisecond can share an
        ISO-8601 timestamp; ``rowid`` is strictly monotonic within a
        SQLite connection and therefore gives a deterministic recency
        ordering even under tight test loops.
        """
        if last_n_sessions <= 0:
            return set()

        recent_sessions = [
            row["session_id"]
            for row in self.conn.execute(
                "SELECT session_id FROM recall_events "
                "GROUP BY session_id "
                "ORDER BY MAX(rowid) DESC "
                "LIMIT ?",
                (last_n_sessions,),
            ).fetchall()
        ]
        if not recent_sessions:
            return set()
        placeholders = ",".join("?" for _ in recent_sessions)
        rows = self.conn.execute(
            f"SELECT DISTINCT memory_id FROM recall_events "
            f"WHERE label = 'ignored' AND session_id IN ({placeholders})",
            tuple(recent_sessions),
        ).fetchall()
        return {row["memory_id"] for row in rows if row["memory_id"]}

    # =================================================================== internals

    def _existing_rel_path(self, memory_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT rel_path FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        return row["rel_path"] if row else None

    def _replace_db_row(self, record: MemoryRecord) -> None:
        """Persist ``record`` to ``memories`` via INSERT-or-REPLACE on ``id``."""
        trigger_payload: str | None = None
        if record.trigger is not None:
            trigger_payload = json.dumps(record.trigger, default=str)
        success_rate = record.success_rate
        extra = json.dumps(list(record.extra_provenance), default=str)
        findings = json.dumps(list(record.security_findings or []), default=str)
        scan_payload = (
            json.dumps(record.security_scan, default=str) if record.security_scan else None
        )
        revisions_payload = json.dumps(list(record.revisions or []), default=str)
        pending_payload = (
            json.dumps(record.pending_amendment, default=str) if record.pending_amendment else None
        )
        links_payload = json.dumps(list(record.links or []), default=str)
        evolution_payload = json.dumps(list(record.evolution or []), default=str)
        category_rows = category_index.category_rows_for(record.id, record.categories)
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO memories(
                    id, type, level, status, scope, summary, body,
                    entities, categories, metadata, expires_at, source, rel_path, created_at, last_recalled_at,
                    recall_count, ignored_count, supersedes, superseded_by,
                    ttl_policy, trigger_json, success_rate, extra_provenance,
                    version, security_findings, security_scan, effective_from,
                    effective_to, revisions, pending_amendment, correction_kind,
                    links, evolution, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                ON CONFLICT(id) DO UPDATE SET
                    type = excluded.type,
                    level = excluded.level,
                    status = excluded.status,
                    scope = excluded.scope,
                    summary = excluded.summary,
                    body = excluded.body,
                    entities = excluded.entities,
                    categories = excluded.categories,
                    metadata = excluded.metadata,
                    expires_at = excluded.expires_at,
                    source = excluded.source,
                    rel_path = excluded.rel_path,
                    created_at = excluded.created_at,
                    last_recalled_at = excluded.last_recalled_at,
                    recall_count = excluded.recall_count,
                    ignored_count = excluded.ignored_count,
                    supersedes = excluded.supersedes,
                    superseded_by = excluded.superseded_by,
                    ttl_policy = excluded.ttl_policy,
                    trigger_json = excluded.trigger_json,
                    success_rate = excluded.success_rate,
                    extra_provenance = excluded.extra_provenance,
                    version = excluded.version,
                    security_findings = excluded.security_findings,
                    security_scan = excluded.security_scan,
                    effective_from = excluded.effective_from,
                    effective_to = excluded.effective_to,
                    revisions = excluded.revisions,
                    pending_amendment = excluded.pending_amendment,
                    correction_kind = excluded.correction_kind,
                    links = excluded.links,
                    evolution = excluded.evolution,
                    updated_at = excluded.updated_at
                """,
                (
                    record.id,
                    record.type,
                    record.level,
                    record.status,
                    record.scope,
                    record.summary,
                    record.body,
                    json.dumps(list(dict.fromkeys(record.entities))),
                    json.dumps(list(dict.fromkeys(record.categories))),
                    json.dumps(record.metadata) if record.metadata else None,
                    record.expires_at,
                    json.dumps(record.source.to_dict()),
                    record.rel_path or self.target_rel_path(record),
                    record.created_at,
                    record.last_recalled_at,
                    int(record.recall_count),
                    int(record.ignored_count),
                    record.supersedes,
                    record.superseded_by,
                    record.ttl_policy,
                    trigger_payload,
                    success_rate,
                    extra,
                    int(record.version),
                    findings,
                    scan_payload,
                    record.effective_from,
                    record.effective_to,
                    revisions_payload,
                    pending_payload,
                    record.correction_kind,
                    links_payload,
                    evolution_payload,
                    utc_now_iso(),
                ),
            )
            # Derived category paths are maintained here rather than in a
            # separate refresh pass so a single write can never leave the
            # index describing a record that no longer exists in ``memories``.
            self.conn.execute("DELETE FROM memory_categories WHERE memory_id = ?", (record.id,))
            if category_rows:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO memory_categories(memory_id, path, leaf) "
                    "VALUES (?, ?, ?)",
                    category_rows,
                )

    def _replace_fts_row(self, record: MemoryRecord) -> None:
        entities_blob = " ".join(record.entities)
        with self.conn:
            self.conn.execute("DELETE FROM memories_fts WHERE id = ?", (record.id,))
            self.conn.execute(
                "INSERT INTO memories_fts(id, summary, body, entities, rel_path) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    record.id,
                    record.summary,
                    record.body,
                    entities_blob,
                    record.rel_path or self.target_rel_path(record),
                ),
            )

    def _replace_file_index_row(
        self,
        record: MemoryRecord,
        abs_path: Path,
        *,
        prune_previous: bool = True,
    ) -> None:
        try:
            stat = abs_path.stat()
            sha = _sha256_file(abs_path)
        except OSError:
            return
        rel = record.rel_path or self.target_rel_path(record)
        if time.time_ns() - stat.st_mtime_ns > 100_000_000:
            self._stat_hash_cache[rel] = (stat.st_mtime_ns, stat.st_size, sha)
        else:
            self._stat_hash_cache.pop(rel, None)
        with self.conn:
            self.conn.execute(
                "INSERT INTO file_index(rel_path, mtime_ns, sha256, memory_id) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(rel_path) DO UPDATE SET "
                "mtime_ns = excluded.mtime_ns, sha256 = excluded.sha256, memory_id = excluded.memory_id",
                (rel, stat.st_mtime_ns, sha, record.id),
            )
            if prune_previous:
                # Drop rows left at the record's previous location (e.g. after a
                # move to staging/archive) so a later sync() never treats the
                # moved record as deleted-from-disk and purges it. A derived
                # rebuild keeps every canonical mirror path instead, because
                # deleting one would report an intentional skill mirror as
                # index drift immediately after repair.
                self.conn.execute(
                    "DELETE FROM file_index WHERE memory_id = ? AND rel_path != ?",
                    (record.id, rel),
                )

    def _entity_graph_state(self, memory_id: str) -> tuple[bool, list[str]]:
        """Prior graph contribution: (was eligible, entities) for ``memory_id``."""
        row = self.conn.execute(
            "SELECT status, superseded_by, entities FROM memories WHERE id = ?",
            (memory_id,),
        ).fetchone()
        if row is None:
            return False, []
        try:
            entities = [str(entity) for entity in json.loads(row["entities"] or "[]")]
        except (TypeError, ValueError):
            entities = []
        eligible = row["status"] not in ("archived", "staged") and not row["superseded_by"]
        return eligible, entities

    def _adjust_entity_graph(self, entities: Iterable[str], delta: int) -> None:
        unique = list(dict.fromkeys(entities))
        if len(unique) < 2 or delta == 0:
            return
        pairs = list(
            {
                _canonical_entity_pair(unique[i], unique[j])
                for i in range(len(unique))
                for j in range(i + 1, len(unique))
                if unique[i] != unique[j]
            }
        )
        if not pairs:
            return
        with self.conn:
            if delta > 0:
                self.conn.executemany(
                    "INSERT INTO entity_graph(entity_a, entity_b, weight) VALUES (?, ?, ?) "
                    "ON CONFLICT(entity_a, entity_b) DO UPDATE SET weight = weight + ?",
                    [(a, b, delta, delta) for a, b in pairs],
                )
            else:
                self.conn.executemany(
                    "UPDATE entity_graph SET weight = MAX(0, weight + ?) "
                    "WHERE entity_a = ? AND entity_b = ?",
                    [(delta, a, b) for a, b in pairs],
                )
                self.conn.executemany(
                    "DELETE FROM entity_graph WHERE weight = 0 AND entity_a = ? AND entity_b = ?",
                    pairs,
                )

    def _update_entity_graph(
        self, record: MemoryRecord, prior_state: tuple[bool, list[str]] | None = None
    ) -> None:
        """Keep only eligible records' co-occurrences in the derived graph.

        ``prior_state`` is captured before the SQLite row is replaced. Each
        update removes the record's previous contribution and adds the new one
        only when the record is eligible, so repeated upserts no longer inflate
        weights and a quarantined/archived record cannot steer expansion.
        """
        if prior_state is None:
            prior_state = self._entity_graph_state(record.id)
        was_eligible, prior_entities = prior_state
        if was_eligible:
            self._adjust_entity_graph(prior_entities, -1)
        if is_eligible(record):
            self._adjust_entity_graph(record.entities, 1)

    def _walk_markdown(self) -> Iterator[tuple[Path, str]]:
        memories_root = self.scope_dir / "memories"
        prefix_length = len(self.scope_dir.as_posix().rstrip("/")) + 1
        for sub in self.MEMORY_FOLDERS:
            folder = memories_root / sub
            if not folder.is_dir():
                continue
            for path in sorted(folder.rglob("*.md")):
                if path.name == "core.md":
                    continue
                rel = path.as_posix()[prefix_length:]
                yield path, rel

    def _is_duplicate_of_indexed_record(self, record: MemoryRecord, rel: str) -> bool:
        """True when this file holds a record already indexed under another path.

        A single record can legitimately exist at two paths: the skill writer
        emits both a canonical file and a ``SKILL.md``, and older layouts left
        a second copy behind. ``file_index`` keeps one path per record, so
        re-indexing the second copy would move the record's canonical path on
        every ``sync()`` pass and the index would never settle.

        A record that *moved* (e.g. promoted into ``memories/staging/``) is not
        a duplicate: its previous file is gone, and the new path must become
        canonical. So the other indexed path only counts as a duplicate while
        its file still exists on disk.
        """
        if not record.id:
            return False
        rows = self.conn.execute(
            "SELECT rel_path FROM file_index WHERE memory_id = ? AND rel_path != ?",
            (record.id, rel),
        ).fetchall()
        for row in rows:
            other = Path(self.scope_dir) / row[0]
            if other.is_file():
                return True
        return False

    @staticmethod
    def _redact_record_fields(record: MemoryRecord) -> None:
        """Scrub secrets from every field that reaches disk or the index.

        A manual edit or another concurrent writer can insert cleartext
        secrets into frontmatter values, so the sync/rebuild boundary applies
        the same belt-and-braces redaction before persisting a record.
        """
        record.summary = redact_secrets(record.summary or "")
        record.body = redact_secrets(record.body or "")
        record.entities = [
            redact_secrets(str(entity)) if isinstance(entity, str) else entity
            for entity in (record.entities or [])
        ]
        record.categories = [
            redact_secrets(str(c)) if isinstance(c, str) else c for c in (record.categories or [])
        ]
        if isinstance(record.metadata, dict):
            record.metadata = redact_structure(record.metadata)  # type: ignore[assignment]
        if record.trigger is not None:
            record.trigger = redact_structure(record.trigger)  # type: ignore[assignment]
        record.extra_provenance = redact_structure(list(record.extra_provenance or []))  # type: ignore[assignment]
        record.security_findings = redact_structure(list(record.security_findings or []))  # type: ignore[assignment]
        if record.security_scan is not None:
            record.security_scan = redact_structure(record.security_scan)  # type: ignore[assignment]
        record.revisions = redact_structure(list(record.revisions or []))  # type: ignore[assignment]
        if record.pending_amendment is not None:
            record.pending_amendment = redact_structure(record.pending_amendment)  # type: ignore[assignment]
        record.links = redact_structure(list(record.links or []))  # type: ignore[assignment]
        record.evolution = redact_structure(list(record.evolution or []))  # type: ignore[assignment]

    def _index_markdown_file(
        self,
        abs_path: Path,
        rel: str,
        replace: bool = False,
    ) -> bool:
        """Index one Markdown file. Returns True when a record was written.

        A corrupted or stray file returns False without touching the index;
        ``sync()`` then leaves it alone instead of counting it as a change on
        every pass (which would leave the index permanently non-converged).
        Unless replacing, a record already indexed under another existing
        path also returns False.
        """
        try:
            text = abs_path.read_text(encoding="utf-8")
        except OSError:
            return False
        try:
            record = MemoryRecord.from_markdown(text, rel_path=rel)
        except Exception:
            # A corrupted or stray .md file in memories/ must not crash sync().
            return False
        if not replace and self._is_duplicate_of_indexed_record(record, rel):
            # The same record is already indexed under another path that still
            # exists on disk (a skill mirror or a legacy copy). Indexing it
            # again would flip the canonical path on every sync() pass, so the
            # index would never converge.
            return False
        self._redact_record_fields(record)
        # External Markdown (a git pull, a hand-edited file, or a legacy
        # record) enters the active index through this path. A scanner-positive
        # payload must be quarantined before it can affect retrieval, so the
        # canonical file is rewritten under staging/ with its findings.
        if self._apply_ingress_security(record):
            if record.status == "staged":
                self._quarantine_indexed_file(record, abs_path, rel)
            else:
                # A legacy approval was bound to its current payload; rewrite
                # the canonical file so the binding survives rebuilds.
                self.upsert_record(record)
            return True
        # Re-tokenise if ``record.entities`` is empty so FTS5 has something to
        # search; otherwise trust the persisted frontmatter.
        if not record.entities:
            auto_entities, _ = tokenize_entities_and_terms(f"{record.summary}\n{record.body}")
            record.entities = auto_entities
        prior_graph = self._entity_graph_state(record.id)
        self._replace_db_row(record)
        self._replace_fts_row(record)
        self._replace_file_index_row(record, abs_path)
        self._update_entity_graph(record, prior_graph)
        # Ensure every indexed record has a vector produced by the shared
        # preparation boundary. Legacy/unknown or content-changed rows are
        # recomputed under the current effective space; fresh vectors survive.
        self.refresh_embedding(record)
        return True

    def _apply_ingress_security(self, record: MemoryRecord) -> bool:
        """Apply payload-bound review rules to a record found on disk.

        Returns ``True`` when the record must be persisted again (quarantined,
        a stale approval invalidated, or a legacy approval backfilled).

        - A matching payload-bound approval is left exactly as stored, so
          ordinary telemetry and rebuilds do not restage reviewed content.
        - A meaningful edit invalidates the approval, restages the record and
          records which payload fields changed.
        - Current findings without an approval are quarantined once; a scanner
          version bump deliberately re-scans them.
        """
        approval = (record.security_scan or {}).get("approval")
        if record.status == "archived":
            # Archived records are never eligible; editing one on disk must not
            # resurrect it into staging or active retrieval.
            return False
        if isinstance(approval, dict):
            if payload_approval_matches(record):
                return False
            invalidate_payload_approval(record, "payload-changed")
            record.status = "staged"
            record.security_findings = [finding.to_dict() for finding in scan_record(record)]
            return True
        stored = list(record.security_findings or [])
        if has_current_scan(record):
            if record.status != "staged" and stored:
                # Approval created by the earlier ingress milestone: bind it
                # to the current payload once so unchanged content stays
                # approved through this migration and later rebuilds.
                bind_payload_approval(record)
                return True
            return False
        findings = scan_record(record)
        if not findings:
            return False
        apply_quarantine(record, merge_findings(stored, findings))
        return True

    def _quarantine_indexed_file(self, record: MemoryRecord, abs_path: Path, rel: str) -> None:
        """Persist a quarantined record and remove the original active file.

        For a skill, the exact sibling script moves with the record so no
        active owned ``check.sh`` is orphaned by a combined payload/script
        change. A carry failure is recorded on the record instead of silently
        leaving the script active.
        """
        self.upsert_record(record)
        if record.rel_path and record.rel_path != rel:
            carry_script_on_relocation(self, rel, record)
            if abs_path.is_file():
                with contextlib.suppress(OSError):
                    abs_path.unlink()

    _row_to_record = staticmethod(row_to_record)

    @staticmethod
    def _pack_vector(vec: list[float]) -> bytes:
        """Pack a Python list of floats into sqlite-vec's row-major float32 blob."""
        import struct

        return struct.pack(f"{len(vec)}f", *vec)
