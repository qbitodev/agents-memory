"""Conformance adapter for Agent Memory (this repository).

The adapter drives the public :class:`agent_memory.engine.MemoryEngine` API
against a disposable scope pair, so the conformance suite measures exactly
what users of this project get.

Two deliberate choices:

* the harness owns the root directory — the adapter never creates or opens a
  production or default store;
* embeddings are disabled (:class:`agent_memory.config.EmbeddingConfig` with
  ``enabled=False``), which is the deterministic no-download mode. Entity
  extraction, link expansion and RRF fusion stay exactly as they are, so the
  measured behaviour is ``native-no-vectors``, not "the native engine".

``add`` mirrors the shipped ``memory add`` / ``memory_add`` path: an eligible
exact duplicate in the same scope is reused instead of written twice
(``MemoryEngine.find_duplicate``), which is what the ``dedupe`` capability
advertises. ``allow_duplicate`` exists in the CLI but is never used here, so
the suite sees the default user-visible behaviour.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_memory.config import EmbeddingConfig, MemoryConfig
from agent_memory.disclosure import project_record
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord, SearchResult

from ..protocol import Hit, UnsupportedOperationError

#: Namespace names used by the conformance cases mapped onto this project's
#: physically isolated scopes. ``project`` and ``global`` are separate stores
#: with separate canonical trees and separate derived indexes.
_NAMESPACE_SCOPES = {"alpha": "project", "beta": "global"}

#: The module this adapter drives.
PEER_MODULE = "agent_memory"
#: The installed distribution that provides it.
PEER_DISTRIBUTION = "agent-memory"
#: This repository is the engine under test, not a peer clone.
PEER_REPO_SUBDIR = ""
#: The adapter must resolve this repository's own source.
EXPECT_LOCAL_SOURCE = True

#: The label this adapter's measurements carry.
MODE = "native-no-vectors"


class AgentMemoryAdapter:
    """Drive Agent Memory through the conformance protocol."""

    name = "agent-memory"
    project = "agents-memory (this repository)"

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._engine: MemoryEngine | None = None
        self._pending: list[str] = []
        self._project_dir = self.root / "project" / ".agent-memory"
        self._global_dir = self.root / "global" / ".agent-memory"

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
                "metadata",
                "filter",
                "dedupe",
                "reviewed_update",
                "redaction",
                "markdown_source",
                "progressive_disclosure",
            }
        )

    @property
    def mode(self) -> str:
        return MODE

    def setup(self, *, reset: bool = True) -> None:
        """Start from an empty project scope and an empty global scope."""
        self._close_engine()
        self._pending.clear()
        if reset:
            for path in (self._project_dir, self._global_dir):
                _remove_tree(path)
        self._engine = self._open_engine()

    def teardown(self) -> None:
        self._close_engine()

    def restart(self) -> None:
        """Close the engine and reopen the same on-disk scopes."""
        self._close_engine()
        self._engine = self._open_engine()

    def flush(self) -> None:
        """Rebuild the derived index from the canonical Markdown."""
        engine = self._engine_or_raise()
        engine.sync()

    # -- operations --------------------------------------------------------
    def add(
        self,
        content: str,
        *,
        namespace: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        engine = self._engine_or_raise()
        scope = self._scope_for(namespace)
        duplicate = engine.find_duplicate(content, type="semantic", scope=scope)
        if duplicate is not None:
            return duplicate.id
        record = engine.add(content, scope=scope, metadata=dict(metadata or {}))
        return record.id

    def search(
        self,
        query: str,
        limit: int = 5,
        *,
        namespace: str | None = None,
        metadata_filter: dict[str, Any] | None = None,
        tier: str | None = None,
    ) -> list[Hit]:
        engine = self._engine_or_raise()
        scope = self._scope_for(namespace)
        filters = None
        if metadata_filter:
            filters = {f"metadata.{key}": {"eq": value} for key, value in metadata_filter.items()}
        results: list[SearchResult] = engine.search(
            query, scope=scope, limit=limit, filters=filters
        )
        return [
            Hit(
                id=result.record.id,
                text=self._render(result.record, tier),
                score=result.score,
                metadata=dict(result.record.metadata),
            )
            for result in results
        ]

    def delete(self, memory_id: str) -> bool:
        engine = self._engine_or_raise()
        return bool(engine.forget(memory_id))

    def update(self, memory_id: str, content: str) -> bool:
        engine = self._engine_or_raise()
        outcome = engine.correct(memory_id, content=content, mode="amend")
        if not outcome.get("ok"):
            error = str(outcome.get("error") or "update rejected")
            if error in ("not_found", "target_not_found"):
                return False
            raise UnsupportedOperationError(f"update rejected: {error}")
        if outcome.get("pending"):
            self._pending.append(memory_id)
        return True

    def pending_updates(self) -> int:
        """Return how many amendments are waiting for review approval."""
        return len(self._pending)

    def approve_updates(self) -> int:
        """Approve every staged amendment; return how many were applied.

        A failed approval raises: the staged state stays pending so the case
        fails loudly instead of silently losing the edit.
        """
        engine = self._engine_or_raise()
        approved = 0
        for memory_id in list(self._pending):
            outcome = engine.review(action="approve", memory_id=memory_id)
            if not outcome.get("ok"):
                raise UnsupportedOperationError(
                    f"approval failed for {memory_id}: {outcome.get('error') or outcome}"
                )
            approved += 1
            self._pending.remove(memory_id)
        return approved

    def canonical_path(self, memory_id: str) -> Path | None:
        """Return the canonical Markdown file that backs ``memory_id``."""
        engine = self._engine_or_raise()
        for store in engine.active_stores():
            record = store.get_record(memory_id)
            if record is None:
                continue
            rel = record.rel_path or store.target_rel_path(record)
            return store.scope_dir / rel
        return None

    # -- helpers -----------------------------------------------------------
    def _open_engine(self) -> MemoryEngine:
        config = MemoryConfig(
            global_dir=self._global_dir,
            project_dir=self._project_dir,
            project_name="conformance",
            embedding=EmbeddingConfig(enabled=False),
        )
        return MemoryEngine(cwd=self.root, config=config)

    def _close_engine(self) -> None:
        engine = self._engine
        self._engine = None
        if engine is None:
            return
        for store in engine.active_stores():
            try:
                store.close()
            except Exception:  # noqa: BLE001 - closing must never break the suite
                pass

    def _engine_or_raise(self) -> MemoryEngine:
        if self._engine is None:
            self._engine = self._open_engine()
        return self._engine

    @staticmethod
    def _scope_for(namespace: str | None) -> str:
        if namespace is None:
            return "project"
        try:
            return _NAMESPACE_SCOPES[namespace]
        except KeyError:
            raise UnsupportedOperationError(
                f"namespace {namespace!r} is not mapped to a scope"
            ) from None

    @staticmethod
    def _render(record: MemoryRecord, tier: str | None) -> str:
        """Render a record at the requested disclosure tier.

        ``compact`` and ``full`` go through the production disclosure
        projection (``l0`` and ``l2``) instead of re-implementing it here.
        """
        if tier is None:
            return record.content
        if tier == "compact":
            return str(project_record(record, "l0").get("abstract") or "")
        if tier == "full":
            return str(project_record(record, "l2").get("content") or "")
        raise UnsupportedOperationError(f"tier {tier!r} is not supported")


def _remove_tree(path: Path) -> None:
    """Remove a harness-owned directory tree if it exists."""
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def create(root: Path, options: dict[str, Any]) -> AgentMemoryAdapter:
    """Factory used by the conformance registry and the worker."""
    return AgentMemoryAdapter(root)
