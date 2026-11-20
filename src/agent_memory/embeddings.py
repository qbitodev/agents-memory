"""Embedding providers for Agent Memory.

Prefers ``fastembed`` when installed and enabled; otherwise falls back to a
deterministic local trigram/token feature-hashing embedding so that vector
search and the eval harness work fully offline with no network downloads.
"""

from __future__ import annotations

import hashlib
import importlib.util
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from .config import EmbeddingConfig

DEFAULT_DIMENSION = 384

#: Version of the canonical document input used for embeddings. Bump this when
#: the normalization/redaction rules in ``embedding_preparation`` change so old
#: vectors are treated as a different embedding space instead of comparable.
DEFAULT_INPUT_VERSION = "memory-content-v1"


@dataclass(frozen=True)
class EmbeddingSpace:
    """Identity of the embedding space that produced a vector.

    ``backend`` is the *actual* runtime backend (``hash`` when a configured
    model provider fell back offline), never the configured-but-failed one.
    ``key`` is the persisted comparison identity; vectors from different keys
    are never compared.
    """

    backend: str
    model: str
    dimensions: int
    algorithm: str
    input_version: str = DEFAULT_INPUT_VERSION

    @property
    def key(self) -> str:
        return "|".join(
            (
                self.backend,
                self.model,
                str(int(self.dimensions)),
                self.algorithm,
                self.input_version,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "model": self.model,
            "dimensions": int(self.dimensions),
            "algorithm": self.algorithm,
            "input_version": self.input_version,
            "key": self.key,
        }

    @classmethod
    def from_dict(cls, data: Any) -> EmbeddingSpace | None:
        if not isinstance(data, dict):
            return None
        try:
            return cls(
                backend=str(data["backend"]),
                model=str(data["model"]),
                dimensions=int(data["dimensions"]),
                algorithm=str(data["algorithm"]),
                input_version=str(data.get("input_version") or DEFAULT_INPUT_VERSION),
            )
        except (KeyError, TypeError, ValueError):
            return None


_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_TRIGRAM_RE = re.compile(r"[a-z0-9]{3,}")


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


#: Bound on the per-token feature cache. An entry holds one token's unigram and
#: character-trigram slots (about 1.1 KB for a typical 8-letter token), so a
#: full cache retains roughly 9 MB.
_TOKEN_FEATURE_CACHE_SIZE = 8192


def _feature_slot(feature: str, dim: int, weight: float) -> tuple[int, float]:
    """Return the bucket index and signed weight a hashed feature adds."""
    # security: allow WEAK_HASH -- md5 here is a locality-sensitive hash for
    # feature bucketing in the offline fallback embedder, not a security
    # digest; changing it would invalidate every stored vector.
    digest = hashlib.md5(feature.encode("utf-8")).hexdigest()
    sign = 1.0 if (int(digest[8], 16) & 1) == 0 else -1.0
    return int(digest[:8], 16) % dim, sign * weight


@lru_cache(maxsize=_TOKEN_FEATURE_CACHE_SIZE)
def _token_features(token: str, dim: int) -> tuple[tuple[int, float], ...]:
    """Unigram (1.0) and character-trigram (0.5) slots of one token, in order."""
    slots = [_feature_slot(f"w:{token}", dim, 1.0)]
    if len(token) >= 4:
        tri = f"<{token}>"
        slots.extend(_feature_slot(f"c:{tri[i : i + 3]}", dim, 0.5) for i in range(len(tri) - 2))
    return tuple(slots)


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Return cosine similarity between two vectors, 0.0 when undefined.

    Vectors of differing length are compared over the shared prefix so callers
    never crash on mismatched dimensions; zero-norm vectors yield 0.0.
    """
    if not vec_a or not vec_b:
        return 0.0
    n = min(len(vec_a), len(vec_b))
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for i in range(n):
        a = float(vec_a[i])
        b = float(vec_b[i])
        dot += a * b
        norm_a += a * a
        norm_b += b * b
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def jaccard_token_set(text: str, entities: list[str]) -> frozenset[str]:
    """Tokenize text and include normalized, nonempty entities."""
    return frozenset(_tokenize(text)) | frozenset(
        str(entity).strip().lower() for entity in (entities or []) if str(entity).strip()
    )


def jaccard_from_sets(a: frozenset[str], b: frozenset[str]) -> float:
    """Jaccard similarity of token sets, or zero for two empty sets."""
    intersection = len(a & b)
    union = len(a) + len(b) - intersection
    return intersection / union if union else 0.0


def jaccard_similarity(
    text_a: str,
    entities_a: list[str],
    text_b: str,
    entities_b: list[str],
) -> float:
    """Jaccard similarity over token sets plus normalized entity sets."""
    return jaccard_from_sets(
        jaccard_token_set(text_a, entities_a), jaccard_token_set(text_b, entities_b)
    )


class EmbeddingProvider:
    """Base class: override ``embed_texts`` in subclasses."""

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError

    def embed_query(self, query: str) -> list[float] | None:
        raise NotImplementedError

    def embedding_space(self) -> EmbeddingSpace | None:
        """Report the *currently effective* space, or ``None`` when disabled.

        Providers that can degrade at runtime (for example ``fastembed``
        without a cached model) must report the space actually in use after
        the latest call, not the configured model.
        """
        return None


def _normalize(vector: list[float]) -> list[float]:
    """L2-normalize in float64.

    Model backends often return float32 vectors, whose norm drifts from 1.0 by
    ~1e-8. Normalizing in double precision keeps unit-length vectors exact and
    makes cosine similarity equal to the dot product.
    """
    norm = math.sqrt(sum(float(v) * float(v) for v in vector))
    if norm <= 0.0:
        return vector
    return [float(v) / norm for v in vector]


class HashEmbeddingProvider(EmbeddingProvider):
    """Deterministic local feature-hashing embedding (dim=384).

    Features: word unigrams (weight 1.0), word bigrams (0.7), character
    trigrams of each token (0.5), and surfaced entities (1.0). Signed hashed
    features are accumulated then L2-normalized, giving stable similarity
    semantics without any network access or model download.
    """

    def __init__(self, dim: int = DEFAULT_DIMENSION, **kwargs: Any) -> None:
        self.dim = int(dim) if dim and dim > 0 else DEFAULT_DIMENSION
        self.model_name = "hash-embedding-v1"

    def _vector(self, text: str, entities: list[str] | None = None) -> list[float]:
        vec = [0.0] * self.dim
        tokens = _tokenize(text)
        for token in tokens:
            for index, weight in _token_features(token, self.dim):
                vec[index] += weight
        for i in range(len(tokens) - 1):
            index, weight = _feature_slot(f"b:{tokens[i]}:{tokens[i + 1]}", self.dim, 0.7)
            vec[index] += weight
        for entity in entities or []:
            key = f"e:{str(entity).strip().lower()}"
            if not key[2:]:
                continue
            index, weight = _feature_slot(key, self.dim, 1.0)
            vec[index] += weight

        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
        return vec

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        return [self._vector(text) for text in texts]

    def embed_query(self, query: str) -> list[float] | None:
        if not query or not query.strip():
            return None
        return self._vector(query)

    def embedding_space(self) -> EmbeddingSpace:
        return EmbeddingSpace(
            backend="hash",
            model=self.model_name,
            dimensions=self.dim,
            algorithm="signed-feature-hash",
        )


class FastEmbeddingProvider(EmbeddingProvider):
    """``fastembed``-backed provider; degrades to HashEmbeddingProvider."""

    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5", **kwargs: Any) -> None:
        self.model_name = model_name
        self.dim = int(kwargs.get("dim") or DEFAULT_DIMENSION)
        self._model: Any | None = None
        self._fallback: HashEmbeddingProvider | None = None
        if importlib.util.find_spec("fastembed") is None:
            self._fallback = HashEmbeddingProvider(dim=self.dim)

    def _ensure_model(self) -> Any | None:
        if self._fallback is not None:
            return None
        if self._model is None:  # pragma: no cover - requires model download
            try:
                from fastembed import TextEmbedding

                self._model = TextEmbedding(self.model_name)
            except Exception:
                self._fallback = HashEmbeddingProvider(dim=self.dim)
                return None
        return self._model

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if self._fallback is not None:
            return self._fallback.embed_texts(texts)
        model = self._ensure_model()
        if model is None or self._fallback is not None:
            return self._fallback.embed_texts(texts) if self._fallback else []
        try:  # pragma: no cover - requires network/model cache
            return [_normalize([float(v) for v in vec]) for vec in model.embed(texts)]
        except Exception:  # pragma: no cover - network/model failure
            self._fallback = self._fallback or HashEmbeddingProvider(dim=self.dim)
            return self._fallback.embed_texts(texts)

    def embed_query(self, query: str) -> list[float] | None:
        if not query or not query.strip():
            return None
        results = self.embed_texts([query])
        if not results:
            return None
        return results[0]

    def embedding_space(self) -> EmbeddingSpace:
        provider_space = self._fallback.embedding_space() if self._fallback is not None else None
        if provider_space is not None:
            return provider_space
        return EmbeddingSpace(
            backend="fastembed",
            model=self.model_name,
            dimensions=self.dim,
            algorithm="fastembed-textembedding",
        )


class NullEmbeddingProvider(EmbeddingProvider):
    """Disabled provider: never produces vectors."""

    def __init__(self, **kwargs: Any) -> None:
        self.model_name = "none"
        self.dim = 0

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return []

    def embed_query(self, query: str) -> list[float] | None:
        return None

    def embedding_space(self) -> None:
        return None


def get_embedding_provider(config: EmbeddingConfig | None = None) -> EmbeddingProvider:
    """Return the configured embedding provider with offline-safe fallback.

    Uses ``fastembed`` ``TextEmbedding`` when the package is importable and
    ``config.enabled`` is True; otherwise returns a deterministic local
    ``HashEmbeddingProvider`` (dim=384) so vector search still works offline.
    """
    cfg = config or EmbeddingConfig()
    if not cfg.enabled:
        return NullEmbeddingProvider()
    if str(cfg.provider).lower() in ("none", "disabled", "null"):
        return NullEmbeddingProvider()

    dim = int(getattr(cfg, "dimension", DEFAULT_DIMENSION) or DEFAULT_DIMENSION)
    model_name = str(getattr(cfg, "model_name", "BAAI/bge-small-en-v1.5"))

    if importlib.util.find_spec("fastembed") is None:
        return HashEmbeddingProvider(dim=dim)

    return FastEmbeddingProvider(model_name=model_name, dim=dim)
