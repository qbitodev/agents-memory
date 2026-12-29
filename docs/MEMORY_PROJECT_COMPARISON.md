# Memory project comparison

A source-backed review of the eleven memory projects cloned under
one local directory (`$REPOS` in Section 7.5), compared against this repository
(`agents-memory`), plus the results of one shared behavioural suite and one
shared retrieval benchmark that were executed locally against the engines
that could be run without credentials or model downloads.

Everything in this document is either **read from source** (with a file and
line citation) or **measured** (with a command and a report). Nothing is
inferred from a README claim alone.

---

## 1. Method and vocabulary

### 1.1 What was done

| Step | What it produced |
|---|---|
| Source review of all eleven clones | Section 4: per-project features, test methodology, architecture, transferable techniques |
| One shared behavioural contract (`conformance/`) | Section 5: the case list, the capability vocabulary, the status rules |
| One shared retrieval corpus (`benchmarks/fixtures/memory_comparison.json`) | Section 6: metrics, per-query outputs, timings |
| One local execution tier | Section 7: which engines ran, which did not, and why |

The executable tooling lives in [`conformance/`](../conformance/) and is a
**development tool**: it is not part of the production wheel and it does not
change any behaviour of the memory engine. The corpus lives in
[`benchmarks/fixtures/`](../benchmarks/fixtures/) and the measured results in
[`benchmarks/results/`](../benchmarks/results/).

### 1.2 Evidence vocabulary

Every feature claim carries one of four states:

| State | Meaning |
|---|---|
| `implemented locally` | The code exists in this clone and does the work itself. |
| `client wrapper for an external engine` | The clone ships a surface (middleware, SDK, MCP server, CLI) but the engine it talks to lives outside the clone. |
| `documentation claim` | Stated in the project's own docs; not backed by code that was read. |
| `not measured` | Not exercised in this tier. |

A feature name is never treated as a compliance guarantee. "Has trust tiers"
does not mean "is trustworthy"; "offline" does not mean "no provider needed";
"encrypted" does not mean "audited".

### 1.3 Two things this comparison deliberately does not claim

* **No overall winner score.** Coverage, retrieval quality, safety policy and
  availability are separate axes. A project that abstains from answering is
  not worse than one that answers, and a project that answers is not better
  than one that abstains.
* **No claim about untested paths.** LLM extraction, multimodal memory,
  theory-of-mind modelling and cloud-scale serving are *not measured* by the
  shared store tests. Where a project's headline feature lives in one of those
  areas, the feature matrix says `not measured` and the shortlist says so too.

---

## 2. The eleven projects at a glance

Peer revisions are the pins recorded in
[`conformance/catalog.py`](../conformance/catalog.py), re-cloned for this run on
2026-12-29. This repository's row is the commit the run actually measured; the
catalog carries its own pin for catalog rows. The per-project source reviews in
Section 4 cite the same peer revisions; Section 7 reports what was executed.

| Project | Repository | Revision | Runtime | License | Executed here |
|---|---|---|---|---|---|
| MiroFish | [666ghj/MiroFish](https://github.com/666ghj/MiroFish) | `7657031` | Python ≥3.11 + Node ≥18 | AGPL-3.0 | no — Zep Cloud backend |
| cognee | [topoteretes/cognee](https://github.com/topoteretes/cognee) | `525b1d1` | Python ≥3.10,<3.15 | Apache-2.0 | no — LLM extraction path |
| supermemory | [supermemoryai/supermemory](https://github.com/supermemoryai/supermemory) | `16ed414` | Node ≥20, Bun 1.3.6; Python ≥3.10 SDKs | MIT | no — external core |
| xerj | [xerj-org/xerj](https://github.com/xerj-org/xerj) | `b220fc3` | Rust 2021, 18 crates | Apache-2.0 | **yes** |
| Memori | [MemoriLabs/Memori](https://github.com/MemoriLabs/Memori) | `574b1ea` | Python ≥3.10 + Rust 2024 | Apache-2.0 | no — provider/embedding stack |
| memU | [NevaMind-AI/memU](https://github.com/NevaMind-AI/memU) | `29ff9d6` | Python ≥3.11 | Apache-2.0 | no — embedding-only core |
| semantica | [semantica-agi/semantica](https://github.com/semantica-agi/semantica) | `d2a27da` | Python 3.11–3.13 | MIT | **yes** |
| EverOS | [EverMind-AI/EverOS](https://github.com/EverMind-AI/EverOS) | `962c63e` | Python ≥3.12 | Apache-2.0 | no — LLM-driven evolution |
| honcho | [plastic-labs/honcho](https://github.com/plastic-labs/honcho) | `12fd092` | Python ≥3.13 | AGPL-3.0 | no — PostgreSQL + Redis + providers |
| agent-memory (Tigerless) | [tigerless-labs/agent-memory](https://github.com/tigerless-labs/agent-memory) | `75531cd` | Python ≥3.12, `packages/core` has no runtime dependencies | MIT | **yes** |
| memsearch | [zilliztech/memsearch](https://github.com/zilliztech/memsearch) | `65d8b22` | Python ≥3.10, Node ≥22 plugins | MIT | no — embedding model required |
| **agents-memory (this repo)** | [qbitodev/agents-memory](https://github.com/qbitodev/agents-memory) | `dbbb6b5` | Python ≥3.11 | MIT | **yes** |

> The Tigerless project is called `agent-memory` and installs as
> `agent-memory-core`; its Python package is also called `agent_memory`, the
> same name as this repository's package. The two must never share an import
> path — the conformance harness runs each in its own interpreter for exactly
> that reason.

---

## 3. What this repository already does

So the comparison is about gaps and about technique transfer, not about
re-implementing what is already here. This repository already provides
([`AGENTS.md`](../AGENTS.md), [`engine.py`](../src/agent_memory/engine.py),
[`config.py`](../src/agent_memory/config.py), [`disclosure.py`](../src/agent_memory/disclosure.py)):

* Markdown as canonical truth with a rebuildable SQLite index (FTS5 +
  `sqlite-vec` + entity graph);
* hybrid retrieval — FTS + entity recall + vector + one link hop — fused with
  RRF, project-scope boost, deterministic rerank and composable filters;
* physically separated project and global scopes;
* trust levels, ingress quarantine and secret redaction;
* reviewed corrections — amendments stage as pending proposals and only become
  active after an explicit approval;
* TTL / expiry, supersession and soft archival;
* progressive disclosure at `l0`/`l1`/`l2`
  ([`disclosure.project_record`](../src/agent_memory/disclosure.py));
* temporal links and derived graph edges;
* an MCP stdio server, a CLI, and snapshots.

The comparison therefore asks: *what do the peers do that this repository does
not, and which of those gaps are worth closing?*

---

## 4. Project reviews

### 4.1 MiroFish — a simulation application, not a memory engine

**Repository**: <https://github.com/666ghj/MiroFish> @ `7657031ac01184afe2cb220f5ee3545573b5e843`
**Runtime**: Python ≥3.11 (`backend/pyproject.toml`) + Node ≥18.
**Local requirements**: `ZEP_API_KEY`, `OPENAI_API_KEY`; local SQLite traces.

* `client wrapper for an external engine` — the memory backend is Zep Cloud.
  [`backend/app/utils/zep.py`](https://github.com/666ghj/MiroFish/blob/7657031ac01184afe2cb220f5ee3545573b5e843/backend/app/utils/zep.py)
  hardcodes `https://api.getzep.com/api/v2` and raises
  `ValueError("ZEP_API_URL is unsupported; unset it to use Zep Cloud")` when a
  self-hosted endpoint is configured.
* `implemented locally` — the action-to-memory pipeline: OASIS agents step
  against a local SQLite simulation database
  (`SELECT rowid, user_id, action, info FROM trace`), the driver streams
  actions into `actions.jsonl`
  ([`backend/scripts/run_parallel_simulation.py`](https://github.com/666ghj/MiroFish/blob/7657031ac01184afe2cb220f5ee3545573b5e843/backend/scripts/run_parallel_simulation.py)),
  and `ZepGraphMemoryUpdater` batches 20 activities per episode into
  `client.graph.add`.
* `implemented locally` — ReACT reporting:
  [`backend/app/services/report_agent.py`](https://github.com/666ghj/MiroFish/blob/7657031ac01184afe2cb220f5ee3545573b5e843/backend/app/services/report_agent.py)
  runs a multi-iteration tool-dispatch loop with a minimum tool-call count.
* `implemented locally` — concurrency and shutdown are tested explicitly:
  `backend/tests/test_zep_simulation_barrier.py` asserts the ingestion
  barrier, the worker-thread lifecycle and the shutdown ordering.

**Test methodology**: pytest under `backend/tests/` (18 files) plus two
`unittest` files at the repository root. The configured command is
`pytest` with `pytest-asyncio`; there is no CI workflow that runs the Python
suite (the only workflows are `docker-image.yml` and `update-star-history.yml`),
so the suite is *configured*, not *observed passing*.

**Against ours**: MiroFish is a consumer of a hosted memory service, not a
comparable store. Its interesting content is the simulation harness, which has
no counterpart here.

**Transferable**: (1) an explicit ingestion *barrier* between "activity
produced" and "activity ingested", so a slow graph backend cannot silently
drop events; (2) batching activities into natural-language episodes before
they reach the store.

---

### 4.2 cognee — tri-store graph construction with ontology grounding

**Repository**: <https://github.com/topoteretes/cognee> @ `525b1d1179c550cd5b5661bcbf8f00f57a676928`
**Runtime**: Python ≥3.10,<3.15.
**Local requirements**: none for the default embedded path (SQLite + LanceDB +
Ladybug); `LLM_API_KEY` for the cognify path.

* `implemented locally` — three embedded stores: SQLite (relational metadata,
  SQLAlchemy + aiosqlite), LanceDB (vectors) and Ladybug, the embedded graph
  engine formerly known as Kùzu.
* `implemented locally` — the cognify pipeline
  ([`cognee/api/v1/cognify/cognify.py`](https://github.com/topoteretes/cognee/blob/525b1d1179c550cd5b5661bcbf8f00f57a676928/cognee/api/v1/cognify/cognify.py))
  runs in two stages: *early indexing* embeds chunks so search answers
  immediately, then *cognify* extracts entities, relationships and summaries
  with an LLM and persists graph nodes, edges and provenance.
* `implemented locally` — hybrid retrieval with **adaptive RRF**:
  `rrf_k = max(30, min(60, 20 + 2 * chunks_top_k))`, then the fused score is
  multiplied by an importance factor, a truth-subspace factor and a personal
  preference factor.
* `implemented locally` — ontology grounding via RDFLib, with optional OWL 2 RL
  deductive closure (`owlrl`). `ontology_mode="strict"` keeps a node when its
  type matches a class **or** its name matches an individual, and drops
  ungrounded nodes and their edges.

**Test methodology**: four documented tiers — `tests/unit/` (mocked, no keys),
`tests/integration/` (real embedded LanceDB + Ladybug, most guarded by
`has_llm_api_key()`), `tests/e2e/` (real services, e.g. `TEST_NEO4J_URL`,
`TEST_PGVECTOR_URL`), `tests/api/` and `tests/cli_tests/`. Configured
commands include
`uv run --no-sync python -m pytest cognee/tests/unit/ --splits 3 --group 1 --splitting-algorithm least_duration --timeout=300`
and `uv run pytest cognee/tests/test_search_db.py -v`. The project's own
README notes that a bare `uv run pytest` aborts at collection because `unit/`
and `integration/` share module names — a *configured* fact, not an observed
failure here.

**Against ours**: cognee stores canonical state across three binary formats
and needs ~45 core dependencies including binary wheels; this repository keeps
one canonical Markdown tree plus one rebuildable SQLite file. cognee has no
trust/quarantine gate on ingestion and no progressive disclosure tiers.

**Transferable**: (1) **adaptive RRF k** derived from the requested result
count instead of a fixed constant; (2) **seed-filtered subgraph projection** —
project only the bounded neighbourhood of the vector-scoring seeds instead of
materialising the whole graph; (3) **session QA watermarks** that advance only
after the downstream graph write succeeded, so background consolidation cannot
duplicate or lose conversational data.

---

### 4.3 supermemory — surfaces without the engine

**Repository**: <https://github.com/supermemoryai/supermemory> @ `16ed414e0e0c61c946b7687ec813b2064fe75dd4`
**Runtime**: Node ≥20, Bun 1.3.6; Python ≥3.10 for the Python SDKs.
**Local requirements**: `SUPERMEMORY_API_KEY`, network access.

* `client wrapper for an external engine` — this clone has **no local
  persistence engine**: no database schema, no migrations, no vector or graph
  storage. `drizzle-orm`/`postgres` appear in the root `package.json` but are
  referenced by nothing. The project's own self-hosting documentation states
  that the downloadable self-hosted server binary is built from a separate,
  non-public codebase.
* `implemented locally` — the *surfaces*: `@supermemory/tools` middleware
  intercepting the Vercel AI SDK (`LanguageModel` proxy over `doGenerate` /
  `doStream`), OpenAI (`chat.completions.create`),
  Mastra, VoltAgent and the Microsoft Agent Framework; an MCP server on
  Cloudflare Workers/Hono; Python SDKs; a React memory-graph visualiser.
* `implemented locally` — Zod validation schemas for the remote API, including
  the memory graph and version schemas.

**Test methodology**: 14 test files in `packages/tools`, 13 in
`packages/memory-graph`, 4 unit test files in `apps/mcp`, 4 each in the two
Python SDK packages, 2 in `packages/validation`. The middleware tests mock the
upstream SDK; they test interception, not storage.

**Against ours**: supermemory's *product shape* (a hosted memory service with
an agent-facing middleware and MCP surface) is different from ours (a local
library you install into the agent's environment). Its middleware-injection
point is the part worth studying.

**Transferable**: (1) intercepting the model call itself so that recall and
persistence happen at the provider boundary rather than in a separate
"remember" step — the same hook point this repository already uses through
MCP, but one layer lower.

---

### 4.4 xerj — a native engine with an agent-memory REST surface

**Repository**: <https://github.com/xerj-org/xerj> @ `b220fc3054556f9e014d5fabfd1c01525b2b7952`
**Runtime**: Rust 2021, 18 crates; CI pins toolchain 1.97.1.
**Local requirements**: none — no external database, no model download.

* `implemented locally` — a namespaced agent-memory API
  (`engine/crates/xerj-api/src/memory_api.rs`): `POST /_memory/{namespace}`
  with `{text, metadata?, id?, dedup?}` returns `{id, created}`;
  `POST /_memory/{namespace}/_recall` with `{query, k, semantic?, hybrid?,
  fusion?, filter?, recency_weight?, graph?}` returns `{hits: [{id, text,
  score, metadata}]}`; `DELETE /_memory/{namespace}/{id}` returns
  `{forgotten}`.
* `implemented locally` — **fusion in the engine**: BM25 and server-side
  semantic recall are fused with RRF (`k=60`) or a min-max linear sum;
  `"learned"` is explicitly rejected with a 400 rather than silently
  substituted.
* `implemented locally` — **dedup probes**: an opt-in nearest-neighbour probe
  before indexing; when the cosine score meets `dedup_threshold` (default
  0.95) the write is skipped and the existing entry is returned with
  `created:false, deduplicated:true`.
* `implemented locally` — **bi-temporal graph edges** with deterministic
  `edge_id`s, and a separate edges index so a caller granted notes access
  cannot read the link graph.

**Test methodology**: Rust unit tests inside the crates, ~99 integration test
binaries under `crates/*/tests/`, and >1,300 Elasticsearch-compatibility YAML
cases in `tests/es-compat-yaml/`. Configured commands are `cargo test`
(~2 min) and the `es-yaml-runner` (~2.5 min);
`recipes/run_all.sh` is the smoke path: it builds a throwaway instance on
isolated loopback ports (`rest_port`, `grpc_port`, `es_compat_port`) and runs
every recipe against it.

**Against ours**: xerj stores documents in a search index rather than in
Markdown, so it has no canonical human-readable record and no disclosure
levels. Its recall is BM25-first with an opt-in semantic leg; this
repository's recall is FTS + entity + vector fused with RRF.

**Transferable**: (1) **rejecting an unimplemented fusion strategy with an
explicit error** instead of silently falling back — the same honesty this
repository applies to unknown disclosure tiers; (2) **opt-in semantic dedup
with a similarity threshold**, applied as a probe before the write rather than
as a post-hoc merge.

---

### 4.5 Memori — provider interception with adaptive lexical/dense weighting

**Repository**: <https://github.com/MemoriLabs/Memori> @ `574b1ea3e876f100ef82c37817d603eb7e258e59`
**Runtime**: Python ≥3.10 (CI: 3.10–3.14) + Rust 2024 (`rust-version = 1.86`).
**Local requirements**: an LLM provider for interception and extraction; the
LoCoMo evaluation additionally needs a dataset that is not in the clone.

* `implemented locally` — **provider interception** by wrapping the client
  methods of Anthropic (`messages.create`), OpenAI
  (`chat.completions.create`), Google GenAI, xAI, Pydantic AI, LiteLLM and
  LangChain. A pre-invocation hook injects recalled facts into the messages
  array or system prompt; a post-invocation hook records the turn and starts
  background fact extraction.
* `implemented locally` — **adaptive lexical/dense weighting**, verified in
  [`core/src/search/lexical.rs`](https://github.com/MemoriLabs/Memori/blob/574b1ea3e876f100ef82c37817d603eb7e258e59/core/src/search/lexical.rs):
  ```rust
  pub fn dense_lexical_weights(q_token_count: usize) -> (f32, f32) {
      let (base_lex, short_lex) = get_lex_weights();
      let w_lex = if q_token_count <= 2 { short_lex } else { base_lex };
      (1.0 - w_lex, w_lex)
  }
  ```
  with `MEMORI_RECALL_LEX_WEIGHT` default `0.15` and
  `MEMORI_RECALL_LEX_WEIGHT_SHORT` default `0.30`. **Short queries get the
  higher lexical weight (0.30) and the lower dense weight (0.70); long
  queries get the lower lexical weight (0.15) and the higher dense weight
  (0.85).** (The Python mirror is `memori/search/_lexical.py`.)
* `implemented locally` — storage drivers with a selectable backend and a
  retrieval path that spans both languages.

**Test methodology**: ~146 Python test files under `tests/` (unit plus
database-integration tests that need a real database), 4 Rust contract test
files under `core/tests/`, and evaluation harnesses for retrieval and LoCoMo.
Configured commands: `pytest` with `pytest-mock` and `pytest-benchmark`,
`cargo test --workspace`, `cargo test-all`.

**Against ours**: Memori's distinguishing feature is *where* the memory
lives in the agent loop — inside the model client, so recall happens on every
call without an explicit tool call. This repository instead exposes memory
through MCP and the CLI, with an optional recall hook.

**Transferable**: (1) **query-length-aware lexical/dense weighting** — cheap,
deterministic, and measurable on the shared corpus; (2) injecting recall at
the provider boundary so a model cannot forget to ask for memory.

---

### 4.6 memU — embedding-only core, host-driven extraction

**Repository**: <https://github.com/NevaMind-AI/memU> @ `29ff9d6c8cde85d5c5866b7a450a41824180eb87`
**Runtime**: Python ≥3.11 (CI: 3.11 and 3.13).
**Local requirements**: an embedding provider (OpenAI, Voyage, Jina,
OpenRouter, Doubao, or a local OpenAI-compatible endpoint).

* `implemented locally` — the retrieval core is **embedding-only**:
  `progressive_retrieve` embeds the query once and does a cosine top-k over
  line-level segments (`src/memu/vector.py`), rolling segment scores up to
  file scores. There is no lexical/BM25/keyword index in the core; the
  service docstring states "No LLM is involved anywhere: the only model calls
  are embeddings for indexing and vector search".
* `implemented locally` — **host-driven extraction**: the library writes
  numbered Markdown job instructions and session transcripts into a staging
  directory; the *host agent* (Claude Code, Codex, Cursor) does the judging
  and extraction; `commit` diffs disk state against SHA-256 manifests.
* `implemented locally` — **ticket-based batch embedding**: all required
  embeddings for a commit are collected into tickets, identical texts share a
  ticket, and every vector is resolved in one provider call before any
  database write happens, so a rate limit or a dropped connection cannot
  leave a half-written commit.
* `implemented locally` — **memory and skill tracks** kept apart
  (`track="memory"` vs `track="skill"`); skill records index as a single
  front-matter segment rather than line by line.

**Test methodology**: 54 files under `tests/` (51 test modules). Storage
backends: `inmemory`, `sqlite`, optional PostgreSQL + pgvector. The
fake-provider tests are the bulk of the suite — they prove the pipeline
plumbing, **not** retrieval quality; the honest reading is "the wiring is
correct with a deterministic embedder", which is a different claim from "the
retrieval is good".

**Against ours**: memU has no lexical channel at all, so a query for an exact
identifier or a rare token depends entirely on the embedding model. This
repository's FTS channel is exactly the hedge against that.

**Transferable**: (1) the **embedding ticket** pattern — resolve every
embedding needed by a write in one batch before writing anything; (2) the
**host-driven extraction** split, which is a direct match for this
repository's existing L0→L1→L2 ingestion gates.

---

### 4.7 semantica — graph-native context with provable erasure

**Repository**: <https://github.com/semantica-agi/semantica> @ `d2a27daa1c2e91366d648b5d8a820bdbd4e61816`
**Runtime**: Python 3.11–3.13.
**Local requirements**: the default mode is in-memory; vector/graph backends
are pluggable (Qdrant, Pinecone, Milvus, Weaviate, pgvector, Neo4j, …).

* `implemented locally` — `AgentMemory` with `store`, `retrieve`, `update`,
  `delete`, plus explicit `save`/`load` and Markdown export. **The default
  mode is not durable**: persistence is an explicit operation.
* `implemented locally` — **bitemporal context graph** (`ContextNode`,
  `ContextEdge` with validity intervals) and explicit causal edges, plus
  retraction.
* `implemented locally` — **trust tiers** (`gold`, `silver`, `bronze`,
  `quarantine`) computed at query time from corroboration count and
  confidence, not fixed at write time.
* `implemented locally` — **erasure receipts**: `ErasureCoordinator` cascades
  a deletion across the vector store, the memory store and the graph, writes
  tombstones, and returns a receipt that reports what was actually removed
  — including what could not be.
* `implemented locally` — **metadata filtering is limited to `type`,
  `start_date` and `end_date`** (`_matches_filters` in
  `semantica/context/agent_memory.py`); arbitrary metadata equality is not
  supported. The conformance adapter therefore advertises metadata *attachment*
  but not metadata *filtering*.

**Test methodology**: pytest suites under `tests/`, including a facade-level
contract test for cloud vector backends, a security regression suite
(Cypher/SPARQL injection, XXE, vector serialisation, SSRF) and a second
security suite (header injection, memory DoS, import sanitisation).

**Against ours**: semantica's graph and receipt layers are about
*accountability* — proving what was stored, who believed it and what was
erased. This repository has trust levels and quarantine but no erasure
receipt: `forget` removes a record, and nothing records that it was removed.

**Transferable**: (1) the **erasure receipt** — a durable, human-readable
record of a deletion that says which stores were touched and what could not
be removed; (2) **query-time trust grading**, which would let a recalled
memory carry the strength of its corroboration rather than a fixed tag.

---

### 4.8 EverOS — Markdown truth with an eventual-consistency cascade

**Repository**: <https://github.com/EverMind-AI/EverOS> @ `962c63eeaae5093b495a4763c161f8b046d41bc2`
**Runtime**: Python ≥3.12.
**Local requirements**: embedded SQLite + LanceDB by default; LLM/embedding
providers for the real paths (`FakeLLMClient` and `FakeEmbeddingProvider`
cover the offline tests).

* `implemented locally` — **Markdown canonical truth with a rebuildable
  derived index**: Markdown under `~/.everos/<app>/<project>/` is the truth;
  the LanceDB/Milvus index and the SQLite change ledger are rebuilt by
  `everos cascade rebuild`, which deliberately preserves the unprocessed
  conversation buffer.
* `implemented locally` — **three-loop cascade synchronisation**: a
  `watchdog` filesystem watcher, a periodic reconciler that diffs mtimes
  against the SQLite `md_change_state` ledger, and an LSN-tracked worker that
  claims batches with `pending → processing → done/failed` transitions.
* `implemented locally` — **offline evolution scheduling** (OME): APScheduler
  with `Immediate`, `Cron`, `Idle` and `Counter` triggers, a SQLite-persisted
  run table, a `portalocker` file lock for cross-process mutual exclusion and
  crash recovery that reschedules interrupted runs.
* `implemented locally` — **dual-track memory**: a user track (episodes,
  atomic facts, foresights, profile) and an agent track (tool-round-gated
  cases and clustered skills), with separate retrieval pipelines.
* `implemented locally` — **durable async ingestion**: `/add` with
  `async_mode=true` writes to a SQLite inbox and returns 202; the worker
  keeps strict serial order per session and runs up to `max_concurrency`
  sessions concurrently.

**Test methodology**: 196 test files (172 `test_*.py`: 132 unit, 29
integration, 11 e2e) plus 12 fakes. Fifteen dedicated property-test modules
use Hypothesis, including a **stateful** `RuleBasedStateMachine` that applies
arbitrary Markdown edits, deletions and crash recoveries and asserts the
index equals disk once settled. Configured commands:
`make test` → `uv run pytest tests/unit -v`;
`make integration` → `uv run pytest tests/integration -v`;
`make cov` → `uv run pytest tests/unit tests/integration --cov=src/everos
--cov-report=term-missing --cov-branch --cov-fail-under=80`.
Default addopts exclude `slow` and `live_llm`.

**Against ours**: EverOS makes the *index* eventually consistent and lets the
write path return as soon as Markdown is on disk; this repository keeps the
index update inside the write path. EverOS also has no trust/quarantine gate
and no disclosure tiers, but its crash-recovery and dual-loop reconciliation
are more robust than a plain `sync()`.

**Transferable**: (1) the **dual-loop synchronisation** (watcher + periodic
reconciler + durable change ledger) so a missed OS event is repaired on the
next sweep instead of requiring a full rebuild; (2) the **stateful property
test** asserting "index equals disk after arbitrary edits" — the same law this
repository's invariant oracle checks, but explored with generated sequences
rather than fixed cases.

---

### 4.9 honcho — perspective-indexed memory with dialectic retrieval

**Repository**: <https://github.com/plastic-labs/honcho> @ `12fd092213b6e09ee1ce6013e9cefe611b27bb14`
**Runtime**: Python ≥3.13.
**Local requirements**: PostgreSQL (with pgvector) and Redis, plus LLM and
embedding providers.

* `implemented locally` — **observer/observed peers**: every actor is a
  `Peer`; a `Collection` is an `(observer, observed, workspace)` triple with
  a unique constraint. Memory is perspective-indexed — there is no monolithic
  world state, only what a given observer believes about a given observed
  peer. Scopes are synthetic silent peers (`scope.<name>`).
* `implemented locally` — **derived representations**: explicit observations
  extracted by the Deriver with LLM structured extraction and stored with
  `level="explicit"` plus source-message citations; session summaries stored
  as JSONB in `sessions.internal_metadata`; deductive and inductive levels
  produced later.
* `implemented locally` — **"dreaming"**: a consolidation cycle with a
  surprisal pre-filter and deduction/induction specialists.
* `implemented locally` — **dialectic retrieval**: a `Dialectic Agent` runs
  iterative tool loops (`search_memory`, `search_messages`,
  `get_reasoning_chain`) rather than a single ranked query.

**Test methodology**: ~158 source files, ~220 test files, and 41 declarative
JSON test cases under `tests/unified/test_cases/` run by a step-based runner
with LLM-as-judge plus structural evidence assertions. `tests/conftest.py`
gives each pytest worker its own PostgreSQL database and tears the tables
down afterwards; LLM and embedding calls are mocked. Configured commands:
`uv run pytest`, and `uv run --frozen pytest tests/live_llm/ --live-llm -n 0 -v`
for the opt-in live tier.

**Against ours**: honcho's dialectic retrieval spends model calls to answer a
question from several memories. That is a *different retrieval model*, not a
better-ranking version of this repository's; it is not measured here and is
listed as unmeasured.

**Transferable**: (1) **perspective-indexed memory** — storing who believes
what, so a conflicting memory from two sources can be surfaced rather than
merged; (2) **per-worker database isolation** in the test fixtures, the
cheapest way to make a database-backed suite parallel-safe.

---

### 4.10 agent-memory (Tigerless) — zero-dependency core with real disclosure

**Repository**: <https://github.com/tigerless-labs/agent-memory> @ `75531cddfd22e22fa74a426d1803b47c2ce789e2`
**Runtime**: Python ≥3.12, `packages/core` declares **zero runtime
dependencies** (`dependencies = []`); `fastembed` only for the optional
`vector` extra.

* `implemented locally` — **Markdown truth store with a SQLite projection**:
  `Store(root, config, clock, agent, embedder)`; `init()` creates the layout,
  writes the factory schemas and syncs the search index; `record(**spec)` is
  the single write path (a batch of one).
* `implemented locally` — **lexical recall with optional dense fusion**:
  `Recall(store).recall(query, scope, as_of, limit)` reads the active FTS
  surface, filters by validity interval, and fuses BM25 with dense vectors
  through RRF (`k=60`) when vectors are enabled. Ranking is
  relevance × weight × recency.
* `implemented locally` — **validity intervals**: a record carries
  `valid_from`/`invalid_at`; `delete` soft-invalidates by ending the interval
  while keeping the file for historical reads.
* `implemented locally` — **disclosure levels**: `store.read(name, level=…)`
  returns `abstract`, `outline` or `full` text — a genuine three-level
  disclosure ladder.
* `implemented locally` — **in-place correction**: `store.correct(name,
  abstract=…, body=…)` assigns both fields and rewrites the record. (A prior
  review claimed the opposite; the source assigns both fields at
  `packages/core/src/agent_memory/core/store.py:415-420`.)
* `implemented locally` — **sleep-time consolidation** and lifecycle hooks
  (`inject`, `pause`, `evict`).

**Test methodology**: 104 test files — 79 unit, 23 system, 2 red-team — plus
`conftest.py`. Configured commands: `uv run pytest -q` and
`uv run pytest -q --cov=agent_memory --cov-report=term-missing --cov-fail-under=85`.

**Against ours**: this is the closest architectural sibling in the comparison —
Markdown truth, SQLite projection, RRF fusion, disclosure ladder, validity
intervals. The differences that matter are that Tigerless has no trust or
quarantine gate, no secret redaction on the write path, no review gate on
corrections (a correction applies immediately), no metadata attachment, and no
cross-scope query fusion.

**Transferable**: (1) the **three-level disclosure ladder including an
outline** — this repository has `l0`/`l1`/`l2` but no structural outline
level; (2) **validity intervals as a first-class query filter** (`as_of`
recall over a history surface) rather than only an expiry flag.

---

### 4.11 memsearch — Markdown indexing with Milvus-native hybrid search

**Repository**: <https://github.com/zilliztech/memsearch> @ `65d8b220d4265f70441785aa22203f0e85ea3ec6`
**Runtime**: Python ≥3.10 (CI 3.10–3.13), Node ≥22/24 for plugins.
**Local requirements**: an embedding provider (default `openai`
`text-embedding-3-small`) or the local ONNX provider, which downloads
`gpahal/bge-m3-onnx-int8` (~570 MB).

* `implemented locally` — **Markdown indexing** into Milvus / Milvus Lite:
  `.md` files are scanned, chunked by heading, and given composite chunk ids
  built from path, line range, content hash and model name.
* `implemented locally` — **dense + BM25 with RRF**: the dense leg is a
  `FLOAT_VECTOR` field with `FLAT`/`COSINE`; BM25 is Milvus's native
  `Function(type=BM25)` over a `SPARSE_INVERTED_INDEX` field; fusion is
  Milvus's `RRFRanker(k=60)`, normalised in Python by `len(reqs)/(k+1)`.
* `implemented locally` — **optional cross-encoder rerank**: disabled by
  default (`RerankerConfig.model = ""`); when enabled it over-fetches `3 × k`
  candidates and re-scores with a local ONNX int8 model (downloaded from the
  Hugging Face Hub on first use) or a remote `jev:` API.
* `implemented locally` — **three-tier progressive recall**: L1 search returns
  chunk snippets, L2 expands a chunk back to its Markdown section, L3 drills
  into the raw session JSONL and restores the exact commands and outputs that
  the summary dropped.
* `implemented locally` — **skills as an inert Git-backed candidate store**:
  candidate skills live in `.memsearch/skill-candidates/`, every LLM edit is a
  Git commit, and installation into `.claude/skills/` is an explicit command.

**Test methodology**: 43 test modules plus 5 replay fixtures under
`tests/fixtures/` (Codex rollout JSONL in four historical shapes, an OpenCode
v2 migration). The embedded-store tests use `milvus-lite` in `tmp_path` with
synthetic 4-dimensional vectors — **no downloads**. Ranking metrics are
implemented in `evaluation/rerank_evaluate.py` and checked by
`tests/test_rerank_evaluation.py`: `hit_at_{1,5,10}`, `recall_at_{1,5,10}`,
`mrr_at_10` and `ndcg_at_10` with a `log2(i+2)` discount. Configured
commands: `uv sync --all-extras` then `uv run python -m pytest --cov
--cov-report=term-missing`, plus `npm test` per plugin.

**Against ours**: memsearch's metric implementation is nearly the same shape
as the one written for this comparison, which is a useful cross-check on the
metric definitions — with one difference: memsearch discounts with
`log2(i+2)` on a 0-based index (equivalent to `log2(rank+1)` on a 1-based
rank), and this repository's implementation uses the 1-based form.

**Transferable**: (1) **L3 transcript drill-down with Markdown anchors** —
embedding `<!-- session:<id> turn:<uuid> -->` anchors in summaries so an
agent can recover the exact command it ran; (2) the **Git-backed candidate
store** for procedural skills, which gives diff and rollback before anything
is installed into an agent's live skill directory.

---

## 5. The shared behavioural contract

The suite lives in [`conformance/`](../conformance/) and is driven by
[`python -m conformance`](../conformance/__main__.py). One contract, one set
of case bodies, four engines.

### 5.1 Cases

| Case | Group | Requires |
|---|---|---|
| `added_record_is_retrievable` | core | add, search |
| `search_is_case_insensitive` | core | add, search |
| `relevant_outranks_unrelated` | core | add, search |
| `limit_is_respected` | core | add, search |
| `repeated_read_preserves_record` | core | add, search |
| `deleted_record_is_not_returned` | core | add, search, delete |
| `delete_unknown_id_is_harmless` | core | add, search, delete |
| `updated_record_replaces_content` | core | add, search, update |
| `records_survive_restart` | core | add, search, persist |
| `namespaces_are_isolated` | optional | add, search, namespace |
| `metadata_filter_narrows_results` | optional | add, search, metadata, filter |
| `duplicate_content_is_collapsed` | optional | add, search, dedupe |
| `reviewed_update_requires_approval` | optional | add, search, update, reviewed_update |
| `secret_shaped_content_is_redacted` | optional | add, search, redaction |
| `record_is_readable_as_markdown` | optional | add, search, markdown_source |
| `compact_view_omits_full_body` | optional | add, search, progressive_disclosure |

Design notes:

* `relevant_outranks_unrelated` constrains only the **top** result. A shared
  result set may legitimately contain other, less relevant records — that is
  a ranking-quality question, measured by the retrieval benchmark, not a
  behavioural contract. The draft's `strict_precision` case (which required
  *every* result to share a term with the query) was removed for that reason.
* `repeated_read_preserves_record` requires the record to survive two reads
  with the same id and content, and explicitly **does not** forbid access
  telemetry: recording that a memory was used is a legitimate side effect.
* `reviewed_update_requires_approval` proves the whole review ladder: after
  `update` the new content is **absent** and the previous content is still
  active; after `approve_updates` the new content is visible and the old one
  is not. A failed approval fails the case and leaves the pending state
  intact.
* `records_survive_restart` is executed as a **two-process** proof: one
  process seeds the record, a second process reopens the same harness-owned
  root without clearing it and must retrieve the same id and content. For
  Xerj the harness restarts the actual server over the same data directory
  between the two phases.

### 5.2 Status rules

| Status | Meaning |
|---|---|
| `passed` | The engine ran and the assertions held. |
| `unsupported` | The engine **declared** that it lacks the capability. The case never runs. A capability difference, not a quality verdict. |
| `unavailable` | The engine could not run here: missing interpreter, dependency, service or binary. Detected at preflight. |
| `failed` | The engine ran and the outcome was wrong: assertion failure, crash, timeout, invalid response, or a teardown error after a successful preflight. |

Two rules make the numbers honest:

* an implemented operation that errors is **never** downgraded to
  `unsupported` — that would hide a broken adapter behind a capability
  label;
* an engine with **zero executed successful cases never aggregates to
  `passed`**.

Exit codes: `0` only when at least one engine executed and nothing failed;
`1` for executed failures; `2` for invalid names/cases/options, for a
request that names only unavailable engines, and for a malformed fixture.

---

## 6. The shared retrieval benchmark

### 6.1 Corpus

[`benchmarks/fixtures/memory_comparison.json`](../benchmarks/fixtures/memory_comparison.json)
— `schema_version: 1`, **40** hand-authored coding-agent records and **24**
queries in four categories:

| Category | Count | Example |
|---|---|---|
| `lexical` | 8 | "postgres logical replication" → `rec-01` |
| `paraphrase` | 8 | "who applies schema changes to the database?" → `rec-07` |
| `multi_evidence` | 4 | "What is the release path from signing the tag to promoting the build?" → `rec-04`, `rec-07`, `rec-30` |
| `unanswerable` | 4 | "Which Kubernetes ingress controller runs in production?" → *(none)* |

The corpus deliberately contains near-topic distractors (`rec-27` is a manual
rebuild of the index `rec-08` rebuilds nightly) and an obsolete-versus-current
pair (`rec-01` PostgreSQL 16 versus `rec-02` PostgreSQL 15) written as plain
content — no lifecycle semantics are assumed of any engine. It is synthetic
and hand-authored to avoid third-party dataset licensing and private
conversation data.

### 6.2 Method

Every engine receives the **same** records in the **same** order through its
own public add API, flushes through its real build path, and answers the same
24 queries with **top 10**. Relevance comes only from explicit gold ids; no
fixture id or gold label appears in the indexed text; no engine is tuned per
query; a shared memory type is never treated as relevance.

### 6.3 Metrics

| Metric | Definition |
|---|---|
| Hit@k | Fraction of answerable queries whose top-k contains at least one gold id. |
| Recall@k | Distinct gold ids in the top k ÷ the query's total gold count. |
| Precision@k | Distinct gold ids in the top k ÷ k — missing slots count as misses. |
| MRR@10 | Reciprocal rank of the first gold hit, truncated at rank 10. |
| nDCG@10 | Binary gain `1/log2(rank+1)`; ideal ordering has `min(10, gold_count)` positives. |

A repeated id in one result list is relevant only at its **first**
occurrence: later occurrences keep their rank slot, add no gain and never
raise recall. Answerable and unanswerable queries are never averaged
together; the unanswerable ones are reported separately as an abstention
measurement (`empty_result_rate`, returned-result counts).

Latency is measured **inside** each engine's worker process — one cold pass
and five warm passes, p50 and p95 by the same nearest-rank calculation for
every engine. The Xerj figures are loopback-client latency against an HTTP
server and are not comparable with in-process Python timings.

---

## 7. Measured results

See [`benchmarks/results/conformance_self.md`](../benchmarks/results/conformance_self.md)
and [`conformance_self.json`](../benchmarks/results/conformance_self.json)
for the full report, including per-query ranked ids, module origins,
distribution identities, fixture hash and the exact invocation.

Latest run: 2026-12-29, this repository at `dbbb6b5`, every peer at the
revision listed in Section 2, on Windows 11 with Python 3.12.16.

### 7.1 What ran

| Engine | Adapter | Mode | Interpreter / binary | Result |
|---|---|---|---|---|
| agents-memory (this repository) | `agent-memory` | `native-no-vectors` | this repository's `.venv` @ `dbbb6b5` | 16 passed, 0 failed, 0 unsupported |
| agent-memory (Tigerless) | `tigerless-agent-memory` | `tigerless-lexical-no-vectors` | separate venv, `agent-memory-core` 0.1.0 from `agent-memory/packages/core` @ `75531cd` | 12 passed, 0 failed, 4 unsupported |
| Semantica | `semantica` | `semantica-in-memory-keyword` | separate venv, `semantica` 0.8.0 from `semantica/` @ `d2a27da` | 8 passed, 0 failed, 8 unsupported |
| Xerj | `xerj` | `xerj-lexical-bm25` | `xerj` v1.0.0-rc.100 built from `xerj/engine` @ `b220fc3` | 9 passed, 0 failed, 7 unsupported |

**No engine failed a case.** Every difference below is a *capability*
difference or a *retrieval-behaviour* difference, and both are stated as
such. The eight remaining projects were not executed; their exact reasons are
in the catalog table of the report and in the per-project reviews in
Section 4.

The Xerj run used a harness-owned server: `--insecure --bind 127.0.0.1
--embed-mode lexical --disable-feedback --config <owned-root>/xerj.toml`,
three free loopback ports, an owned data directory, and a restart of that
actual server over the same data directory between the two phases of the
persistence case. `XERJ_DISABLE_FEEDBACK=true` was set for every child
process, because the binary can otherwise submit a field report to a public
endpoint.

### 7.2 Behavioural results

| Case | ours | Tigerless | Semantica | Xerj |
|---|---|---|---|---|
| `added_record_is_retrievable` | pass | pass | pass | pass |
| `search_is_case_insensitive` | pass | pass | pass | pass |
| `relevant_outranks_unrelated` | pass | pass | pass | pass |
| `limit_is_respected` | pass | pass | pass | pass |
| `repeated_read_preserves_record` | pass | pass | pass | pass |
| `deleted_record_is_not_returned` | pass | pass | pass | pass |
| `delete_unknown_id_is_harmless` | pass | pass | pass | pass |
| `updated_record_replaces_content` | pass | pass | pass | n/a (no update route) |
| `records_survive_restart` | pass | pass | n/a (not durable) | pass (server restarted) |
| `namespaces_are_isolated` | pass | pass (physical store isolation) | n/a | pass (native namespaces) |
| `metadata_filter_narrows_results` | pass | n/a | n/a (only `type`/date filters) | n/a |
| `duplicate_content_is_collapsed` | **pass** | n/a | n/a | n/a |
| `reviewed_update_requires_approval` | pass | n/a (corrections apply immediately) | n/a | n/a |
| `secret_shaped_content_is_redacted` | pass | n/a | n/a | n/a |
| `record_is_readable_as_markdown` | pass | pass | n/a | n/a |
| `compact_view_omits_full_body` | pass | pass | n/a | n/a |

Reading the table:

* **`duplicate_content_is_collapsed` now passes for this repository.** The
  exact-duplicate collapse on add (`find_duplicate`) landed after the previous
  run, so this repository is the only one of the four that collapses an
  identical add. Tigerless, Semantica and Xerj still store both records. The
  *semantic* near-duplicate question is separate and remains open — see M1 in
  Section 9.
* **The reviewed-update ladder is unique to this repository** among the four:
  an amendment to a verified record stays invisible until it is approved.
  Tigerless corrects in place (`store.correct` assigns both fields
  immediately), Semantica has no review gate, and Xerj has no update route at
  all.
* **Redaction on the write path is unique to this repository** among the
  four. At the pinned revision the Tigerless core has an access log and an
  injection guard but no redaction module, so a secret-shaped value passed to
  its public store API survives a store-and-search round trip there.
* **`record_is_readable_as_markdown`** passes for this repository and for
  Tigerless because both keep Markdown as the canonical record. Semantica's
  in-memory mode has no canonical file, and Xerj stores documents in a search
  index.

### 7.3 Retrieval results

Macro-averaged over the 20 answerable queries; the 4 unanswerable queries are
reported separately.

| Engine | mode | Hit@1 | Hit@5 | Hit@10 | Recall@5 | Recall@10 | Precision@5 | Precision@10 | MRR@10 | nDCG@10 | empty-result rate |
|---|---|---|---|---|---|---|---|---|---|---|---|
| agents-memory (this repository) | native-no-vectors | 0.950 | 1.000 | 1.000 | 0.925 | 0.975 | 0.230 | 0.130 | 0.975 | 0.946 | 0.000 |
| agent-memory (Tigerless) | tigerless-lexical-no-vectors | 0.750 | 1.000 | 1.000 | 0.942 | 0.975 | 0.240 | 0.130 | 0.839 | 0.870 | 0.000 |
| Xerj | xerj-lexical-bm25 | 0.800 | 0.950 | 0.950 | 0.933 | 0.950 | 0.240 | 0.125 | 0.863 | 0.883 | 0.000 |
| Semantica | semantica-in-memory-keyword | 0.450 | 0.500 | 0.550 | 0.458 | 0.475 | 0.110 | 0.060 | 0.481 | 0.465 | 0.000 |

Per category:

| Engine | lexical (8) Hit@1 / Recall@5 | paraphrase (8) Hit@1 / Recall@5 | multi-evidence (4) Hit@1 / Recall@5 |
|---|---|---|---|
| agents-memory (this repository) | 1.000 / 1.000 | 0.875 / 1.000 | 1.000 / 0.625 |
| agent-memory (Tigerless) | 1.000 / 1.000 | 0.625 / 1.000 | 0.500 / 0.708 |
| Xerj | 1.000 / 1.000 | 0.750 / 1.000 | 0.500 / 0.667 |
| Semantica | 0.750 / 0.750 | 0.250 / 0.250 | 0.250 / 0.292 |

What the numbers say — and what they do not:

1. **This repository leads the lexical-mode engines on ranking.** At
   `dbbb6b5` it reaches Hit@1 0.950, MRR@10 0.975 and nDCG@10 0.946, against
   0.800 / 0.863 / 0.883 for Xerj and 0.750 / 0.839 / 0.870 for Tigerless.
   Those three figures are identical to the previous run at `d8f087e`, so the
   ranking is stable across the revisions in Section 2 rather than an artefact
   of one commit. Recall@5 is a tie within 0.017, so the gain is in *ordering*
   — the first relevant record moves to rank 1 — not in what is found.
   With no dense leg enabled in any of them (the native run is
   `native-no-vectors`, Tigerless runs `vector_enabled=False`, Xerj's main
   run is `semantic:false, hybrid:false`), this measures **lexical retrieval
   quality** plus whatever non-dense signals an engine fuses (here: the
   entity graph and one link hop).
2. **Multi-evidence is the hard category for every engine.** This
   repository finds a relevant record first on all four queries (Hit@1
   1.000), but its Recall@5 (0.625) is the lowest of the three lexical
   engines (0.667–0.708).
   That is structural: one ranked list of ten must carry two or three
   *different* relevant records, so a strong single-record ranker still loses
   Recall@1 by construction. It is the category with the most headroom for a
   *union-of-evidence* retrieval design.
3. **Precision@5 is 0.240 for the three lexical engines** simply because 40
   records are indexed and top-5 is mostly noise. Precision@5 is not a
   discriminator here; Recall@5 and MRR@10 are.
4. **Semantica's in-memory mode is materially lower, and the cause is
   source-backed, not mysterious.** `AgentMemory` defaults to
   `short_term_limit = 10` and `token_limit = 2000`
   (`semantica/context/agent_memory.py:226-227`), and `retrieve()` searches
   that short-term buffer; the full-corpus `_keyword_search` runs only as a
   fallback *when the short-term lane returns nothing*
   (`agent_memory.py:559-564`). With 40 records, 30 of them are outside the
   window for most queries — a direct probe confirms `len(short_term_memory)
   == 10` after 40 stores. The short-term lane also scores by **substring**
   term overlap with a +0.1 recency bonus
   (`_search_short_term`, `agent_memory.py:763-767`), so a one-character
   query token such as "5" matches unrelated records. Both are properties of
   the *default in-memory mode*, which is the mode the benchmark can run
   without credentials; the project's graph and vector modes were not
   exercised.
5. **No engine abstains.** All four returned results for every unanswerable
   query (`empty_result_rate` 0.000). None of the four modes has an
   "I don't know" policy; this is a shared gap, not a differentiator, and it
   is a candidate for future work on this repository too.

### 7.4 Latency

Measured inside each engine's own worker process — one cold pass and five warm
passes over the 24 queries, nearest-rank percentiles, identical calculation
for every engine.

| Engine | insertion (s) | index (s) | cold p50 (ms) | cold p95 (ms) | warm p50 (ms) | warm p95 (ms) |
|---|---|---|---|---|---|---|
| agents-memory (this repository) | 0.576 | 0.006 | 5.358 | 6.193 | 5.387 | 6.071 |
| agent-memory (Tigerless) | 1.568 | 0.041 | 39.536 | 42.114 | 40.388 | 45.751 |
| Xerj | 0.615 | 0.000 | 15.260 | 28.255 | 15.478 | 16.377 |
| Semantica | 0.004 | 0.000 | 0.076 | 0.170 | 0.070 | 0.152 |

Measured on Python 3.12.16, Windows 11 x86_64. The previous run used Python
3.13 on macOS arm64 and an earlier one on Linux, so absolute timings are not
comparable across runs — only the shape of each engine's cost is.

These numbers are **not** a performance ranking. Xerj's figures are
loopback-client latency against an HTTP server; Semantica's are a linear scan
over a ten-entry in-memory buffer; the native and Tigerless figures are
in-process Python. The native run also pays for entity extraction, link
expansion and RRF fusion that a lexical-only engine does not.

### 7.5 Reproduction

```bash
# 0. Clone the peers listed in Section 2 at the catalog pins
REPOS=$HOME/memory-projects          # or <peers-root>
# 1. Peer interpreters, outside the clones and outside this repo's scopes
ROOT=$HOME/.local/share/agent-memory-comparison
uv venv --python "$PWD/.venv/bin/python" "$ROOT/tigerless"
uv pip install --python "$ROOT/tigerless/bin/python" \
  $REPOS/agent-memory/packages/core
uv venv --python "$PWD/.venv/bin/python" "$ROOT/semantica"
uv pip install --python "$ROOT/semantica/bin/python" $REPOS/semantica

# 2. The Xerj binary, built from the clone with its locked dependency set
CARGO_TARGET_DIR="$ROOT/build/xerj-target" \
  cargo build --locked --release -p xerj-server \
  --manifest-path $REPOS/xerj/engine/Cargo.toml

# 3. The comparison
.venv/bin/python -m conformance --all \
  --peer-python tigerless-agent-memory="$ROOT/tigerless/bin/python" \
  --peer-python semantica="$ROOT/semantica/bin/python" \
  --xerj-binary "$ROOT/build/xerj-target/release/xerj" \
  --repos-root $REPOS \
  --suite all --json \
  --report benchmarks/results/conformance_self.json
```

Two platform notes from the 2026-12-29 Windows run:

* **xerj needs a native Windows Perl.** Its server binary pulls in a WebAuthn
  stack whose `openssl-sys` builds OpenSSL from source when no system
  OpenSSL is present, and OpenSSL's `Configure` refuses a Cygwin/MSYS Perl
  (`x86_64-cygwin-thread-multi`) because it cannot produce Windows paths. The
  run above used a portable Strawberry Perl (`MSWin32-x64`) first on `PATH`.
  Building the same binary on macOS or Linux needs no such step.
* **The harness writes its own `xerj.toml`.** `conformance/subprocess_runner.py`
  doubles backslashes in `data_dir` so a drive-letter path survives a TOML
  parse; `tests/test_conformance.py::test_xerj_config_survives_a_windows_path`
  pins that behaviour.

The measured fixture SHA-256 is
`40e28c362b0f48099c869c9aab7109d65f10ee12310c08038a292c27a9f565b9`; the
report records it, the module origins and their SHA-256 hashes, the
distribution identities and their `direct_url.json` sources, the engine
binary and its SHA-256, the machine, the mode of every engine and the exact
invocation.


---

## 8. Feature matrix

`present` = implemented locally and exercised by the shared suite or visible
in source; `partial/different` = present but with different semantics;
`absent` = not in this clone; `not verified` = claimed but not confirmed in
source. The matrix is about **product** features; the conformance capability
table in the report is about **what the adapter could exercise**, and the two
are not the same thing — an unexercised feature is not necessarily absent.

| Feature | ours | MiroFish | cognee | supermemory | xerj | Memori | memU | semantica | EverOS | honcho | Tigerless | memsearch |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Markdown as canonical truth | present | absent | absent | absent | absent | absent | absent | absent | present | absent | present | present |
| Rebuildable derived index | present | n/v | n/v | n/v | absent | n/v | n/v | n/v | present | n/v | present | present |
| Lexical retrieval (BM25/FTS) | present | absent | present | n/v | present | present | **absent** | present | present | present | present | present |
| Dense retrieval | present | n/v | present | n/v | present | present | present | present | present | present | optional | present |
| Hybrid fusion (RRF) | present | n/v | present (adaptive k) | n/v | present (rrf/linear) | present | absent | present | present | present | present | present |
| Namespaces / isolation | present | absent | present (app/project) | n/v | present (native) | n/v | present (backend) | n/v | present (physical) | present (workspace) | partial | present (collection) |
| Reviewed corrections | present | absent | absent | n/v | absent | absent | absent | absent | absent | absent | absent (applies immediately) | absent |
| Trust / quarantine tiers | present | absent | absent | n/v | absent | n/v | absent | present | absent | present | absent | absent |
| Secret redaction on write | present | n/v | n/v | n/v | n/v | n/v | n/v | n/v | n/v | n/v | absent | n/v |
| Progressive disclosure | present (l0/outline/l1/l2) | absent | absent | n/v | absent | n/v | n/v | absent (AgentMemory) | absent | n/v | present (abstract/outline/full) | present (L1/L2/L3) |
| Graph relations | present | present (Zep Cloud) | present | n/v | present (bi-temporal) | n/v | absent | present (causal) | n/v | present | present (links) | absent |
| Erasure receipt / audit trail | present (`receipts/erasures.jsonl`, `memory forget --reason`) | absent | present (provenance) | n/v | absent | present (provenance) | absent | present | present | present | present (access log) | n/v |
| Async / background consolidation | present | present | present | n/v | absent | present | present | n/v | present | present | present | absent |
| MCP surface | present | absent | present | present | present | n/v | n/v | n/v | n/v | n/v | present | present (plugins) |
| Durable out of the box | present | n/v | present | n/v | present | n/v | present (sqlite backend) | **absent** (explicit save/load) | present | present | present | present |
| Works with no provider key | present | **absent** | partial | **absent** | present | **absent** | **absent** | partial | partial | **absent** | present | **absent** |

---

## 9. Prioritised adoption shortlist

Each item states the peer evidence, what this repository already does, the
observed gap (or an explicit *unmeasured hypothesis*), the candidate
behaviour, the expected benefit, the dependency and safety trade-off, and the
common scenario that would prove the improvement. **No engine change is
implemented by this work** — the shortlist is the next decision, not this
deliverable.

> **Status update (2026-12-28).** Three shortlist items have shipped since this
> review was written, so the "Ours today" cells below are historical:
> **A1** erasure receipt (`src/agent_memory/erasure.py`, `memory forget --reason`),
> **A2** the `outline` disclosure tier (`disclosure.py`, `memory search --tier outline`),
> and **A5** the stateful Hypothesis machine (`tests/test_stateful_machine.py`).
> Duplicate collapse on write (`dedupe.py`) and search abstention
> (`--min-coverage`, `abstention.py`) also landed. The peer evidence and the
> gap analysis are unchanged; only this repository's own column has moved.

### 9.1 Adopt

| # | Item | Peer evidence | Ours today | Gap | Candidate behaviour | Benefit | Trade-off | Proof scenario |
|---|---|---|---|---|---|---|---|---|
| A1 | **Erasure receipt on delete** | semantica `ErasureCoordinator` + `ErasureReceipt`; honcho provenance tables | `forget()` removes a record and keeps no trace | *Observed*: the API can prove a record was deleted but not what else was touched | `memory forget` writes a signed receipt (record id, scope, path, timestamp, operator) into the scope's canonical tree and exposes it through the CLI | Makes deletion auditable; answers "what did you erase?" without trusting logs | Another file to write on a hot path; receipts must not leak the deleted content | `deleted_record_is_not_returned` extended to assert the receipt exists and names the id |
| A2 | **Structural outline disclosure level** | Tigerless `store.read(level="outline")`; memsearch L2 section expansion | `l0`/`l1`/`l2` — `l1` is a truncated overview, not a structural outline | *Observed*: no cheap way to show a long record's shape without reading it | Add an `outline` tier that returns the heading structure of the body without its text | Cheaper orientation for long records; a natural middle tier between `l0` and `l2` | Needs a stable heading convention across writers | `compact_view_omits_full_body` gains an outline sibling that is shorter than `l2` and contains no body prose |
| A3 | **Query-length-aware lexical/dense weighting** | Memori `dense_lexical_weights` (short ≤2 tokens → lexical weight 0.30 / dense 0.70; long → 0.15 / 0.85) | fixed RRF over FTS + entity + vector + link hops | *Observed*: a one-word identifier query pays for the vector leg it will not benefit from | Weight the lexical and dense legs by query token count inside the existing RRF | Measurable gain on the 8 lexical queries without hurting the paraphrase set | Two extra knobs; must be re-measured, not assumed | The retrieval scenario: compare the per-category metrics before and after |
| A4 | **Transcript drill-down anchors** | memsearch L3 (`<!-- session:<id> turn:<uuid> -->` anchors + raw JSONL parse) | L0 transcript capture into `transcripts/`; the capture exists, the drill-down does not | *Observed*: a summarised session loses the exact commands that were run | Write anchors into the consolidated Markdown and add a `memory transcript <session> --turn <id>` path that restores the original tool calls | An agent can recover the exact command instead of a paraphrase of it | Anchor format becomes a compatibility surface | A new optional case: write a summary with an anchor, then recover the original turn through the public API |
| A5 | **Deletion-proof by construction: assert "index equals disk" after arbitrary edits** | EverOS `test_cascade_projection_stateful.py` (Hypothesis `RuleBasedStateMachine`) | seven fixed invariant laws in [`tests/invariants.py`](../tests/invariants.py) | *Observed*: the laws are checked on fixed scenarios, not on generated edit sequences | Add a stateful property test that applies arbitrary appends, edits, deletions and re-syncs and asserts Markdown↔SQLite parity each time | Finds sync bugs that fixed cases miss; matches the invariant that matters most | Slower CI; needs a deterministic clock | The invariant oracle itself — this is a test-quality change, not an engine change |

### 9.2 Measure before deciding

| # | Item | Peer evidence | Why it is not decided | What would settle it |
|---|---|---|---|---|
| M1 | **Deduplicate identical content on add** | xerj `dedup` probe (opt-in, cosine ≥ 0.95, skips the write) | Our deliberate review gate and soft/hard deletion differences are *product policy*, not defects. This repository currently stores two identical records as two records. | Decide after measuring how often real sessions produce near-duplicates, and whether a probe (semantic) or an exact-hash collapse (cheap, safe) is the right mechanism. Both change write-path semantics and the `duplicate_content_is_collapsed` capability. |
| M2 | **Perspective-indexed memory (who believes what)** | honcho `(observer, observed, workspace)` collections | Storing provenance separately from the record is a data-model change with a large blast radius. | A prototype that attaches an `observed_by` list to records and measures whether conflicting sources become visible. |
| M3 | **Erase-by-cascade across derived stores** | semantica `ErasureCoordinator` (vectors + memory + graph) | We have one store; the cascade question only arises if a vector index or graph tables gain independent lifetimes. | Revisit when the vector store gains its own lifecycle. |
| M4 | **Semantic dedup as a *retrieval* filter** | xerj / memsearch over-fetch + rerank | Requires a reranker we do not ship; memsearch's own ONNX path needs a ~570 MB download. | The retrieval benchmark already provides the metric machinery; add a rerank leg as an experiment and compare nDCG@10. |
| M5 | **Adaptive RRF k** | cognee `rrf_k = max(30, min(60, 20 + 2k))` | Plausible, but the fixed `k=60` is the RRF convention; changing it needs a reason and a measurement. | Per-category metrics on the shared corpus with `k` swept. |

### 9.3 Explicitly out of scope for this tier

These are headline features of several peers that the shared store tests do
**not** evaluate, and that this comparison therefore does not judge:

* LLM-based extraction and consolidation quality (MiroFish, cognee, memU,
  EverOS, honcho, Memori) — needs a provider and a quality corpus;
* multimodal memory — none of the eleven clones in this tier stores images or
  audio as first-class memories, and none was exercised;
* theory-of-mind / perspective modelling (honcho) — not measured;
* cloud-scale serving and multi-tenant operations (supermemory, honcho,
  cognee's enterprise backends) — needs provisioned infrastructure;
* hosted-memory-service economics (supermemory) — not measurable from a
  clone.

---

## 10. Limits of this measurement

* **Small synthetic corpus.** 40 records and 24 queries on one machine. It is
  a local starting scorecard, not LoCoMo, not production QA accuracy, not
  neural retrieval quality, and not a published performance claim.
* **No cross-engine latency comparison.** Only the native engine runs
  in-process; Xerj is measured over loopback HTTP; Tigerless and Semantica
  run in their own interpreters. The latency columns describe each engine's
  own cost, not a ranking.
* **No vector legs.** The native run is `native-no-vectors`; Tigerless runs
  `vector_enabled=False`; Xerj's main run is lexical-only with `semantic` and
  `hybrid` explicitly off; Semantica runs without a vector store. Dense
  retrieval quality is therefore *not measured* here for any engine.
* **Capability ≠ quality.** An `unsupported` row means the engine does not
  have the feature, not that it does the job badly. A project with fewer
  capabilities can be the better product.
* **Provider paths unmeasured.** The eight projects that were not executed
  here were not benchmarked because their documented quality path needs
  credentials, model downloads or a service stack — not because they cannot
  run offline at all. memsearch in particular runs its *test suite* fully
  offline; it is its *retrieval quality* that needs a model.
