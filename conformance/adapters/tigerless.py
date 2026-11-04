"""Conformance adapter for the Tigerless ``agent-memory`` core.

This module is imported *inside the peer interpreter* — the Tigerless core
also installs as ``agent_memory``, so it must never share an import path with
this repository's package of the same name.

What the adapter uses is the real peer API:

* ``Store(root, config)`` with ``Config.default()`` and
  ``index.vector_enabled = False`` (the core's own offline mode);
* ``store.record(...)`` with the peer's real ``fact`` schema;
* ``Recall(store).recall(query, limit=...)`` for retrieval — the adapter never
  re-ranks or re-orders what the peer returned;
* ``store.correct(name, abstract=..., body=...)`` for the in-place correction;
* ``store.delete(name)`` for the peer's soft invalidation;
* ``store.read(name, level=...)`` for the peer's native disclosure levels;
* ``store.find(name)`` for the canonical record and its Markdown path.

Scope isolation is *physical*: two separately initialised store roots, not a
built-in tenancy feature of the peer.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from agent_memory.core.config import Config
from agent_memory.core.errors import NotFoundError
from agent_memory.core.recall import Recall
from agent_memory.core.store import Store

from ..protocol import Hit, UnsupportedOperationError

#: The peer module this adapter drives. The peer core installs as a PEP 420
#: namespace package, so the concrete submodule is named here: a namespace
#: package has no ``__file__`` and cannot prove its origin.
PEER_MODULE = "agent_memory.core.store"
#: The installed distribution that provides it.
PEER_DISTRIBUTION = "agent-memory-core"
#: Path (relative to the repositories root) the distribution must come from.
PEER_REPO_SUBDIR = "agent-memory/packages/core"
#: The peer is a separate project: it must not import this repository's source.
EXPECT_LOCAL_SOURCE = False

#: The label this adapter's measurements carry.
MODE = "tigerless-lexical-no-vectors"


class TigerlessAdapter:
    """Drive the Tigerless agent-memory core through the conformance protocol."""

    name = "tigerless-agent-memory"
    project = "agent-memory (Tigerless)"

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._stores: dict[str, Store] = {}
        self._recalls: dict[str, Recall] = {}
        self._counter = 0

    # -- lifecycle ---------------------------------------------------------
    def capabilities(self) -> frozenset[str]:
        return frozenset(
            {
                "add",
                "search",
                "delete",
                "update",
                "persist",
                "namespace",
                "markdown_source",
                "progressive_disclosure",
            }
        )

    @property
    def mode(self) -> str:
        return MODE

    def setup(self, *, reset: bool = True) -> None:
        """Create the store roots; ``reset=True`` starts from empty stores."""
        self._close_stores()
        self._counter = 0
        if reset:
            for path in self._store_roots().values():
                _remove_tree(path)
        for key, path in self._store_roots().items():
            store = Store(path, self._config())
            store.init()
            self._stores[key] = store
            self._recalls[key] = Recall(store)

    def teardown(self) -> None:
        self._close_stores()

    def restart(self) -> None:
        """Close the stores and reopen the same roots."""
        self._close_stores()
        for key, path in self._store_roots().items():
            store = Store(path, self._config())
            store.init()
            self._stores[key] = store
            self._recalls[key] = Recall(store)

    def flush(self) -> None:
        """Project the canonical files into the search index."""
        for store in self._stores.values():
            store.sync_index()

    # -- operations --------------------------------------------------------
    def add(
        self,
        content: str,
        *,
        namespace: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        if metadata:
            raise UnsupportedOperationError(
                "the peer store has no arbitrary metadata attachment path"
            )
        store = self._store_for(namespace)
        lines = [line for line in content.strip().splitlines() if line.strip()]
        abstract = lines[0].strip() if lines else content.strip()
        body = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
        self._counter += 1
        record = store.record(
            type="fact",
            fields={"project": "comparison", "subject": abstract},
            name=_slug(self._counter, content),
            abstract=abstract,
            body=body,
            create_group=True,
        )
        return record.name

    def search(
        self,
        query: str,
        limit: int = 5,
        *,
        namespace: str | None = None,
        metadata_filter: dict[str, Any] | None = None,
        tier: str | None = None,
    ) -> list[Hit]:
        if metadata_filter:
            raise UnsupportedOperationError("the peer recall has no metadata filter")
        recall = self._recall_for(namespace)
        hits = recall.recall(query, limit=limit)
        results: list[Hit] = []
        for hit in hits:
            store = self._store_containing(hit.name)
            text = self._render(store, hit.name, hit.abstract, tier)
            results.append(
                Hit(
                    id=hit.name,
                    text=text,
                    score=hit.score,
                    metadata={},
                )
            )
        return results

    def delete(self, memory_id: str) -> bool:
        store = self._store_containing(memory_id)
        if store is None:
            return False
        try:
            store.delete(memory_id)
        except NotFoundError:
            return False
        return True

    def update(self, memory_id: str, content: str) -> bool:
        store = self._store_containing(memory_id)
        if store is None:
            return False
        record = store.find(memory_id)
        if record is None:
            return False
        lines = [line for line in content.strip().splitlines() if line.strip()]
        abstract = lines[0].strip() if lines else content.strip()
        body = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
        try:
            store.correct(memory_id, abstract=abstract, body=body)
        except NotFoundError:
            return False
        return True

    def pending_updates(self) -> int:
        """The peer core has no review gate: corrections apply immediately."""
        return 0

    def approve_updates(self) -> int:
        """The peer core has no review gate: there is nothing to approve."""
        return 0

    def canonical_path(self, memory_id: str) -> Path | None:
        record = self._find_anywhere(memory_id)
        if record is None or record.path is None:
            return None
        return Path(record.path)

    # -- helpers -----------------------------------------------------------
    def _config(self) -> Config:
        config = Config.default()
        config.index.vector_enabled = False
        return config

    def _store_roots(self) -> dict[str, Path]:
        return {
            "alpha": self.root / "alpha",
            "beta": self.root / "beta",
        }

    def _store_for(self, namespace: str | None) -> Store:
        key = self._key_for(namespace)
        store = self._stores.get(key)
        if store is None:
            raise UnsupportedOperationError(f"store {key!r} is not initialised")
        return store

    def _recall_for(self, namespace: str | None) -> Recall:
        key = self._key_for(namespace)
        recall = self._recalls.get(key)
        if recall is None:
            raise UnsupportedOperationError(f"store {key!r} is not initialised")
        return recall

    @staticmethod
    def _key_for(namespace: str | None) -> str:
        if namespace is None:
            return "alpha"
        if namespace in ("alpha", "beta"):
            return namespace
        raise UnsupportedOperationError(f"namespace {namespace!r} is not mapped to a store root")

    def _store_containing(self, name: str) -> Store | None:
        for store in self._stores.values():
            try:
                if store.find(name) is not None:
                    return store
            except Exception:  # noqa: BLE001 - a broken store must not hide the others
                continue
        return None

    def _find_anywhere(self, name: str):
        store = self._store_containing(name)
        if store is None:
            return None
        return store.find(name)

    @staticmethod
    def _render(store, name: str, fallback_abstract: str, tier: str | None) -> str:
        """Render a hit at the requested disclosure tier.

        ``compact``/``full`` go through the peer's own ``store.read`` levels
        (``abstract`` / ``full``) rather than being re-implemented here.
        """
        if tier is None:
            if store is None:
                return fallback_abstract
            record = store.find(name)
            if record is None:
                return fallback_abstract
            parts = [record.abstract.strip()]
            if record.body.strip():
                parts.append(record.body.strip())
            return "\n".join(parts)
        if tier == "compact":
            if store is None:
                return fallback_abstract
            return store.read(name, level="abstract").text
        if tier == "full":
            if store is None:
                return fallback_abstract
            return store.read(name, level="full").text
        raise UnsupportedOperationError(f"tier {tier!r} is not supported")

    def _close_stores(self) -> None:
        self._stores.clear()
        self._recalls.clear()


def _slug(index: int, content: str) -> str:
    """A deterministic peer slug that carries no fixture identity.

    The counter keeps two identical payloads in two records: the peer core
    keys memories by a caller-chosen name and does not collapse duplicates
    on its own, so the adapter must not make it look like it does.
    """
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:10]
    return f"mem-{index:04d}-{digest}"


def _remove_tree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def create(root: Path, options: dict[str, Any]) -> TigerlessAdapter:
    """Factory used by the conformance registry and the worker."""
    return TigerlessAdapter(root)
