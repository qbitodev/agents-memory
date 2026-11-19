"""FastEmbed initialization is deferred without changing vector spaces."""

from __future__ import annotations

import builtins
from types import SimpleNamespace

import pytest

from agent_memory import embeddings
from agent_memory.config import EmbeddingConfig


def test_fastembed_is_lazy_and_preserves_vectors_and_space(monkeypatch):
    constructions = []
    imports = []

    def make_model(model_name):
        constructions.append(model_name)
        return SimpleNamespace(embed=lambda texts: [[3.0, 4.0] for _ in texts])

    original_import = builtins.__import__

    def import_module(name, *args, **kwargs):
        if name == "fastembed":
            imports.append(name)
            return SimpleNamespace(TextEmbedding=make_model)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(embeddings.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(builtins, "__import__", import_module)
    provider = embeddings.get_embedding_provider(EmbeddingConfig(dimension=2))
    expected_space = embeddings.EmbeddingSpace(
        backend="fastembed",
        model="BAAI/bge-small-en-v1.5",
        dimensions=2,
        algorithm="fastembed-textembedding",
    )
    assert provider.embedding_space().to_dict() == expected_space.to_dict()
    assert provider.embed_texts([]) == []
    assert provider.embed_query("  ") is None
    assert imports == constructions == []
    assert provider.embed_texts(["first", "second"]) == [[0.6, 0.8], [0.6, 0.8]]
    assert provider.embed_query("third") == [0.6, 0.8]
    assert constructions == [expected_space.model]
    assert imports == ["fastembed"]
    assert provider.embedding_space() == expected_space


@pytest.mark.parametrize("failure", ["import", "construction", "embed"])
def test_fastembed_failure_uses_hash_space_and_vectors(monkeypatch, failure):
    attempts = []
    original_import = builtins.__import__

    def fail(*args):
        raise RuntimeError("unavailable model")

    def make_model(*args):
        if failure == "construction":
            fail()
        return SimpleNamespace(embed=fail)

    def import_module(name, *args, **kwargs):
        if name == "fastembed":
            attempts.append(name)
            if failure == "import":
                raise ImportError("unavailable dependency")
            return SimpleNamespace(TextEmbedding=make_model)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(embeddings.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(builtins, "__import__", import_module)
    provider = embeddings.get_embedding_provider(EmbeddingConfig(dimension=12))
    fallback = embeddings.HashEmbeddingProvider(dim=12)
    assert provider.embed_texts(["hello"]) == fallback.embed_texts(["hello"])
    assert provider.embed_query("again") == fallback.embed_query("again")
    assert provider.embedding_space() == fallback.embedding_space()
    assert attempts == ["fastembed"]


def test_missing_fastembed_preserves_hash_identity_without_embedding(monkeypatch):
    monkeypatch.setattr(embeddings.importlib.util, "find_spec", lambda name: None)
    provider = embeddings.get_embedding_provider(EmbeddingConfig(dimension=12))
    fallback = embeddings.HashEmbeddingProvider(dim=12)
    assert provider.embedding_space() == fallback.embedding_space()
    assert provider.embed_query("hello") == fallback.embed_query("hello")
    direct = embeddings.FastEmbeddingProvider()
    assert direct.embedding_space() == embeddings.HashEmbeddingProvider().embedding_space()
