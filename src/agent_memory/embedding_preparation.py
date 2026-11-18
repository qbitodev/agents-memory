"""Shared preparation boundary for document and query embeddings.

Every managed write, rebuild, sync pass and query uses the functions in this
module so embeddings are produced from one normalized, redacted content input
and tagged with the *effective* backend identity that actually produced them.

Vectors are derived state: canonical Markdown stays the source of truth. The
persisted content fingerprint lets telemetry-only edits (recall counters,
timestamps) reuse a fresh vector while meaningful content changes invalidate
it. A vector whose space does not match the current effective space is never
compared with a query from another space.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any

from .embeddings import EmbeddingProvider, EmbeddingSpace
from .models import MemoryRecord
from .redaction import redact_secrets


@dataclass(frozen=True)
class PreparedEmbedding:
    """A validated vector plus the space and content identity that produced it."""

    vector: list[float]
    space: EmbeddingSpace
    fingerprint: str


@lru_cache(maxsize=4096)
def _normalize_cached(raw: str) -> str:
    redacted = redact_secrets(raw)
    normalized = redacted.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in normalized.split("\n")]
    collapsed: list[str] = []
    blank = False
    for line in lines:
        if not line:
            if blank:
                continue
            blank = True
        else:
            blank = False
        collapsed.append(line)
    return "\n".join(collapsed).strip()


def normalize_embedding_text(text: str) -> str:
    """Return the canonical text used for both document and query embeddings.

    Secrets are redacted before the text can reach a provider, line endings are
    unified, trailing whitespace is dropped and repeated blank lines collapse to
    one blank separator. Counters, history, pending proposals and derived links
    are never part of the input because callers pass only summary/body content.
    """
    return _normalize_cached(str(text or ""))


@lru_cache(maxsize=4096)
def document_text_from_parts(summary: str, body: str) -> str:
    """Canonical redacted document input built directly from raw summary/body strings."""
    clean_summary = _normalize_cached(summary)
    clean_body = _normalize_cached(body)
    if clean_body:
        return f"{clean_summary}\n\n{clean_body}".strip()
    return clean_summary


def document_embedding_text(record: MemoryRecord) -> str:
    """Canonical redacted document input for a memory record."""
    return document_text_from_parts(str(record.summary or ""), str(record.body or ""))


def content_fingerprint(text: str) -> str:
    """Stable SHA-256 fingerprint of already-normalized embedding input."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@lru_cache(maxsize=4096)
def document_fingerprint_from_parts(summary: str, body: str) -> str:
    """Cached SHA-256 fingerprint of a record's canonical embedding input."""
    return content_fingerprint(document_text_from_parts(summary, body))


def document_fingerprint(record: MemoryRecord) -> str:
    """Fingerprint of a record's canonical embedding input."""
    return document_fingerprint_from_parts(str(record.summary or ""), str(record.body or ""))


def coerce_vector(vector: Any) -> list[float] | None:
    """Return a finite ``list[float]`` or ``None`` for unusable output.

    Rejects non-sequences, empty vectors, non-numeric members and NaN/infinite
    values so an unusable provider result can never reach cosine scoring.
    """
    if not isinstance(vector, (list, tuple)) or not vector:
        return None
    values: list[float] = []
    for item in vector:
        try:
            value = float(item)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        values.append(value)
    return values


def _space_with_actual_dimensions(space: EmbeddingSpace, dimensions: int) -> EmbeddingSpace:
    if space.dimensions == dimensions:
        return space
    return replace(space, dimensions=int(dimensions))


def prepare_document_embedding(
    provider: EmbeddingProvider | None,
    text: str,
    *,
    fingerprint: str | None = None,
) -> PreparedEmbedding | None:
    """Embed a canonical document text and describe the effective space."""
    if provider is None:
        return None
    normalized = normalize_embedding_text(text)
    if not normalized:
        return None
    try:
        vectors = provider.embed_texts([normalized])
    except Exception:
        return None
    if not isinstance(vectors, list) or not vectors:
        return None
    vector = coerce_vector(vectors[0])
    if vector is None:
        return None
    space = provider.embedding_space()
    if space is None:
        return None
    return PreparedEmbedding(
        vector=vector,
        space=_space_with_actual_dimensions(space, len(vector)),
        fingerprint=fingerprint or content_fingerprint(normalized),
    )


def prepare_query_embedding(
    provider: EmbeddingProvider | None,
    query: str,
) -> PreparedEmbedding | None:
    """Embed a normalized query and describe the space actually used."""
    if provider is None:
        return None
    normalized = normalize_embedding_text(query)
    if not normalized:
        return None
    try:
        vector = provider.embed_query(normalized)
    except Exception:
        return None
    coerced = coerce_vector(vector)
    if coerced is None:
        return None
    space = provider.embedding_space()
    if space is None:
        return None
    return PreparedEmbedding(
        vector=coerced,
        space=_space_with_actual_dimensions(space, len(coerced)),
        fingerprint=content_fingerprint(normalized),
    )
