"""The inventory of every project in the comparison.

A catalog row is an *identity*, not an execution: it records where a project
lives, what it is, and — when the project could not be executed here — the
exact reason. Only the projects with a registered adapter
(:data:`EXECUTABLE_ADAPTERS`) can produce conformance or retrieval results.

The tiers are:

``executable``
    A real adapter exists and runs against the real implementation.
``not_benchmarked_in_this_tier``
    The project is fully reviewed in source but has no executable adapter in
    this tier. The reason says what the blocker actually is (an external
    service, a provider key, a model download) — not that the project is
    broken.
``runtime_unavailable``
    The project *has* an adapter but its runtime is missing here (no
    interpreter, no binary, no service).
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: Adapter names that are registered for execution in this tier.
EXECUTABLE_ADAPTERS: tuple[str, ...] = (
    "agent-memory",
    "tigerless-agent-memory",
    "semantica",
    "xerj",
)


@dataclass(frozen=True)
class CatalogEntry:
    """One project in the comparison."""

    key: str
    name: str
    repo: str | None
    url: str
    revision: str
    language: str
    license: str
    tier: str
    reason: str = ""
    adapter: str | None = None
    notes: str = ""
    source_paths: tuple[str, ...] = field(default_factory=tuple)

    @property
    def executable(self) -> bool:
        return self.tier == "executable"


#: Every project under comparison, ours first.
CATALOG: tuple[CatalogEntry, ...] = (
    CatalogEntry(
        key="agent-memory",
        name="agents-memory (this repository)",
        repo=None,
        url="https://github.com/qbitodev/agents-memory",
        revision="d8f087e614a9cbc11bde98e60428bc5936236988",
        language="Python",
        license="MIT",
        tier="executable",
        adapter="agent-memory",
        notes=(
            "Markdown is canonical, SQLite (FTS5 + vector + entity graph) is a rebuildable "
            "index; hybrid retrieval fused with RRF; project/global scopes; trust and "
            "quarantine; reviewed corrections; TTL; progressive disclosure l0/l1/l2; "
            "temporal links; MCP server; snapshots."
        ),
        source_paths=(
            "src/agent_memory/engine.py",
            "src/agent_memory/store.py",
            "src/agent_memory/disclosure.py",
        ),
    ),
    CatalogEntry(
        key="tigerless-agent-memory",
        name="agent-memory (Tigerless)",
        repo="agent-memory",
        url="https://github.com/tigerless-labs/agent-memory",
        revision="75531cddfd22e22fa74a426d1803b47c2ce789e2",
        language="Python",
        license="MIT",
        tier="executable",
        adapter="tigerless-agent-memory",
        notes=(
            "Zero-dependency Python core with a Markdown truth store, a SQLite search "
            "projection, BM25 lexical recall with optional dense fusion, validity "
            "intervals, abstract/outline/full disclosure levels and sleep-time "
            "consolidation. Its distribution also imports as `agent_memory`, so it "
            "must run in a separate interpreter. Its namespace isolation in this "
            "suite is *physical store isolation* (two separately initialised store "
            "roots), not a built-in tenancy feature."
        ),
        source_paths=("packages/core/src/agent_memory/core/store.py",),
    ),
    CatalogEntry(
        key="semantica",
        name="Semantica",
        repo="semantica",
        url="https://github.com/semantica-agi/semantica",
        revision="d2a27daa1c2e91366d648b5d8a820bdbd4e61816",
        language="Python",
        license="MIT",
        tier="executable",
        adapter="semantica",
        notes=(
            "Graph-native context infrastructure: causal/temporal graphs, provenance "
            "and trust tiers, erasure receipts. The benchmarked `AgentMemory` mode is "
            "the in-memory short-term store with a native keyword fallback; its "
            "vector and graph backends stay unconfigured on purpose."
        ),
        source_paths=("semantica/context/agent_memory.py",),
    ),
    CatalogEntry(
        key="xerj",
        name="Xerj",
        repo="xerj",
        url="https://github.com/xerj-org/xerj",
        revision="b220fc3054556f9e014d5fabfd1c01525b2b7952",
        language="Rust",
        license="Apache-2.0",
        tier="executable",
        adapter="xerj",
        notes=(
            "Native Rust search engine with an Elasticsearch-compatible REST surface "
            "and an agent-memory API (`/_memory/{namespace}`) over BM25 recall, "
            "opt-in server-side semantic recall and opt-in RRF/linear hybrid fusion."
        ),
        source_paths=("engine/crates/xerj-api/src/memory_api.rs",),
    ),
    CatalogEntry(
        key="memsearch",
        name="Memsearch",
        repo="memsearch",
        url="https://github.com/zilliztech/memsearch",
        revision="65d8b220d4265f70441785aa22203f0e85ea3ec6",
        language="Python",
        license="MIT",
        tier="not_benchmarked_in_this_tier",
        reason=(
            "Retrieval quality depends on an embedding model and an optional "
            "cross-encoder reranker that must be downloaded; the local run would "
            "measure model availability rather than the engine."
        ),
        source_paths=(),
    ),
    CatalogEntry(
        key="memu",
        name="memU",
        repo="memU",
        url="https://github.com/NevaMind-AI/memU",
        revision="29ff9d6c8cde85d5c5866b7a450a41824180eb87",
        language="Python",
        license="Apache-2.0",
        tier="not_benchmarked_in_this_tier",
        reason=(
            "The core is embedding-only: without a provider or a downloaded model "
            "there is no retrieval to compare, and the shipped fake-provider tests "
            "would measure the fixture rather than the engine."
        ),
        source_paths=(),
    ),
    CatalogEntry(
        key="cognee",
        name="Cognee",
        repo="cognee",
        url="https://github.com/topoteretes/cognee",
        revision="525b1d1179c550cd5b5661bcbf8f00f57a676928",
        language="Python",
        license="Apache-2.0",
        tier="not_benchmarked_in_this_tier",
        reason=(
            "The cognify pipeline needs its graph/vector storage stack and, for the "
            "documented quality path, LLM extraction with provider credentials; "
            "neither is available in a credential-free local run."
        ),
        source_paths=(),
    ),
    CatalogEntry(
        key="mirofish",
        name="MiroFish",
        repo="MiroFish",
        url="https://github.com/666ghj/MiroFish",
        revision="7657031ac01184afe2cb220f5ee3545573b5e843",
        language="Python",
        license="AGPL-3.0",
        tier="not_benchmarked_in_this_tier",
        reason=(
            "It is a simulation application whose memory backend is Zep Cloud; "
            "without a Zep account there is no local memory engine to exercise."
        ),
        source_paths=(),
    ),
    CatalogEntry(
        key="supermemory",
        name="Supermemory",
        repo="supermemory",
        url="https://github.com/supermemoryai/supermemory",
        revision="16ed414e0e0c61c946b7687ec813b2064fe75dd4",
        language="TypeScript",
        license="MIT",
        tier="not_benchmarked_in_this_tier",
        reason=(
            "This clone carries the middleware, MCP and SDK surfaces plus the memory "
            "graph/version schemas, but the memory engine itself lives in an "
            "external service that is not part of the clone."
        ),
        source_paths=(),
    ),
    CatalogEntry(
        key="everos",
        name="EverOS",
        repo="EverOS",
        url="https://github.com/EverMind-AI/EverOS",
        revision="962c63eeaae5093b495a4763c161f8b046d41bc2",
        language="Python",
        license="Apache-2.0",
        tier="not_benchmarked_in_this_tier",
        reason=(
            "Its evolution and extraction paths are driven by an LLM provider; the "
            "shipped fake-LLM tests would measure the fixture, not the engine."
        ),
        source_paths=(),
    ),
    CatalogEntry(
        key="honcho",
        name="Honcho",
        repo="honcho",
        url="https://github.com/plastic-labs/honcho",
        revision="12fd092213b6e09ee1ce6013e9cefe611b27bb14",
        language="Python",
        license="AGPL-3.0",
        tier="not_benchmarked_in_this_tier",
        reason=(
            "The observer/observed model, derived representations and dialectic "
            "retrieval require the PostgreSQL + Redis stack and provider access; "
            "none of that is provisioned for a credential-free local run."
        ),
        source_paths=(),
    ),
    CatalogEntry(
        key="memori",
        name="Memori",
        repo="Memori",
        url="https://github.com/MemoriLabs/Memori",
        revision="574b1ea3e876f100ef82c37817d603eb7e258e59",
        language="Python + Rust",
        license="Apache-2.0",
        tier="not_benchmarked_in_this_tier",
        reason=(
            "Its retrieval path needs the provider-interception stack and the "
            "embedding provider; the LoCoMo evaluation additionally needs model "
            "access and a dataset that is not present in the clone."
        ),
        source_paths=(),
    ),
)


def by_key(key: str) -> CatalogEntry | None:
    """Return the catalog entry for ``key``."""
    for entry in CATALOG:
        if entry.key == key:
            return entry
    return None


def executable_entries() -> list[CatalogEntry]:
    """Return the catalog entries that have a registered adapter."""
    return [entry for entry in CATALOG if entry.executable]
