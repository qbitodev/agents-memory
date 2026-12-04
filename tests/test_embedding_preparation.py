"""Embedding-space consistency: one document input, effective provider identity.

These tests cover the shared preparation boundary used by writes, rebuilds,
sync and query: normalized redacted document text, content fingerprints,
effective backend identity, stale/legacy/backend-change refresh, and refusal
to compare vectors from different spaces or invalid numeric outputs.
"""

from __future__ import annotations

import json
from pathlib import Path

from agent_memory.embeddings import (
    EmbeddingProvider,
    EmbeddingSpace,
    HashEmbeddingProvider,
)
from agent_memory.models import MemoryRecord, MemorySource
from agent_memory.store import ScopeStore

PROVIDER = HashEmbeddingProvider()


def _record(
    *,
    rid: str = "mem_embedding",
    summary: str = "SQLite WAL is enabled for the index",
    body: str = "Keep busy_timeout at five seconds.",
    scope: str = "project",
) -> MemoryRecord:
    return MemoryRecord(
        id=rid,
        type="semantic",
        summary=summary,
        body=body,
        status="verified",
        scope=scope,
        entities=["path:src/store.py"],
        source=MemorySource(agent="test", session_id="embedding", turn=1),
        created_at="2026-01-15T10:00:00Z",
    )


def _store(tmp_path: Path, provider: EmbeddingProvider | None = None) -> ScopeStore:
    kwargs = {"embedding_provider": provider} if provider is not None else {}
    return ScopeStore(tmp_path / "scope", scope="project", is_project=True, **kwargs)


_MODEL_SPACE = EmbeddingSpace(
    backend="model",
    model="bge-small-en-v1.5",
    dimensions=8,
    algorithm="model-mean",
)
_OTHER_SPACE = EmbeddingSpace(
    backend="model",
    model="bge-base-en-v1.5",
    dimensions=8,
    algorithm="model-mean",
)
_HASH_SPACE = EmbeddingSpace(
    backend="hash",
    model="hash-embedding-v1",
    dimensions=8,
    algorithm="signed-feature-hash",
)


def test_invalid_and_unknown_vectors_are_excluded_before_scoring(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        record = _record()
        store.upsert_record(record)
        space = store.current_embedding_space()
        assert space is not None
        query = PROVIDER.embed_query("sqlite wal index")
        assert query is not None
        baseline = store.search_vectors(query, space=space)
        assert [hit[0].id for hit in baseline] == [record.id]

        nonfinite = [float("nan")] * space.dimensions
        with store.conn:
            store.conn.execute(
                "UPDATE vector_embeddings SET vector_json = ?, dim = ? WHERE memory_id = ?",
                (json.dumps(nonfinite), space.dimensions, record.id),
            )
        assert store.search_vectors(query, space=space) == []

        wrong_dim = [0.5] * 3
        with store.conn:
            store.conn.execute(
                "UPDATE vector_embeddings SET vector_json = ?, dim = ? WHERE memory_id = ?",
                (json.dumps(wrong_dim), 3, record.id),
            )
        assert store.search_vectors(query, space=space) == []

        with store.conn:
            store.conn.execute(
                "UPDATE vector_embeddings SET vector_json = ?, dim = ?, space_key = NULL "
                "WHERE memory_id = ?",
                (json.dumps([0.5] * space.dimensions), space.dimensions, record.id),
            )
        assert store.search_vectors(query, space=space) == []
    finally:
        store.close()


def test_legacy_vector_table_gains_space_metadata_columns(tmp_path: Path) -> None:
    import sqlite3

    scope_dir = tmp_path / "legacy"
    scope_dir.mkdir(parents=True)
    legacy = sqlite3.connect(scope_dir / "memory.db")
    legacy.execute(
        "CREATE TABLE vector_embeddings ("
        "memory_id TEXT PRIMARY KEY, dim INTEGER NOT NULL, vector_json TEXT NOT NULL)"
    )
    legacy.commit()
    legacy.close()

    store = ScopeStore(scope_dir, scope="project", is_project=True)
    try:
        columns = {
            str(row["name"])
            for row in store.conn.execute("PRAGMA table_info(vector_embeddings)").fetchall()
        }
        assert {"space_key", "space_json", "content_fingerprint", "embedded_at"} <= columns
    finally:
        store.close()
