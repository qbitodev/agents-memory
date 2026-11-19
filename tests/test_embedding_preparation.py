"""Embedding-space consistency: one document input, effective provider identity.

These tests cover the shared preparation boundary used by writes, rebuilds,
sync and query: normalized redacted document text, content fingerprints,
effective backend identity, stale/legacy/backend-change refresh, and refusal
to compare vectors from different spaces or invalid numeric outputs.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pytest

from agent_memory import embedding_index
from agent_memory.embedding_preparation import (
    document_embedding_text,
    document_fingerprint,
    document_fingerprint_from_parts,
    prepare_document_embedding,
    prepare_query_embedding,
)
from agent_memory.embeddings import (
    EmbeddingProvider,
    EmbeddingSpace,
    HashEmbeddingProvider,
)
from agent_memory.models import MemoryRecord, MemorySource
from agent_memory.retrieval import hybrid_search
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


def _vector_row(store: ScopeStore, memory_id: str):
    return store.conn.execute(
        "SELECT dim, vector_json, space_key, space_json, content_fingerprint "
        "FROM vector_embeddings WHERE memory_id = ?",
        (memory_id,),
    ).fetchone()


class _FixedSpaceProvider(EmbeddingProvider):
    """Deterministic provider whose space and fallback state are test-controlled."""

    def __init__(
        self,
        space: EmbeddingSpace,
        *,
        dim: int = 8,
        fallback: EmbeddingSpace | None = None,
        fallback_after: int | None = None,
    ) -> None:
        self._space = space
        self._fallback_space = fallback
        self._fallback_active = False
        self._fallback_after = fallback_after
        self._embeds = 0
        self.dim = dim

    def _vec(self, text: str) -> list[float]:
        space = self.embedding_space()
        backend = space.backend if space is not None else "none"
        seed = hashlib.sha256(f"{backend}:{text}".encode()).digest()
        return [((byte / 255.0) - 0.5) for byte in seed[: self.dim]]

    def _maybe_fall_back(self) -> None:
        if (
            self._fallback_space is not None
            and not self._fallback_active
            and self._fallback_after is not None
            and self._embeds >= self._fallback_after
        ):
            self._fallback_active = True

    def embedding_space(self) -> EmbeddingSpace | None:
        if self._fallback_active and self._fallback_space is not None:
            return self._fallback_space
        return self._space

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            self._maybe_fall_back()
            self._embeds += 1
            vectors.append(self._vec(text))
        return vectors

    def embed_query(self, query: str) -> list[float] | None:
        if not query.strip():
            return None
        return self.embed_texts([query])[0]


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


def test_document_input_is_normalized_redacted_and_excludes_telemetry() -> None:
    secret = "sk-" + "abcdef0123456789abcdef01"
    first = _record(
        summary=f"  Rotate the {secret} token  ",
        body="line one   \r\n\r\n\r\nline two",
    )
    same_content = _record(
        summary=f"Rotate the {secret} token",
        body="line one\n\nline two",
    )
    same_content.recall_count = 7
    same_content.last_recalled_at = "2026-02-01T00:00:00Z"
    changed = _record(summary="Rotate the token", body="line one\n\nline three")

    text = document_embedding_text(first)
    assert secret not in text
    assert "[REDACTED]" in text
    assert "\r" not in text
    assert "line one   " not in text
    assert text == document_embedding_text(same_content)
    assert document_fingerprint(first) == document_fingerprint(same_content)
    assert document_fingerprint(first) != document_fingerprint(changed)


def test_store_records_effective_hash_space_and_content_fingerprint(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        record = _record()
        store.upsert_record(record)
        row = _vector_row(store, record.id)
        assert row is not None
        space = store.current_embedding_space()
        assert space is not None
        assert space.backend == "hash"
        assert space.model == "hash-embedding-v1"
        assert space.dimensions == 384
        assert space.algorithm == "signed-feature-hash"
        assert row["space_key"] == space.key
        assert json.loads(row["space_json"])["backend"] == "hash"
        assert row["content_fingerprint"] == document_fingerprint(record)
        expected = PROVIDER.embed_texts([document_embedding_text(record)])[0]
        stored = json.loads(row["vector_json"])
        assert stored == expected
    finally:
        store.close()


def test_content_change_refreshes_vector_but_telemetry_reuses_it(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        record = _record()
        store.upsert_record(record)
        first_vector = _vector_row(store, record.id)["vector_json"]

        record.recall_count += 1
        record.last_recalled_at = "2026-02-01T00:00:00Z"
        store.upsert_record(record)
        assert _vector_row(store, record.id)["vector_json"] == first_vector

        record.body = "Busy timeout raised to fifteen seconds."
        store.upsert_record(record)
        row = _vector_row(store, record.id)
        assert row["vector_json"] != first_vector
        assert row["content_fingerprint"] == document_fingerprint(record)
        expected = PROVIDER.embed_texts([document_embedding_text(record)])[0]
        assert json.loads(row["vector_json"]) == expected
    finally:
        store.close()


def test_unchanged_refresh_reuses_fingerprints_without_recomputing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    try:
        for index in range(3):
            store.upsert_record(_record(rid=f"mem_{index}", summary=f"fact {index}"))
        assert store.refresh_embeddings() == 0

        calls: list[tuple[str, str]] = []

        def counting(summary: str, body: str) -> str:
            calls.append((summary, body))
            return document_fingerprint_from_parts(summary, body)

        monkeypatch.setattr(embedding_index, "document_fingerprint_from_parts", counting)
        assert store.refresh_embeddings() == 0
        assert calls == []
    finally:
        store.close()


def test_refresh_fingerprint_memo_follows_content_edits_and_removals(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        records = [_record(rid=f"mem_{index}", summary=f"fact {index}") for index in range(3)]
        for record in records:
            store.upsert_record(record)
        assert store.refresh_embeddings() == 0

        edited, removed = records[0], records[2]
        edited.body = "Busy timeout raised to fifteen seconds."
        with store.conn:
            store.conn.execute(
                "UPDATE memories SET body = ? WHERE id = ?", (edited.body, edited.id)
            )
            store.conn.execute("DELETE FROM memories WHERE id = ?", (removed.id,))

        assert store.refresh_embeddings() == 1
        row = _vector_row(store, edited.id)
        assert row["content_fingerprint"] == document_fingerprint(edited)
        assert set(store._fingerprint_cache) == {records[0].id, records[1].id}
        assert store.refresh_embeddings() == 0
    finally:
        store.close()


def test_legacy_unknown_vector_is_refreshed_on_sync(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        record = _record()
        store.upsert_record(record)
        with store.conn:
            store.conn.execute(
                "UPDATE vector_embeddings SET space_key = NULL, space_json = NULL, "
                "content_fingerprint = NULL WHERE memory_id = ?",
                (record.id,),
            )
        result = store.sync()
        assert result.get("embeddings_refreshed", 0) >= 1
        row = _vector_row(store, record.id)
        space = store.current_embedding_space()
        assert space is not None
        assert row["space_key"] == space.key
        assert row["content_fingerprint"] == document_fingerprint(record)
        expected = PROVIDER.embed_texts([document_embedding_text(record)])[0]
        assert json.loads(row["vector_json"]) == expected
    finally:
        store.close()


def test_backend_change_refreshes_vectors_and_mixed_spaces_never_compare(
    tmp_path: Path,
) -> None:
    first_provider = _FixedSpaceProvider(_MODEL_SPACE)
    store = _store(tmp_path, first_provider)
    try:
        records = [_record(rid="mem_a"), _record(rid="mem_b", summary="Other fact")]
        for record in records:
            store.upsert_record(record)
        assert {_vector_row(store, rec.id)["space_key"] for rec in records} == {_MODEL_SPACE.key}

        # Query vectors from a different space must not be compared at all.
        query_a = first_provider.embed_query("sqlite wal index")
        assert query_a is not None
        other_query = _FixedSpaceProvider(_OTHER_SPACE).embed_query("sqlite wal index")
        assert other_query is not None
        assert store.search_vectors(other_query, space=_OTHER_SPACE) == []
        assert store.search_vectors(query_a, space=first_provider.embedding_space()) != []

        # Switching the effective backend refreshes every stale vector.
        second_provider = _FixedSpaceProvider(_OTHER_SPACE)
        store.embedding_provider = second_provider
        refreshed = store.refresh_embeddings()
        assert refreshed >= 2
        for record in records:
            row = _vector_row(store, record.id)
            assert row["space_key"] == _OTHER_SPACE.key
            assert (
                json.loads(row["vector_json"])
                == second_provider.embed_texts([document_embedding_text(record)])[0]
            )
        assert store.search_vectors(query_a, space=_MODEL_SPACE) == []
        hits = store.search_vectors(
            second_provider.embed_query("sqlite wal index"),
            space=_OTHER_SPACE,
        )
        assert {hit[0].id for hit in hits} == {rec.id for rec in records}
    finally:
        store.close()


def test_mid_batch_fallback_converges_to_one_effective_space(tmp_path: Path) -> None:
    provider = _FixedSpaceProvider(
        _MODEL_SPACE,
        fallback=_HASH_SPACE,
        fallback_after=1,
    )
    store = _store(tmp_path, provider)
    try:
        records = [_record(rid=f"mem_{index}") for index in range(3)]
        for record in records:
            store.upsert_record(record)
        store.refresh_embeddings()
        final = provider.embedding_space()
        assert final is not None and final.key == _HASH_SPACE.key
        spaces = {_vector_row(store, record.id)["space_key"] for record in records}
        assert spaces == {final.key}
        prepared = prepare_query_embedding(provider, "sqlite wal index")
        assert prepared is not None and prepared.space.key == final.key
        hits = store.search_vectors(prepared.vector, space=prepared.space)
        assert hits
        assert all(math.isfinite(score) for _, score in hits)
    finally:
        store.close()


def test_query_fallback_regenerates_comparable_vectors_during_search(
    tmp_path: Path,
) -> None:
    provider = _FixedSpaceProvider(
        _MODEL_SPACE,
        fallback=_HASH_SPACE,
        fallback_after=None,
    )
    store = _store(tmp_path, provider)
    try:
        for index in range(3):
            store.upsert_record(_record(rid=f"mem_{index}", summary=f"fact {index}"))
        assert {_vector_row(store, f"mem_{index}")["space_key"] for index in range(3)} == {
            _MODEL_SPACE.key
        }

        # The query triggers the fallback; hybrid search must regenerate the
        # stored vectors under the actual effective space before comparing.
        provider._fallback_after = 0
        results = hybrid_search("sqlite wal index", [store], embedding_provider=provider)
        assert results
        assert any("vector" in result.matched_channels for result in results)
        final = provider.embedding_space()
        assert final is not None and final.key == _HASH_SPACE.key
        assert {_vector_row(store, f"mem_{index}")["space_key"] for index in range(3)} == {
            final.key
        }
    finally:
        store.close()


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


def test_per_call_effective_space_and_prepared_query(tmp_path: Path) -> None:
    provider = _FixedSpaceProvider(_MODEL_SPACE, fallback=_HASH_SPACE, fallback_after=1)
    prepared = prepare_document_embedding(provider, "document text")
    assert prepared is not None and prepared.space.key == _MODEL_SPACE.key
    # The next embedding call falls back, so identity is reported at call time.
    fallback_prepared = prepare_query_embedding(provider, "query text")
    assert fallback_prepared is not None
    assert fallback_prepared.space.backend == "hash"
    assert fallback_prepared.space.key == _HASH_SPACE.key
    assert provider.embedding_space() == _HASH_SPACE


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
