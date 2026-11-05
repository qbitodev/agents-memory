"""Conformance adapter for Semantica's ``AgentMemory``.

This module is imported *inside the peer interpreter*, through Semantica's own
package initialisation (``from semantica.context.agent_memory import
AgentMemory``) — the dotted import still runs the parent package's
initialisation, and no importlib file-loading shortcut is used.

The benchmarked mode is the default short-term store: ``vector_store=None``
and ``knowledge_graph=None``. That mode has a native keyword fallback, so
retrieval works offline. It is **not** durable: ``save``/``load`` and the
Markdown export are explicit operations, so persistence, canonical Markdown
and progressive disclosure are reported as unsupported for this engine rather
than faked.

The peer's metadata filter only implements ``type`` and date bounds
(``_matches_filters``), so arbitrary metadata equality filtering is not
advertised either — attaching metadata is.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from semantica.context.agent_memory import AgentMemory

from ..protocol import Hit, UnsupportedOperationError

#: The peer module this adapter drives.
PEER_MODULE = "semantica"
#: The installed distribution that provides it.
PEER_DISTRIBUTION = "semantica"
#: Path (relative to the repositories root) the distribution must come from.
PEER_REPO_SUBDIR = "semantica"
#: The peer is a separate project: it must not import this repository's source.
EXPECT_LOCAL_SOURCE = False

#: The label this adapter's measurements carry.
MODE = "semantica-in-memory-keyword"


class SemanticaAdapter:
    """Drive Semantica's AgentMemory through the conformance protocol."""

    name = "semantica"
    project = "Semantica"

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._memory: AgentMemory | None = None

    # -- lifecycle ---------------------------------------------------------
    def capabilities(self) -> frozenset[str]:
        return frozenset(
            {
                "add",
                "search",
                "delete",
                "update",
                "metadata",
            }
        )

    @property
    def mode(self) -> str:
        return MODE

    def setup(self, *, reset: bool = True) -> None:
        """Create a fresh in-memory store."""
        self._memory = AgentMemory(vector_store=None, knowledge_graph=None)

    def teardown(self) -> None:
        self._memory = None

    def restart(self) -> None:
        """The in-memory mode has no on-disk state to reopen."""
        raise UnsupportedOperationError("the in-memory Semantica mode has no persistent store")

    def flush(self) -> None:
        """The in-memory mode is immediately visible to search."""

    # -- operations --------------------------------------------------------
    def add(
        self,
        content: str,
        *,
        namespace: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        if namespace is not None:
            raise UnsupportedOperationError("the peer store has no namespace concept")
        memory = self._memory_or_raise()
        memory_id = memory.store(content, metadata=dict(metadata or {}))
        if not memory_id:
            raise UnsupportedOperationError("store() returned an empty memory id")
        return str(memory_id)

    def search(
        self,
        query: str,
        limit: int = 5,
        *,
        namespace: str | None = None,
        metadata_filter: dict[str, Any] | None = None,
        tier: str | None = None,
    ) -> list[Hit]:
        if namespace is not None:
            raise UnsupportedOperationError("the peer store has no namespace concept")
        if metadata_filter:
            raise UnsupportedOperationError(
                "the peer's metadata filter only implements type and date bounds"
            )
        if tier is not None:
            raise UnsupportedOperationError("the peer store exposes no disclosure tiers")
        memory = self._memory_or_raise()
        results = memory.retrieve(query, max_results=limit)
        hits: list[Hit] = []
        for item in results or []:
            hits.append(
                Hit(
                    id=str(item.get("memory_id")),
                    text=str(item.get("content") or ""),
                    score=_as_float(item.get("score")),
                    metadata=dict(item.get("metadata") or {}),
                )
            )
        return hits

    def delete(self, memory_id: str) -> bool:
        memory = self._memory_or_raise()
        return bool(memory.delete(memory_id))

    def update(self, memory_id: str, content: str) -> bool:
        memory = self._memory_or_raise()
        return bool(memory.update(memory_id, content=content))

    def pending_updates(self) -> int:
        """The peer store applies updates immediately; there is no review gate."""
        return 0

    def approve_updates(self) -> int:
        """The peer store applies updates immediately; there is nothing to approve."""
        return 0

    def canonical_path(self, memory_id: str) -> Path | None:
        """The in-memory mode keeps no canonical Markdown file."""
        return None

    # -- helpers -----------------------------------------------------------
    def _memory_or_raise(self) -> AgentMemory:
        if self._memory is None:
            self._memory = AgentMemory(vector_store=None, knowledge_graph=None)
        return self._memory


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def create(root: Path, options: dict[str, Any]) -> SemanticaAdapter:
    """Factory used by the conformance registry and the worker."""
    return SemanticaAdapter(root)
