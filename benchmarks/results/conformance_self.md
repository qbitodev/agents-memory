# Memory conformance and retrieval comparison

- Generated: `2026-12-28T19:24:15+00:00`
- Invocation: `python -m conformance --adapter agent-memory --suite all --report benchmarks/results/conformance_self.md`
- Machine: Python 3.12.16 on Windows 11 (AMD64)
- Fixture: `memory-comparison` sha256 `40e28c362b0f48099c869c9aab7109d65f10ee12310c08038a292c27a9f565b9`, 40 records, 24 queries

## Projects

| Project | Revision | Tier | Adapter | Result | Notes |
|---|---|---|---|---|---|
| agents-memory (this repository) | `89f18d159f1e` | executable | agent-memory | 16 passed / 0 failed / 0 unsupported | Markdown is canonical, SQLite (FTS5 + vector + entity graph) is a rebuildable index; hybrid retrieval fused with RRF; project/global scopes; trust and quarantine; reviewed corrections; TTL; progressive disclosure l0/l1/l2; temporal links; MCP server; snapshots. |
| agent-memory (Tigerless) | `75531cddfd22` | executable | tigerless-agent-memory | not executed in this run | Zero-dependency Python core with a Markdown truth store, a SQLite search projection, BM25 lexical recall with optional dense fusion, validity intervals, abstract/outline/full disclosure levels and sleep-time consolidation. Its distribution also imports as `agent_memory`, so it must run in a separate interpreter. Its namespace isolation in this suite is *physical store isolation* (two separately initialised store roots), not a built-in tenancy feature. |
| Semantica | `d2a27daa1c2e` | executable | semantica | not executed in this run | Graph-native context infrastructure: causal/temporal graphs, provenance and trust tiers, erasure receipts. The benchmarked `AgentMemory` mode is the in-memory short-term store with a native keyword fallback; its vector and graph backends stay unconfigured on purpose. |
| Xerj | `b220fc305455` | executable | xerj | not executed in this run | Native Rust search engine with an Elasticsearch-compatible REST surface and an agent-memory API (`/_memory/{namespace}`) over BM25 recall, opt-in server-side semantic recall and opt-in RRF/linear hybrid fusion. |
| Memsearch | `65d8b220d426` | not_benchmarked_in_this_tier | — | not benchmarked in this tier | Retrieval quality depends on an embedding model and an optional cross-encoder reranker that must be downloaded; the local run would measure model availability rather than the engine. |
| memU | `29ff9d6c8cde` | not_benchmarked_in_this_tier | — | not benchmarked in this tier | The core is embedding-only: without a provider or a downloaded model there is no retrieval to compare, and the shipped fake-provider tests would measure the fixture rather than the engine. |
| Cognee | `525b1d1179c5` | not_benchmarked_in_this_tier | — | not benchmarked in this tier | The cognify pipeline needs its graph/vector storage stack and, for the documented quality path, LLM extraction with provider credentials; neither is available in a credential-free local run. |
| MiroFish | `7657031ac011` | not_benchmarked_in_this_tier | — | not benchmarked in this tier | It is a simulation application whose memory backend is Zep Cloud; without a Zep account there is no local memory engine to exercise. |
| Supermemory | `16ed414e0e0c` | not_benchmarked_in_this_tier | — | not benchmarked in this tier | This clone carries the middleware, MCP and SDK surfaces plus the memory graph/version schemas, but the memory engine itself lives in an external service that is not part of the clone. |
| EverOS | `962c63eeaae5` | not_benchmarked_in_this_tier | — | not benchmarked in this tier | Its evolution and extraction paths are driven by an LLM provider; the shipped fake-LLM tests would measure the fixture, not the engine. |
| Honcho | `12fd092213b6` | not_benchmarked_in_this_tier | — | not benchmarked in this tier | The observer/observed model, derived representations and dialectic retrieval require the PostgreSQL + Redis stack and provider access; none of that is provisioned for a credential-free local run. |
| Memori | `574b1ea3e876` | not_benchmarked_in_this_tier | — | not benchmarked in this tier | Its retrieval path needs the provider-interception stack and the embedding provider; the LoCoMo evaluation additionally needs model access and a dataset that is not present in the clone. |

## Capability matrix

| Project | add | dedupe | delete | filter | markdown_source | metadata | namespace | persist | progressive_disclosure | redaction | reviewed_update | search | update |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| agents-memory (this repository) | yes | yes | yes | yes | yes | yes | yes | yes | yes | yes | yes | yes | yes |

## Conformance matrix

| Case | agent-memory |
|---|---|
| added_record_is_retrievable | pass |
| search_is_case_insensitive | pass |
| relevant_outranks_unrelated | pass |
| limit_is_respected | pass |
| repeated_read_preserves_record | pass |
| deleted_record_is_not_returned | pass |
| delete_unknown_id_is_harmless | pass |
| updated_record_replaces_content | pass |
| records_survive_restart | pass |
| namespaces_are_isolated | pass |
| metadata_filter_narrows_results | pass |
| duplicate_content_is_collapsed | pass |
| reviewed_update_requires_approval | pass |
| secret_shaped_content_is_redacted | pass |
| record_is_readable_as_markdown | pass |
| compact_view_omits_full_body | pass |

| Project | passed | failed | unsupported | status |
|---|---|---|---|---|
| agents-memory (this repository) | 16 | 0 | 0 | passed |

## Retrieval quality

Metrics are macro-averaged over the answerable queries only; the unanswerable queries are reported separately as an abstention measurement. This is a small local synthetic corpus, not a production accuracy claim.

| Engine | mode | Hit@1 | Hit@5 | Hit@10 | Recall@5 | Recall@10 | Precision@5 | Precision@10 | MRR@10 | nDCG@10 | empty-result rate |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| agents-memory (this repository) | native-no-vectors | 0.950 | 1.000 | 1.000 | 0.925 | 0.975 | 0.230 | 0.130 | 0.975 | 0.946 | 0.000 |

### Latency (measured inside the engine's own worker process)

| Engine | insertion (s) | index (s) | cold p50 (ms) | cold p95 (ms) | warm p50 (ms) | warm p95 (ms) |
|---|---|---|---|---|---|---|
| agents-memory (this repository) | 0.771 | 0.009 | 8.652 | 10.602 | 8.148 | 10.787 |

Xerj's numbers are loopback-client latency against an HTTP server; they are not comparable with in-process Python timings.

## Execution identity

| Engine | module origin | distribution |
|---|---|---|
| agents-memory (this repository) | `<repo>\src\agent_memory\__init__.py` | agent-memory 0.4.0 |

