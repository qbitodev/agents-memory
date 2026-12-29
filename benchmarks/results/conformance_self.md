# Memory conformance and retrieval comparison

- Generated: `2026-12-29T17:46:56+00:00`
- Invocation: `python -m conformance --all --suite all --json --repos-root <peers-root> --peer-python tigerless-agent-memory=<peers-root>/.venvs/tigerless/Scripts/python.exe --peer-python semantica=<peers-root>/.venvs/semantica/Scripts/python.exe --xerj-binary <peers-root>/xerj/engine/target/release/xerj.exe --report benchmarks/results/conformance_self.json`
- Machine: Python 3.12.16 on Windows 11 (AMD64)
- Fixture: `memory-comparison` sha256 `40e28c362b0f48099c869c9aab7109d65f10ee12310c08038a292c27a9f565b9`, 40 records, 24 queries

## Projects

| Project | Revision | Tier | Adapter | Result | Notes |
|---|---|---|---|---|---|
| agents-memory (this repository) | `dbbb6b5ec324` | executable | agent-memory | 16 passed / 0 failed / 0 unsupported | Markdown is canonical, SQLite (FTS5 + vector + entity graph) is a rebuildable index; hybrid retrieval fused with RRF; project/global scopes; trust and quarantine; reviewed corrections; TTL; progressive disclosure l0/l1/l2; temporal links; MCP server; snapshots. |
| agent-memory (Tigerless) | `75531cddfd22` | executable | tigerless-agent-memory | 12 passed / 0 failed / 4 unsupported | Zero-dependency Python core with a Markdown truth store, a SQLite search projection, BM25 lexical recall with optional dense fusion, validity intervals, abstract/outline/full disclosure levels and sleep-time consolidation. Its distribution also imports as `agent_memory`, so it must run in a separate interpreter. Its namespace isolation in this suite is *physical store isolation* (two separately initialised store roots), not a built-in tenancy feature. |
| Semantica | `d2a27daa1c2e` | executable | semantica | 8 passed / 0 failed / 8 unsupported | Graph-native context infrastructure: causal/temporal graphs, provenance and trust tiers, erasure receipts. The benchmarked `AgentMemory` mode is the in-memory short-term store with a native keyword fallback; its vector and graph backends stay unconfigured on purpose. |
| Xerj | `b220fc305455` | executable | xerj | 9 passed / 0 failed / 7 unsupported | Native Rust search engine with an Elasticsearch-compatible REST surface and an agent-memory API (`/_memory/{namespace}`) over BM25 recall, opt-in server-side semantic recall and opt-in RRF/linear hybrid fusion. |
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
| Semantica | yes | no | yes | no | no | yes | no | no | no | no | no | yes | yes |
| agent-memory (Tigerless) | yes | no | yes | no | yes | no | yes | yes | yes | no | no | yes | yes |
| Xerj | yes | no | yes | no | no | yes | yes | yes | no | no | no | yes | no |

## Conformance matrix

| Case | agent-memory | semantica | tigerless-agent-memory | xerj |
|---|---|---|---|---|
| added_record_is_retrievable | pass | pass | pass | pass |
| search_is_case_insensitive | pass | pass | pass | pass |
| relevant_outranks_unrelated | pass | pass | pass | pass |
| limit_is_respected | pass | pass | pass | pass |
| repeated_read_preserves_record | pass | pass | pass | pass |
| deleted_record_is_not_returned | pass | pass | pass | pass |
| delete_unknown_id_is_harmless | pass | pass | pass | pass |
| updated_record_replaces_content | pass | pass | pass | n/a |
| records_survive_restart | pass | n/a | pass | pass |
| namespaces_are_isolated | pass | n/a | pass | pass |
| metadata_filter_narrows_results | pass | n/a | n/a | n/a |
| duplicate_content_is_collapsed | pass | n/a | n/a | n/a |
| reviewed_update_requires_approval | pass | n/a | n/a | n/a |
| secret_shaped_content_is_redacted | pass | n/a | n/a | n/a |
| record_is_readable_as_markdown | pass | n/a | pass | n/a |
| compact_view_omits_full_body | pass | n/a | pass | n/a |

| Project | passed | failed | unsupported | status |
|---|---|---|---|---|
| agents-memory (this repository) | 16 | 0 | 0 | passed |
| Semantica | 8 | 0 | 8 | passed |
| agent-memory (Tigerless) | 12 | 0 | 4 | passed |
| Xerj | 9 | 0 | 7 | passed |

## Retrieval quality

Metrics are macro-averaged over the answerable queries only; the unanswerable queries are reported separately as an abstention measurement. This is a small local synthetic corpus, not a production accuracy claim.

| Engine | mode | Hit@1 | Hit@5 | Hit@10 | Recall@5 | Recall@10 | Precision@5 | Precision@10 | MRR@10 | nDCG@10 | empty-result rate |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| agents-memory (this repository) | native-no-vectors | 0.950 | 1.000 | 1.000 | 0.925 | 0.975 | 0.230 | 0.130 | 0.975 | 0.946 | 0.000 |
| Semantica | semantica-in-memory-keyword | 0.450 | 0.500 | 0.550 | 0.458 | 0.475 | 0.110 | 0.060 | 0.481 | 0.465 | 0.000 |
| agent-memory (Tigerless) | tigerless-lexical-no-vectors | 0.750 | 1.000 | 1.000 | 0.942 | 0.975 | 0.240 | 0.130 | 0.839 | 0.870 | 0.000 |
| Xerj | xerj-lexical-bm25 | 0.800 | 0.950 | 0.950 | 0.933 | 0.950 | 0.240 | 0.125 | 0.863 | 0.883 | 0.000 |

### Latency (measured inside the engine's own worker process)

| Engine | insertion (s) | index (s) | cold p50 (ms) | cold p95 (ms) | warm p50 (ms) | warm p95 (ms) |
|---|---|---|---|---|---|---|
| agents-memory (this repository) | 0.576 | 0.006 | 5.358 | 6.193 | 5.387 | 6.071 |
| Semantica | 0.004 | 0.000 | 0.076 | 0.170 | 0.070 | 0.152 |
| agent-memory (Tigerless) | 1.568 | 0.041 | 39.536 | 42.114 | 40.388 | 45.751 |
| Xerj | 0.615 | 0.000 | 15.260 | 28.255 | 15.478 | 16.377 |

Xerj's numbers are loopback-client latency against an HTTP server; they are not comparable with in-process Python timings.

## Execution identity

| Engine | module origin | distribution |
|---|---|---|
| agents-memory (this repository) | `<repo>\src\agent_memory\__init__.py` | agent-memory 0.4.0 |
| Semantica | `<peers-root>\.venvs\semantica\Lib\site-packages\semantica\__init__.py` | semantica 0.8.0 |
| agent-memory (Tigerless) | `<peers-root>\.venvs\tigerless\Lib\site-packages\agent_memory\core\store.py` | agent-memory-core 0.1.0 |
| Xerj | `—` | — |

