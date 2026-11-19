#!/usr/bin/env python3
"""Cold-cache cost of embedding a store's records with the hash embedder.

Builds ``--sizes`` synthetic memory records (Zipf-distributed vocabulary, the
shape of real summaries/bodies), then times ``HashEmbeddingProvider.embed_texts``
over all of them with every process-wide cache cleared before each run. A
control row times ``normalize_embedding_text`` over the same texts, code this
change does not touch. A SHA-256 digest of the packed float64 vectors lets runs
on different revisions be compared for bit-identical output.

Run from the repository root: PYTHONPATH=src .venv/bin/python benchmarks/bench_hash_embedding.py
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import random
import statistics
import struct
import time
from collections.abc import Callable

from agent_memory import embedding_preparation, embeddings
from agent_memory.embeddings import HashEmbeddingProvider

VOCABULARY = 3000


def _vocabulary(rng: random.Random) -> list[str]:
    letters = "abcdefghijklmnopqrstuvwxyz"
    words: set[str] = set()
    while len(words) < VOCABULARY:
        words.add("".join(rng.choice(letters) for _ in range(rng.randint(2, 11))))
    return sorted(words)


def build_texts(size: int) -> list[str]:
    rng = random.Random(1729)
    vocab = _vocabulary(rng)
    weights = [1.0 / (rank + 1) for rank in range(len(vocab))]
    texts = []
    for index in range(size):
        summary = " ".join(rng.choices(vocab, weights, k=10))
        body = " ".join(rng.choices(vocab, weights, k=rng.randint(40, 120)))
        texts.append(f"Record {index}: {summary}\n\n{body}")
    return texts


def _clear_caches() -> None:
    for module in (embeddings, embedding_preparation):
        for value in vars(module).values():
            cache_clear = getattr(value, "cache_clear", None)
            if callable(cache_clear):
                cache_clear()


def _median_ms(run: Callable[[], object], repeats: int) -> float:
    samples = []
    for _ in range(repeats):
        _clear_caches()
        start = time.perf_counter()
        run()
        samples.append((time.perf_counter() - start) * 1000.0)
    return statistics.median(samples)


def _normalize_all(texts: list[str]) -> list[str]:
    return [embedding_preparation.normalize_embedding_text(text) for text in texts]


def vector_digest(vectors: list[list[float]]) -> str:
    digest = hashlib.sha256()
    for vector in vectors:
        digest.update(struct.pack(f"<{len(vector)}d", *vector))
    return digest.hexdigest()[:16]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 5000])
    parser.add_argument("--repeats", type=int, default=7)
    args = parser.parse_args()

    provider = HashEmbeddingProvider()
    print(f"agent_memory: {embeddings.__file__}")
    print("| records | embed_texts median ms | control: normalize median ms | vectors sha256 |")
    print("|---:|---:|---:|---|")
    for size in args.sizes:
        texts = build_texts(size)
        embed_ms = _median_ms(functools.partial(provider.embed_texts, texts), args.repeats)
        control_ms = _median_ms(functools.partial(_normalize_all, texts), args.repeats)
        _clear_caches()
        digest = vector_digest(provider.embed_texts(texts))
        print(f"| {size} | {embed_ms:.1f} | {control_ms:.1f} | `{digest}` |")


if __name__ == "__main__":
    main()
