"""Derived vector-index operations for ``ScopeStore``.

Kept separate from the canonical Markdown/SQLite store so the persistence
module stays focused. Every function takes the owning ``ScopeStore`` and
operates on its SQLite connection and in-memory vector cache. Vectors carry an
effective ``EmbeddingSpace`` identity and content fingerprint; unknown, stale
or foreign-space rows are regenerated or excluded rather than compared.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from .embedding_preparation import (
    coerce_vector,
    document_embedding_text,
    document_fingerprint,
    document_fingerprint_from_parts,
    prepare_document_embedding,
)
from .embeddings import EmbeddingSpace
from .models import MemoryRecord, utc_now_iso

if TYPE_CHECKING:  # pragma: no cover - avoids a runtime import cycle
    from .store import ScopeStore


def upsert_embedding(
    store: ScopeStore,
    memory_id: str,
    vector: list[float],
    *,
    space: EmbeddingSpace | None = None,
    content_fingerprint: str | None = None,
) -> None:
    """Store a validated embedding plus its effective-space metadata."""
    vec_floats = coerce_vector(vector)
    if vec_floats is None:
        return
    from operator import mul

    vector_json = json.dumps(vec_floats)
    norm_b = sum(map(mul, vec_floats, vec_floats)) ** 0.5
    store._vector_cache[memory_id] = (vector_json, vec_floats, norm_b)
    seq = getattr(store, "_vector_seq_counter", 0) + 1
    store._vector_seq_counter = seq
    vec_seqs = getattr(store, "_vector_seqs", None)
    if isinstance(vec_seqs, dict):
        vec_seqs[memory_id] = seq
    space_key = space.key if space is not None else None
    space_json = json.dumps(space.to_dict()) if space is not None else None
    with store.conn:
        store.conn.execute(
            "INSERT INTO vector_embeddings("
            "memory_id, dim, vector_json, space_key, space_json, "
            "content_fingerprint, embedded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(memory_id) DO UPDATE SET "
            "dim = excluded.dim, vector_json = excluded.vector_json, "
            "space_key = excluded.space_key, space_json = excluded.space_json, "
            "content_fingerprint = excluded.content_fingerprint, "
            "embedded_at = excluded.embedded_at",
            (
                memory_id,
                len(vec_floats),
                vector_json,
                space_key,
                space_json,
                content_fingerprint,
                utc_now_iso(),
            ),
        )
    if store._vec_available:
        try:
            packed = store._pack_vector(vec_floats)
            with store.conn:
                store.conn.execute("DELETE FROM vec_memories WHERE memory_id = ?", (memory_id,))
                store.conn.execute(
                    "INSERT INTO vec_memories(memory_id, embedding) VALUES (?, ?)",
                    (memory_id, packed),
                )
        except sqlite3.OperationalError:
            store._vec_available = False


def current_embedding_space(store: ScopeStore) -> EmbeddingSpace | None:
    """Return the provider's currently effective space, if any."""
    return store.embedding_provider.embedding_space()


def store_explicit_embedding(store: ScopeStore, record: MemoryRecord, vector: list[float]) -> None:
    """Persist a caller-supplied vector under the store's effective space.

    Internal callers no longer precompute vectors; this compatibility path
    keeps legacy integrations working while still binding the row to the
    document fingerprint and current space so stale/mixed comparisons stay
    impossible. Unusable vectors are dropped instead of being stored.
    """
    vec = coerce_vector(vector)
    if vec is None:
        return
    upsert_embedding(
        store,
        record.id,
        vec,
        space=current_embedding_space(store),
        content_fingerprint=document_fingerprint(record),
    )


def vector_metadata(store: ScopeStore, memory_id: str) -> tuple[str | None, str | None, int] | None:
    row = store.conn.execute(
        "SELECT space_key, content_fingerprint, dim FROM vector_embeddings WHERE memory_id = ?",
        (memory_id,),
    ).fetchone()
    if row is None:
        return None
    return row["space_key"], row["content_fingerprint"], int(row["dim"])


def vector_metadata_map(
    store: ScopeStore,
) -> dict[str, tuple[str | None, str | None, int]]:
    rows = store.conn.execute(
        "SELECT memory_id, space_key, content_fingerprint, dim FROM vector_embeddings"
    ).fetchall()
    return {
        str(row["memory_id"]): (
            row["space_key"],
            row["content_fingerprint"],
            int(row["dim"]),
        )
        for row in rows
    }


def refresh_record_embedding(
    store: ScopeStore,
    record: MemoryRecord,
    current: EmbeddingSpace | None,
    metadata: tuple[str | None, str | None, int] | None,
) -> bool:
    fingerprint = document_fingerprint(record)
    if (
        metadata is not None
        and current is not None
        and metadata[0] == current.key
        and metadata[1] == fingerprint
        and metadata[2] == current.dimensions
    ):
        return False
    prepared = prepare_document_embedding(
        store.embedding_provider,
        document_embedding_text(record),
        fingerprint=fingerprint,
    )
    if prepared is None:
        return False
    upsert_embedding(
        store,
        record.id,
        prepared.vector,
        space=prepared.space,
        content_fingerprint=prepared.fingerprint,
    )
    return True


def refresh_embedding(store: ScopeStore, record: MemoryRecord) -> bool:
    """Regenerate ``record``'s vector when missing, stale or from another space.

    A vector is reused only when its content fingerprint matches the canonical
    redacted document input *and* its space matches the current effective
    provider space. That preserves telemetry-only writes while refreshing
    content edits, legacy unknown rows and backend changes.
    """
    return refresh_record_embedding(
        store,
        record,
        current_embedding_space(store),
        vector_metadata(store, record.id),
    )


def _fingerprint_entry(
    memo: dict[str, tuple[str, str, str]], memory_id: str, summary: str, body: str
) -> tuple[str, str, str]:
    """Return ``(summary, body, fingerprint)``, reusing ``memo`` only for identical content."""
    cached = memo.get(memory_id)
    if cached is None or cached[0] != summary or cached[1] != body:
        cached = (summary, body, document_fingerprint_from_parts(summary, body))
    return cached


def record_fingerprint(store: ScopeStore, record: MemoryRecord) -> str:
    """Fingerprint ``record`` through the scope memo that ``refresh_embeddings`` keeps.

    A miss is stored so later readers reuse it; the next refresh pass rebuilds
    the memo from the live rows, which drops entries for deleted records.
    """
    entry = _fingerprint_entry(
        store._fingerprint_cache, record.id, str(record.summary or ""), str(record.body or "")
    )
    store._fingerprint_cache[record.id] = entry
    return entry[2]


def refresh_embeddings(store: ScopeStore) -> int:
    """Refresh every stale, legacy or foreign vector in this scope.

    Vector metadata is read once so the pass does not issue one query per
    record. Content fingerprints are memoized per record ID and reused only
    while the summary and body are unchanged, so unchanged passes skip
    re-normalization at any store size instead of thrashing a bounded LRU; the
    memo keeps only the records seen in the latest pass. After the main pass, a
    mid-batch provider fallback is reconciled: any row still tagged with a
    different space is regenerated under the final effective space so no
    mixed-space rows remain.
    """
    current = current_embedding_space(store)
    if current is None:
        return 0
    refreshed = 0
    metadata = vector_metadata_map(store)
    rows = store.conn.execute("SELECT * FROM memories").fetchall()
    previous_fingerprints = store._fingerprint_cache
    fingerprints: dict[str, tuple[str, str, str]] = {}
    for row in rows:
        row_id = str(row["id"])
        existing_meta = metadata.get(row_id)
        if existing_meta is not None:
            cached = _fingerprint_entry(
                previous_fingerprints, row_id, str(row["summary"] or ""), str(row["body"] or "")
            )
            fingerprints[row_id] = cached
            fp = cached[2]
            if (
                existing_meta[0] == current.key
                and existing_meta[1] == fp
                and existing_meta[2] == current.dimensions
            ):
                continue
        record = store._row_to_record(row)
        if refresh_record_embedding(store, record, current, existing_meta):
            refreshed += 1
    store._fingerprint_cache = fingerprints

    final_space = current_embedding_space(store)
    if final_space is None:
        return refreshed
    mixed = store.conn.execute(
        "SELECT m.* FROM vector_embeddings v JOIN memories m ON m.id = v.memory_id "
        "WHERE v.space_key IS NULL OR v.space_key != ?",
        (final_space.key,),
    ).fetchall()
    for row in mixed:
        mixed_record = store._row_to_record(row)
        prepared = prepare_document_embedding(
            store.embedding_provider, document_embedding_text(mixed_record)
        )
        if prepared is None:
            continue
        upsert_embedding(
            store,
            mixed_record.id,
            prepared.vector,
            space=prepared.space,
            content_fingerprint=prepared.fingerprint,
        )
        refreshed += 1
    return refreshed


def embedding_status(store: ScopeStore) -> dict[str, Any]:
    """Report the effective space and vector freshness counts for diagnostics."""
    space = current_embedding_space(store)
    total = int(store.conn.execute("SELECT COUNT(*) AS n FROM vector_embeddings").fetchone()["n"])
    unknown = int(
        store.conn.execute(
            "SELECT COUNT(*) AS n FROM vector_embeddings WHERE space_key IS NULL"
        ).fetchone()["n"]
    )
    current = 0
    if space is not None:
        current = int(
            store.conn.execute(
                "SELECT COUNT(*) AS n FROM vector_embeddings WHERE space_key = ?",
                (space.key,),
            ).fetchone()["n"]
        )
    return {
        "space": space.to_dict() if space is not None else None,
        "total": total,
        "current": current,
        "stale": max(0, total - unknown - current),
        "unknown": unknown,
    }


def search_vectors(
    store: ScopeStore,
    query_vector: list[float],
    type_filter: str | None = None,
    limit: int = 30,
    space: EmbeddingSpace | None = None,
) -> list[tuple[MemoryRecord, float]]:
    """Cosine KNN over stored embeddings from the *same* embedding space.

    Without ``sqlite-vec`` this is an in-Python scan of stored vectors —
    acceptable for personal-scale stores (≤ thousands of memories). Only rows
    whose persisted space matches ``space`` (default: the current effective
    provider space) and whose dimension matches the query are scored. Unknown
    legacy, foreign-backend, malformed and non-finite vectors are excluded
    before any cosine computation.
    """
    query = coerce_vector(query_vector)
    if query is None:
        return []
    target = space if space is not None else current_embedding_space(store)
    if target is None:
        return []
    from operator import mul

    norm_a = sum(map(mul, query, query)) ** 0.5
    if norm_a <= 0.0:
        return []
    qlen = len(query)
    # Score from IDs and vectors only, then load full rows for the winners.
    # Both reads share one snapshot so a concurrent writer cannot drop or
    # change a winner between them.
    with _read_snapshot(store.conn):
        rows = store.conn.execute(
            "SELECT v.memory_id AS memory_id, v.vector_json AS vector_json, m.type AS type "
            "FROM vector_embeddings v JOIN memories m ON m.id = v.memory_id "
            "WHERE m.status NOT IN ('archived', 'staged') AND m.superseded_by IS NULL "
            "AND v.space_key = ? AND v.dim = ?",
            (target.key, qlen),
        ).fetchall()
        scored: list[tuple[str, float]] = []
        for row in rows:
            if type_filter is not None and row["type"] != type_filter:
                continue
            mem_id = row["memory_id"]
            vjson = row["vector_json"]
            cached = store._vector_cache.get(mem_id)
            vec: list[float] | None
            if cached is not None and cached[0] == vjson:
                vec, norm_b = cached[1], cached[2]
            else:
                try:
                    loaded_vec = json.loads(vjson)
                except (TypeError, ValueError):
                    continue
                coerced = coerce_vector(loaded_vec)
                if coerced is None or len(coerced) != qlen:
                    continue
                vec = coerced
                norm_b = float(sum(map(mul, vec, vec)) ** 0.5) if vec else 0.0
                store._vector_cache[mem_id] = (vjson, vec, norm_b)
            if vec is None or len(vec) != qlen or norm_b <= 0.0:
                continue
            score = float(sum(map(mul, query, vec)) / (norm_a * norm_b))
            if not math.isfinite(score):
                continue
            scored.append((mem_id, score))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        winners = scored[: int(limit)]
        records = store.get_records([mem_id for mem_id, _ in winners])
    return [(records[mem_id], score) for mem_id, score in winners if mem_id in records]


@contextmanager
def _read_snapshot(conn: sqlite3.Connection) -> Iterator[None]:
    """Run consecutive reads against one SQLite snapshot.

    Inside an open transaction the reads already share its snapshot; otherwise
    a deferred read transaction is opened for the block and ended afterwards.
    """
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.execute("COMMIT")
