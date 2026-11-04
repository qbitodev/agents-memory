"""Data types and the adapter contract for the cross-project memory conformance suite.

Every memory implementation under comparison (this repository included) is
driven through the same small protocol: add a record, search for it, optionally
update or delete it, optionally reopen the backing store. The suite then
asserts the *same* behavioral cases against each implementation, so the
comparison is a measurement instead of a claim.

Adapters live in :mod:`conformance.adapters`; the behavioral cases live in
:mod:`conformance.spec`; the runner lives in :mod:`conformance.runner`; the
project inventory lives in :mod:`conformance.catalog`.

Status semantics (the suite is only meaningful if these are exact):

``unsupported``
    The adapter *declared* that the capability the case needs is absent. The
    case never runs. This is a capability difference, not a quality verdict.
``unavailable``
    The adapter could not run here: missing interpreter, dependency, service or
    binary. Detected at preflight, before any case runs.
``failed``
    The adapter ran and the outcome was wrong: assertion failure, crash,
    timeout, invalid response, or a teardown error after a successful preflight.
``passed``
    The adapter ran and the assertions held.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

Status = Literal["passed", "failed", "unsupported", "unavailable"]

#: Capability names an adapter may advertise. A case that requires a
#: capability an adapter does not implement is reported as ``unsupported``
#: rather than failed — the suite compares like with like.
CAPABILITIES: dict[str, str] = {
    "add": "Store a new memory record and return a stable identifier.",
    "search": "Return ranked records for a free-text query.",
    "delete": "Remove a record by identifier.",
    "update": "Replace the content of an existing record.",
    "persist": "Survive a process/store restart without losing records.",
    "namespace": "Keep records of two isolated namespaces from leaking.",
    "metadata": "Attach structured metadata to a record.",
    "filter": "Restrict search results by a metadata predicate.",
    "dedupe": "Collapse or reject a repeated identical record.",
    "reviewed_update": "Stage edits to trusted records until they are approved.",
    "progressive_disclosure": "Return compact and full views of the same record.",
    "graph": "Expose relations between records.",
    "telemetry": "Record how returned records were used.",
    "redaction": "Strip secret-shaped values before storing them.",
    "markdown_source": "Keep the canonical record as a human-readable Markdown file.",
    "mcp": "Expose the memory surface through an MCP server.",
}


class AdapterUnavailableError(RuntimeError):
    """The adapter cannot run in this environment (missing dependency, service, binary)."""


class UnsupportedOperationError(RuntimeError):
    """The implementation lacks an operation the adapter advertised.

    This is an adapter contract error, not a capability difference: the suite
    reports it as ``failed``. A genuinely missing capability must be omitted
    from :meth:`MemoryAdapter.capabilities` instead.
    """


@dataclass(frozen=True)
class Hit:
    """One retrieval result normalized to a shape every implementation can produce."""

    id: str
    text: str
    score: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CaseResult:
    """Outcome of one behavioral case against one adapter."""

    adapter: str
    case: str
    status: Status
    detail: str = ""
    duration_ms: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == "passed"


@dataclass(frozen=True)
class AdapterResult:
    """Aggregate outcome of the whole suite against one adapter."""

    adapter: str
    project: str
    status: Status
    results: tuple[CaseResult, ...] = ()
    capabilities: frozenset[str] = frozenset()
    detail: str = ""
    module_origin: str = ""
    module_sha256: str = ""
    distribution: str = ""
    engine_binary: str = ""
    engine_binary_sha256: str = ""

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.status == "passed")

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if r.status == "failed")

    @property
    def unsupported(self) -> int:
        return sum(1 for r in self.results if r.status == "unsupported")

    @property
    def unavailable(self) -> int:
        return sum(1 for r in self.results if r.status == "unavailable")

    @property
    def executed(self) -> int:
        """Number of cases that actually ran (passed or failed)."""
        return self.passed + self.failed


@runtime_checkable
class MemoryAdapter(Protocol):
    """The contract every memory implementation must satisfy to join the suite.

    The harness owns the root directory: an adapter is constructed with a
    root it may write into, but it never creates or opens a production or
    default store on its own.
    """

    #: Stable identifier of the implementation, e.g. ``"agent-memory"``.
    name: str
    #: Human-readable project the implementation comes from.
    project: str

    def capabilities(self) -> frozenset[str]:
        """Return the subset of :data:`CAPABILITIES` this implementation supports."""

    def setup(self, *, reset: bool = True) -> None:
        """Prepare the store for one case.

        ``reset=True`` clears any state below the harness-owned root.
        ``reset=False`` reopens the existing state without clearing it.
        """

    def add(
        self,
        content: str,
        *,
        namespace: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Store ``content`` and return its identifier.

        ``namespace`` and ``metadata`` are only meaningful for implementations
        that advertise the matching capability; others raise
        :class:`UnsupportedOperationError`.
        """

    def search(
        self,
        query: str,
        limit: int = 5,
        *,
        namespace: str | None = None,
        metadata_filter: dict[str, Any] | None = None,
        tier: str | None = None,
    ) -> list[Hit]:
        """Return ranked hits for ``query``.

        ``tier`` selects a disclosure level (``"compact"`` or ``"full"``) for
        implementations that advertise ``progressive_disclosure``.
        """

    def delete(self, memory_id: str) -> bool:
        """Delete ``memory_id``; return whether it existed."""

    def update(self, memory_id: str, content: str) -> bool:
        """Replace the content of ``memory_id``; return whether it existed.

        Implementations that gate edits behind an approval step stage the
        change instead of applying it; the staged change becomes visible after
        :meth:`approve_updates`.
        """

    def flush(self) -> None:
        """Make everything written so far visible to search.

        Engines that are immediately consistent may implement this as a no-op;
        engines with a derived index or an external store must use their real
        build/flush path here.
        """

    def pending_updates(self) -> int:
        """Return how many updates are staged and awaiting approval."""

    def approve_updates(self) -> int:
        """Approve every staged update; return how many were applied."""

    def restart(self) -> None:
        """Drop in-process state and reopen the same on-disk store."""

    def canonical_path(self, memory_id: str) -> Path | None:
        """Return the canonical Markdown file backing a record, if there is one."""

    def teardown(self) -> None:
        """Release resources owned by the adapter."""
