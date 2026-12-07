# Agent Memory

**Local-first, cross-session, cross-agent memory for coding agents.** One `memory` CLI and one MCP stdio server give `claude`, `codex`, `droid`, `omp`, `amp`, `opencode`, `kimi`, `devin` and MiniMax Code a shared long-term memory, built on canonical Markdown files and a rebuildable per-scope SQLite index (FTS5 + entity co-occurrence graph + local embeddings).

[![Python 3.11–3.13](https://img.shields.io/badge/python-3.11%E2%80%933.13-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-stdio%20server-purple)](#mcp-server)
[![Conformance](https://img.shields.io/badge/conformance-15%20passed%20%C2%B7%200%20failed-brightgreen)](#how-it-compares)

- **Markdown is the source of truth; SQLite is a derived, rebuildable index.** Every memory is a human-readable `.md` file you can `cat`, `grep`, and review with `git diff`.
- **No daemon, no Docker, no dedicated memory LLM, no API key.** One local process per agent session; consolidation rides on the agent you already run.
- **Human-gated promotion.** Nothing overwrites `core.md` or a `verified` memory without `memory review`.

## Why Agent Memory

| | |
|---|---|
| **Files you can read** | Memories are Markdown with YAML frontmatter under `.agent-memory/memories/`. Delete `memory.db` and `memory sync --rebuild` restores everything from the files. |
| **Hybrid retrieval that runs offline** | FTS5 BM25 + entity graph + local vectors + one memory-link hop, fused with RRF and a deterministic rerank. Works with no provider key; `fastembed` is optional. |
| **Corrections that respect review** | Same-ID amendments with revision history, supersession with predecessor retirement, and pending proposals for anything `verified` or core-backed. |
| **Safety on every ingress route** | Secret redaction before anything touches disk, a dependency-free poisoning scanner, staged quarantine and payload-bound approval. |
| **Two isolated scopes** | `<repo>/.agent-memory/` (committable) and `~/.agent-memory/`, each its own SQLite file. Reads cover both, writes pick one. |
| **One install for every agent** | `memory install` wires the MCP server and `SessionStart` / `Stop` hooks into nine agents' own config dialects, idempotently and with backups. |
| **Progressive disclosure** | `l0` / `l1` / `l2` tiers and line slicing keep session-start bundles inside a token budget. |
| **Operable** | Immutable snapshots, a read-only six-category `memory doctor`, TTL and `memory gc`, literal `memory grep` over the canonical files. |

## Features at a glance

| Area | What you get |
|---|---|
| Storage | Canonical Markdown + SQLite WAL index (`memories`, FTS5, entity graph, vectors, links, categories); atomic writes; `(path, mtime, sha256)` sync picks up hand edits, `rm` and `git pull` |
| Memory model | L0 transcripts → L1 atoms → L2 scenarios and skills → L3 `core.md`; semantic, episodic and procedural (skill) records |
| Retrieval | Hybrid FTS + entity + vector + link hop, RRF (`k = 60`), project-scope boost, composable JSON filters, category subtrees, `--as-of` reads, `l0`–`l2` tiers |
| Lifecycle | Agent-driven consolidation, lazy merge (cosine ≥ 0.88 / Jaccard ≥ 0.75), amendments, supersession, disputes, TTL/expiry, decay archival, async Stop-hook queue |
| Skills | `SKILL.md` procedural memories with optional `check.sh`, self-healing `memory evolve-skill` patches |
| Safety | Secret redaction, provenance trust (`user`, `verified_agent`, `transcript`, `untrusted`), ingress scanner, staging, payload-bound review |
| Interfaces | 30 CLI subcommands, 12 MCP tools, lifecycle hooks, `TranscriptWatcher` fallback |
| Maintenance | Snapshots with preview and safety backup, `memory doctor [--fix]`, git-backed `memory remote-sync`, `memory graph` link inspection |
| Quality | 500+ flat pytest tests, a 7-law invariant oracle, strict mypy, import-linter contracts, security review and a coverage gate in one local quality gate |

## How it compares

We reviewed eleven open-source memory projects from source and ran a shared behavioural contract and a shared retrieval benchmark against every engine that runs locally without credentials or model downloads. The full source-cited review is [docs/MEMORY_PROJECT_COMPARISON.md](docs/MEMORY_PROJECT_COMPARISON.md); the raw report is [benchmarks/results/memory_comparison.md](benchmarks/results/memory_comparison.md).

### Feature matrix

`yes` = implemented in the clone; `partial` = present with narrower semantics; `—` = absent; `n/v` = not verified in source. Product features, read from source at the revisions in the comparison doc.

| Project | Markdown truth | No provider key | Hybrid (RRF) | Reviewed corrections | Trust / quarantine | Redaction on write | Progressive disclosure | MCP |
|---|---|---|---|---|---|---|---|---|
| **agents-memory (this repo)** | **yes** | **yes** | **yes** | **yes** | **yes** | **yes** | **yes (l0/outline/l1/l2)** | **yes** |
| [agent-memory (Tigerless)](https://github.com/tigerless-labs/agent-memory) | yes | yes | yes | — (applies immediately) | — | partial (archives/traces) | yes | yes |
| [xerj](https://github.com/xerj-org/xerj) | — | yes | yes (rrf/linear) | — | — | n/v | — | yes |
| [memsearch](https://github.com/zilliztech/memsearch) | yes | — | yes | — | — | n/v | yes (L1/L2/L3) | yes (plugins) |
| [EverOS](https://github.com/EverMind-AI/EverOS) | yes | partial | yes | — | — | n/v | — | n/v |
| [semantica](https://github.com/semantica-agi/semantica) | — | partial | yes | — | yes | n/v | — | n/v |
| [cognee](https://github.com/topoteretes/cognee) | — | partial | yes (adaptive k) | — | — | n/v | — | yes |
| [honcho](https://github.com/plastic-labs/honcho) | — | — | yes | — | yes | n/v | n/v | n/v |
| [Memori](https://github.com/MemoriLabs/Memori) | — | — | yes | — | n/v | n/v | n/v | n/v |
| [memU](https://github.com/NevaMind-AI/memU) | — | — | — | — | — | n/v | n/v | n/v |
| [supermemory](https://github.com/supermemoryai/supermemory) | — | — | n/v | n/v | n/v | n/v | n/v | yes |
| [MiroFish](https://github.com/666ghj/MiroFish) | — | — | n/v | — | — | n/v | — | — |

### Measured head-to-head

Four engines ran locally on the same 16-case behavioural contract and the same 40-record / 24-query retrieval corpus (lexical mode, no dense leg for any engine). Latest run: 2026-11-19, this repo at `fd64c23`.

| Engine | Contract cases passed | Hit@1 | Recall@5 | MRR@10 | nDCG@10 |
|---|---|---|---|---|---|
| **agents-memory (this repo)** | **15 / 16** | **0.950** | 0.925 | **0.975** | **0.946** |
| Xerj | 9 / 16 | 0.800 | 0.933 | 0.863 | 0.883 |
| agent-memory (Tigerless) | 12 / 16 | 0.750 | **0.942** | 0.839 | 0.870 |
| Semantica (in-memory mode) | 8 / 16 | 0.450 | 0.458 | 0.481 | 0.465 |

No engine failed a case: the gaps are capabilities an engine does not have. Three cases only this repository passes: `metadata_filter_narrows_results`, `reviewed_update_requires_approval` and `secret_shaped_content_is_redacted`. The corpus is small and synthetic, so treat it as a local scorecard, not a production accuracy claim.

### Where peers are ahead

- **Erasure receipts and audit trails** — semantica ships erasure receipts, and honcho, cognee, Memori, EverOS and Tigerless keep provenance or access trails; `memory forget` keeps no receipt yet.
- **Duplicate collapse on write** — xerj can skip near-duplicate writes; this repository stores two identical adds as two records.
- **Abstention** — no engine, including this one, returns an empty result for an unanswerable query.
- **LLM-driven extraction, multimodal memory and hosted multi-tenant serving** — headline features of cognee, honcho, Memori, EverOS and supermemory that the shared suite does not measure.

These are tracked as the adoption shortlist in [docs/MEMORY_PROJECT_COMPARISON.md §9](docs/MEMORY_PROJECT_COMPARISON.md#9-prioritised-adoption-shortlist).

Reproduce the comparison with `.venv/bin/python -m conformance --adapter agent-memory`, or the full peer run in [§7.5](docs/MEMORY_PROJECT_COMPARISON.md#75-reproduction).

## What's new

Previously in v0.3.0:

- **Safety foundation** — inspectable provenance trust, a dependency-free poisoning scanner,
  staged quarantine on every ingress route, and payload-bound review approval for content and
  skill scripts. Trust is provenance, not authentication.
- **Retrieval and correction** — `l0`/`l1`/`l2` disclosure tiers, memory-content line slicing,
  same-ID amendments with canonical revisions and pending proposals, half-open as-of reads,
  authored memory-ID links, and embedding-derived automatic neighbors.
- **Maintenance** — immutable scoped snapshots with preview and safety backups, read-only
  six-category `memory doctor` with derived-only `--fix`, and opt-in managed steering rules
  (`memory install --rules`) for all nine adapters.

v0.4.0 adds (preserving previous behavior when the new options are omitted):

- **Composable filters** — `memory search --filter` (repeatable, AND-ed) and the `filters`
  argument of `memory_search` narrow results with a small JSON AST: `and`/`or`/`not`,
  field operators (`eq`, `ne`, `in`, `contains`, `gte`, `regex`, …), dotted metadata paths and
  `key=value` shorthand. Filtering happens after ranking, so it never changes scores.
- **Categories, metadata and TTL** — `memory add --category/--metadata/--expires-at/--ttl`
  label and expire records; an elapsed expiry makes a record ineligible everywhere and
  `memory gc` archives it. Both new fields are redacted, scanned and part of the
  payload-bound review fingerprint.
- **Self-edit** — the `memory_edit` and `memory_search_replace` MCP tools patch a record's
  fields or replace a literal pattern in its body through the same correction gates as
  `memory correct`, so approved content is never changed without review.
- **Async consolidation** — `memory hook --async-consolidation` queues the `stop` event and
  spawns a detached worker, so the hook returns immediately; the durable queue survives a
  failed spawn or a restart.
- **Temporal links** — supersession derives an `invalidates` edge, and a current search hides
  any record an active successor retired even when that record's own `superseded_by`
  frontmatter is stale. `--as-of` and `--include-archived` reads still return retired records.
- **Category namespace** — a `/` in a category makes it a path, so `memory add --category
  auth/oauth` files the record under `auth` too. `memory search --category auth` scopes to the
  whole subtree *before* ranking, so out-of-scope records can neither earn rank nor drag their
  neighbours in on a link hop, and `memory categories` lists the tree with direct and subtree
  counts.
- **Literal grep** — `memory grep <pattern>` (MCP `memory_grep`) searches the canonical Markdown
  itself, so a hand-edited file or a never-indexed scope is still answered. No ranking, no
  embeddings; every matched line is redacted again before it is printed.

Local-first behavior is unchanged: Markdown remains canonical, SQLite remains rebuildable,
and no daemon, network service, new mandatory package or GitHub automation is required. See
[CHANGELOG.md](CHANGELOG.md), [docs/ROADMAP.md](docs/ROADMAP.md) and
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Quickstart

```bash
# 1. Install (from a source checkout)
pip install -e .            # provides the `memory` CLI and the `agent-memory` / `agent-memory-mcp` MCP servers
pip install -e ".[vectors]" # optional: sqlite-vec + fastembed for vector search

# 2. Store your first memory (creates <repo>/.agent-memory/ on first write)
memory add "Always use pnpm instead of npx" --type semantic --scope project

# 3. Search across project + global scopes
memory search "package manager preference"

# 4. Generate the session-start bundle for a fresh agent session
memory session-start --task "Add rate limiting to the auth API"

# 5. Wire your agent in (MCP server + SessionStart/Stop hooks)
memory adapter-config claude-code   # or: codex | kimi | devin | omp | droid | amp | opencode

# 5b. Or wire every agent installed on this machine in one step
memory install
```

Global vs. project scope: project memories live in `<repo>/.agent-memory/` (committable via git), global memories in `~/.agent-memory/`. The same commands work against both; `--scope` selects the target for writes, and reads always cover both.

Cold start for an existing repo:

```bash
memory import-docs            # index README/CONTRIBUTING/AGENTS/ADR files
memory sync --rebuild         # force a full index rebuild from Markdown
memory eval                   # run the retrieval benchmark suite
```

## Architecture Overview

### Four-tier memory hierarchy (L0 → L3)

| Level | Content | Location | Retention |
|---|---|---|---|
| **L0** | Raw session transcripts (JSONL) | `transcripts/` | Rotated after 90 days |
| **L1** | Session-extracted atoms (episodic observations, provisional facts) | `memories/episodic/YYYY/MM/`, `memories/semantic/` | Indexed immediately as `provisional` |
| **L2** | Deduplicated scenarios and verified procedural skills | `memories/semantic/`, `memories/skills/<slug>/SKILL.md` | Lazy-merged, recall-reinforced |
| **L3** | Constitutional core memory | `memories/core.md` (≤ 20 lines per scope) | Permanent, human-gated |

### Dual-scope storage: Markdown + SQLite index

Each scope (`~/.agent-memory/` and `<repo>/.agent-memory/`) pairs canonical Markdown with a single `memory.db`:

```
.agent-memory/
├── memory.db                  # SQLite (WAL): memories, FTS5, file_index, entity_graph, vectors
├── config.yaml                # per-scope configuration
├── memories/                  # canonical source of truth (committable)
│   ├── core.md                # L3 core memory (≤ 20 lines)
│   ├── semantic/<id>.md       # semantic facts & L2 scenarios
│   ├── episodic/YYYY/MM/<id>.md
│   ├── skills/<slug>/SKILL.md # procedural skills (+ optional check.sh)
│   ├── staging/               # pending human review
│   └── archive/               # superseded / decayed records
├── working/<session>.json     # crash-recoverable session state
└── transcripts/<session>.jsonl
```

The SQLite index runs `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;` and reconciles `(rel_path, mtime_ns, sha256)` against `file_index` before reads, so manual edits, `rm`, and `git pull` are reflected automatically. Markdown writes are atomic (`tempfile` + `os.replace`).

### Hybrid retrieval

`query → sync check → understand → candidates → RRF fusion → deterministic rerank → budget`

- **FTS5 BM25** over summary/body/entities/rel_path (always on).
- **1-hop entity graph expansion** over the co-occurrence graph (`entity_graph`).
- **Bounded memory-link expansion:** up to five direct seeds per scope, three eligible authored/automatic neighbors per seed, and fifteen unique candidates per scope in exactly one hop. Historical (`--as-of`) reads omit current automatic edges.
- **Local vector search** (fastembed `BAAI/bge-small-en-v1.5`, ~33 MB, zero API keys; degrades to a deterministic hashing embedder offline).
- **Embedding-derived automatic neighbors:** up to three same-scope eligible neighbors that share a normalized entity/tag and reach embedding cosine ≥ 0.65, ordered by cosine then ID. Vectors carry content and effective backend/model/dimension/algorithm fingerprints, so stale, unknown or mixed-space vectors are refreshed or excluded instead of compared. Neighbor edges are derived; they never rewrite another memory's Markdown.
- **Reciprocal Rank Fusion** (`k = 60`) across channels, with a `1.15x` boost for project-scope over global-scope memories.
- **Deterministic rerank:** `rrf × type_prior × status_weight × recency_decay × (1 + 0.25·ln(1 + recall_count)) × 0.85^ignored_count`.
- Hard filters: `archived` / `staged` and superseded records never surface.

### 3-tier consolidation (no dedicated memory LLM required)

1. **Tier 1 — Agent-driven (default, zero extra LLM):** `memory_consolidate` returns the extraction prompt + JSON schema; the host agent distills its own warm context into ≤ 10 atoms, open loops, and `used | ignored | harmful` telemetry, and submits them back.
2. **Tier 2 — Headless agent CLI fallback (`Stop` hook, zero API keys):** invoke the user's already-authenticated agent CLI headlessly (e.g. `claude -p --model haiku`, `droid exec`), or leave the transcript queued for the next session.
3. **Tier 3 — Optional lite API / Ollama endpoint:** for silent background watcher mode or bulk cold-start imports.

Plus a deterministic heuristic extractor that always works offline. **L1 → L2 merging, retrieval, and L3 promotion are 100% deterministic (zero LLM calls):** cosine similarity ≥ 0.88 or entity+token Jaccard ≥ 0.75 lazily merges an atom into an existing record; contradictions against `provisional` records supersede cleanly, and against `verified` records land in `staging/` for `memory review`.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full data model, scoring formulas, and lifecycle gates, and [docs/ADAPTERS.md](docs/ADAPTERS.md) for per-agent setup.

## CLI Reference

Global flags: `--cwd <path>` (working-directory override) and `--json` (machine-readable output where supported).

The CLI has exactly 30 subcommands:

| # | Subcommand | Purpose |
|---|---|---|
| 1 | `memory search <query>` | Hybrid retrieval across project and global memories |
| 2 | `memory recall <entity>` | All active memories for an entity + 1-hop related entities |
| 3 | `memory add <content>` | Explicitly store a memory (`--agent`, `--session-id` recorded in provenance) |
| 4 | `memory forget <id>` | Delete a memory from Markdown and the SQLite index |
| 5 | `memory dispute <id> <reason>` | Challenge a memory and move it to staging for review |
| 6 | `memory consolidate` | Run L1 extraction / ingest atoms (`--agent`, `--open-loop`, `--open-loops-json`) |
| 7 | `memory telemetry` | Record recall outcomes (`--used`, `--ignored`, `--harmful`) |
| 8 | `memory review [action] [id]` | List, approve, or reject pending staging items |
| 9 | `memory sync` | Reconcile Markdown files with the SQLite index |
| 10 | `memory explain <id>` | Show provenance and the supersession chain |
| 11 | `memory session-start` | Generate the stratified session-start bundle |
| 12 | `memory gc` | Run decay archival and transcript rotation |
| 13 | `memory import-docs` | Cold-start import of repo README/CONTRIBUTING/AGENTS/ADR docs |
| 14 | `memory eval` | Run the retrieval benchmark suite |
| 15 | `memory adapter-config <agent>` | Generate MCP and hook config for an agent |
| 16 | `memory hook <event>` | Handle an adapter lifecycle hook event |
| 17 | `memory drill-down <id>` | Drill down from an L1/L2 memory into raw L0 transcript turns |
| 18 | `memory evolve-skill <skill>` | Stage or apply a self-healing v+1 skill patch with pitfalls |
| 19 | `memory import-transcripts [paths ...]` | Cold-start import historical coding-agent JSONL session transcripts |
| 20 | `memory install` | Wire the MCP server and lifecycle hooks into every detected agent config |
| 21 | `memory watch <dir>` | Poll agent transcript files into memory (universal fallback) |
| 22 | `memory uninstall` | Remove the MCP server and hooks from agent configs |
| 23 | `memory promote <id>` | Move a memory between project and global scope |
| 24 | `memory correct <target> [content]` | Amend a memory in place or supersede it with a new ID |
| 25 | `memory remote-sync` | Git-backed synchronization of canonical Markdown memories |
| 26 | `memory graph [id]` | Inspect scoped link edges, automatic neighbors and dangling links |
| 27 | `memory snapshot <create\|list\|diff\|restore>` | Immutable canonical snapshots with preview, safety backup and derived rebuild |
| 28 | `memory doctor [--fix]` | Read-only six-category diagnosis and conservative derived-only repair |
| 29 | `memory categories [prefix]` | List the category tree with direct and subtree counts |
| 30 | `memory grep <pattern>` | Literal or regex search over the canonical Markdown, no index |
| 31 | `memory export [--scope] [--output]` | Write a redacted JSONL bundle of active memories |
| 32 | `memory import <bundle> [--scope]` | Re-add a bundle through the add path (redacted, scanned, deduplicated) |
| 33 | `memory stats [--scope] [--stale-days N]` | Counts by type/level/status/category, expired/stale/staged/near-duplicate health, recall used-rate |

### `memory search <query>`

Hybrid retrieval across project and global memories.

```bash
memory search "how do we run database migrations?"
memory search "auth" --type semantic --scope project --limit 5
memory search "auth" --as-of 2026-03-01 --include-archived
memory search "auth" --tier l0       # compact abstract + identity only
memory search "auth" --tier l1       # bounded overview + entities/anchors
memory search "auth" --tier l2       # full selected memory content
memory --json search "auth" --limit 5   # --json is a global flag: place it before the subcommand
```

```bash
memory search "auth" --filter '{"type": "semantic", "status": "verified"}'
memory search "auth" --filter '{"metadata.env": "prod"}' --filter '{"categories": {"contains": "security"}}'
memory search "auth" --filter '{"or": [{"type": "semantic"}, {"level": "L3"}]}'
```

Options: `--type {semantic,episodic,procedural}`, `--scope {project,global,all}` (default `all`), `--limit N` (default 8), `--as-of <ISO-date>`, `--filter <json|key=value>` (repeatable, AND-ed), `--category <path>`, `--include-archived`, `--tier {l0,l1,l2}`.

`--category` is a namespace *scope* rather than a filter: `auth` also covers `auth/oauth`, because a `/` in a category makes it a path. It is resolved from the derived `memory_categories` index and applied *before* ranking and before link expansion picks its seeds, so a scoped search never spends rank on records it will discard. An unknown path scopes to nothing instead of silently matching everything — a typo narrows, it never widens.

```bash
memory search "token rotation" --category auth
memory search "token rotation" --category auth/oauth   # exact node only
memory categories                    # the whole namespace, with counts
memory categories auth               # just the auth subtree
```

`--filter` accepts a JSON object or a bare `key=value` string, and repeated flags are AND-ed. Supported combinators are `and`/`or`/`not` (aliases `$and`/`$or`/`$not`, `all`/`any`/`none`); field conditions accept equality shorthand, operator dicts (`eq`, `ne`, `in`, `nin`, `contains`, `gt`, `gte`, `lt`, `lte`, `exists`, `startswith`, `endswith`, `regex`), dotted paths (`metadata.env`) and metadata shorthand (`{"metadata": {"env": "prod"}}`). Filters are applied after ranking and only narrow a result set.

Omitted `--tier` keeps the legacy output: text is the compact injection format and JSON is summary-only. Disclosure tiers are independent of the record's `L0`-`L3` distillation level and never change eligibility. `l0` returns a derived compact abstract and identity (no body), `l1` a deterministic bounded overview with available entities/anchors and an explicit truncation marker, and `l2` the full selected revision's redacted content (never embedded revision history or a pending proposal).

### `memory recall <entity>`

All active memories for an entity, plus 1-hop related entities from the co-occurrence graph.

```bash
memory recall "path:src/auth/jwt.py"
memory recall "topic:auth" --limit 10
memory recall "topic:auth" --tier l2
```

Options: `--limit N` (default 20), `--tier {l0,l1,l2}`. Omitted `--tier` preserves the legacy text and JSON shapes.

### `memory add <content>`

Explicitly store a memory. `user-stated` confidence indexes as `verified`; `agent-inferred` indexes as `provisional`; procedural content becomes a staged skill. Direct writes carry `trust=user` by default. A scanner-positive payload (prompt injection, exfiltration, destructive commands, hidden or encoded instructions) is saved as `staged` for `memory review` instead of being indexed as active memory, and the output reports `quarantined` with stable finding codes.

```bash
memory add "Always run pnpm dlx instead of npx" --type semantic --scope project
memory add "Fixed EADDRINUSE by freeing port 8080" --type episodic --entity path:src/server.py
memory add "Always use .venv/bin/pytest" --agent droid --session-id ses_8f3a
memory add "Docs mirror is canonical" --trust verified_agent
```

```bash
memory add "Deploys need a change ticket" --category deploy --category policy
memory add "Staging profile is active" --metadata '{"env": "staging", "team": "core"}'
memory add "Sprint-42 spike notes" --ttl 30d
memory add "Incident follow-up" --expires-at 2026-12-01T00:00:00Z
```

Options: `--type {semantic,episodic,procedural}` (default `semantic`), `--scope {project,global}` (default `project`), `--confidence {user-stated,agent-inferred,verified}` (default `user-stated`), `--trust {user,verified_agent}` (default `user`; provenance metadata, not authentication), `--entity <entity>` (repeatable), `--category <category>` (repeatable, order-preserving dedupe), `--metadata <json-object>`, `--expires-at <ISO-timestamp>`, `--ttl {session,30d,90d,permanent,Nd}` (default `permanent`), `--agent <agent>` (default `cli`), `--session-id <session>` (default `manual`). `--agent` and `--session-id` are recorded in the memory's provenance.

`--metadata` must be a JSON object and `--category` may repeat. Both are redacted before storage, covered by the poisoning scanner, and part of the payload-bound review fingerprint, so a meaningful edit restages a reviewed record instead of silently changing approved content. An elapsed `--expires-at` or `--ttl` makes the record ineligible for retrieval, session bundles, skill matching and the graph endpoints; `memory gc` then archives it.

### `memory correct <target> [content]`

Correct an existing memory. `target` is an exact memory ID or a query that matches exactly one active memory; the command never guesses from a ranked result list. `--mode amend` (default) keeps the ID and appends the previous content to canonical revision history. `--mode supersede` creates a new ID and retires the predecessor only when the replacement is accepted.

```bash
memory correct mem_01J8Z... "Always run .venv/bin/python -m pytest"
memory correct "pytest guidance" --summary "Run pytest from the venv" --reason "clarify tooling"
memory correct mem_01J8Z... "Use canary deploys" --mode supersede --reason "new rollout policy"
memory correct mem_01J8Z... "Docs mirror is canonical" --scope global --agent droid --session-id ses_8f3a
```

Options: `--mode {amend,supersede}` (default `amend`), `--scope {project,global}` (default: resolve across scopes), `--summary` / `--body` (alternative to positional content), `--entity <entity>` (repeatable; omitted preserves the target's entities), `--category <category>` (repeatable; omitted preserves the target's categories), `--metadata <json-object>` (omitted preserves the target's metadata), `--reason`, `--actor` (default `user`), `--agent` (default `cli`), `--session-id` (default `manual`), `--trust {user,verified_agent}` (default `user`; never upgrades the target's provenance).

Ambiguous queries, a cross-scope ID collision without `--scope`, and an unavailable explicit project scope fail without changing canonical content. A clean provisional target is amended immediately. `verified` targets, core-backed records, previously reviewed payloads, and scanner-positive corrections become a `pending_amendment` listed by `memory review`; rejecting it keeps the approved content. A gated supersede replacement likewise leaves the predecessor active until approval.

### `memory forget <id>`

Delete a memory by ID from both the Markdown store and the SQLite index.

```bash
memory forget mem_01J8Z...
```

### `memory dispute <id> <reason>`

Challenge an inaccurate or harmful memory — demotes it immediately to `staging/` for review.

```bash
memory dispute mem_01J8Z... "Migrated from pnpm to bun"
```

### `memory consolidate`

Run L1 extraction on a session transcript. Dual-mode: prints the extraction prompt/schema, or ingests supplied atoms + telemetry; runs the headless fallback extractor when no atoms are given.

```bash
memory consolidate --schema-only
memory consolidate --session-id ses_8f3a --atoms-json '[{"type":"semantic","summary":"...","confidence":"agent-inferred"}]'
memory consolidate --session-id ses_8f3a --telemetry-json '[{"memory_id":"mem_...","label":"used"}]'
memory consolidate --session-id ses_8f3a --agent droid --open-loop "Add rate limiting to auth API" --atoms-json '[{"type":"semantic","summary":"...","confidence":"agent-inferred"}]'
```

Options: `--session-id S` (default `default`), `--agent A` (default `cli`, recorded in each atom's provenance), `--scope {project,global}`, `--atoms-json JSON` (a list of atoms, or a full Tier-1 payload object with `atoms` / `open_loops` / `telemetry` keys), `--telemetry-json JSON`, `--open-loops-json JSON` (list of strings), `--open-loop <loop>` (repeatable), `--schema-only`.

Open loops and telemetry are resolved in this order: `--open-loops-json` / `--telemetry-json` win outright (a repeated `--open-loop` alongside `--open-loops-json` is ignored); otherwise the repeated `--open-loop` values are used; otherwise the `open_loops` / `telemetry` keys of a full Tier-1 payload passed via `--atoms-json` are used. When none of them is given, the deterministic fallback extractor runs on the transcript.

### `memory telemetry`

Record recall-outcome telemetry (`used` / `ignored` / `harmful`) for memories — increments their recall counters and `last_recalled_at`, and promotes records that cross the L3 recall threshold.

```bash
memory telemetry --session-id ses_8f3a --used mem_01J8Z... --used mem_01K2M...
memory telemetry --session-id ses_8f3a --ignored mem_01J8Z...
```

Options: `--session-id S` (default `default`), `--scope {project,global}` (default `project`), `--used <id>` / `--ignored <id>` / `--harmful <id>` (repeatable), `--telemetry-json JSON` (list of `{memory_id, outcome, reason}`).

### `memory review [action] [id]`

List, approve, or reject pending items in `staging/` (L3 promotions, new skills, disputes, contradictions).

```bash
memory review list
memory review approve mem_01J8Z... --core   # also append a bullet to core.md
memory review reject mem_01J8Z...
```

Arguments: `action` (`list` | `approve` | `reject`, default `list`), optional `id`. Options: `--core`, `--scope {project,global}`.

### `memory sync`

Reconcile `memories/` Markdown files with the SQLite index.

```bash
memory sync
memory sync --rebuild
```

Options: `--rebuild` (force full index rebuild).

### `memory remote-sync`

Synchronize canonical Markdown memories (`memories/`, `config.yaml`, `.gitignore`) across machines via Git and rebuild the local SQLite index (`memory.db`, `working/`, and `transcripts/` remain machine-local via `.gitignore`).

```bash
memory remote-sync --scope global --init --remote-url git@github.com:me/agent-memory-global.git
memory remote-sync --scope global
memory remote-sync --scope project --message "chore(memory): sync project memories"
```

Before pulling into an existing Git worktree, remote sync checks tracked files. If any are modified, it returns `dirty_worktree` with the changed paths and leaves both the files and HEAD untouched. Commit or stash tracked changes first. Remote sync never uses a forced checkout.

Options: `--scope {project,global}` (default `global`), `--remote <name>` (default `origin`), `--branch <name>` (default current `HEAD` branch or `main`), `--remote-url <url>`, `--init`, `-m`/`--message <text>`, `--no-pull`, `--no-push`.

### `memory graph [id]`

Inspect the derived memory-link graph without editing canonical Markdown. With an ID, each node reports `scope`, `type`, `status`, `level`, `summary`, `pending`, `has_history`, the effective embedding `space`, incoming/outgoing `edges`, `dangling` authored links, automatic-neighbor `recommendations`, and bounded authored `evolution` history. Edges carry `direction`, `relation`, `origin` (`explicit`/`automatic`), `via`, automatic `score`/`backend` identity and `dangling`. Without an ID, the command returns per-scope edge/origin counts and dangling authored links.

```bash
memory graph mem_01J8Z...
memory --json graph mem_01J8Z... --scope project --direction both
memory graph --scope project
```

Options: `--scope {project,global,all}` (default `all`), `--direction {in,out,both}` (default `both`).

Authored links live in the canonical `links`/`evolution` frontmatter or as `[[memory-id]]` wikilinks. Automatic neighbors are derived from compatible local embeddings plus a shared normalized entity/tag. Dangling authored targets stay inspectable but are never traversed. An explicit project scope with no configured project vault returns `project_scope_unavailable` rather than falling back to global.

`--record-recommendations` is the one explicit write: it appends at most three redacted automatic-neighbor recommendations to the inspected record's own `evolution` history. Neighbor files, authored links and unrelated records are never modified, and plain reads, syncs and rebuilds do not author history.

### `memory categories [prefix]`

List the derived category namespace: every path, its depth, how many records are filed directly at it and how many are anywhere inside it. With a `prefix`, only that subtree is listed.

```bash
memory categories
memory categories auth
memory categories auth --scope project --json
```

A `/` in a category makes it a path, so `--category auth/oauth` on `memory add` files the record at the `oauth` node *and* registers the `auth` ancestor. The canonical frontmatter keeps exactly what you typed; the ancestors are derived. Casing is preserved on disk and ignored when matching, so `Auth/OAuth` and `auth/oauth` are the same node.

### `memory grep <pattern>`

Search the canonical memory Markdown for a literal (or `--regex`) pattern and report `memory_id:line:` matches. Unlike `memory search` this reads the files on disk: no ranking, no embeddings, no eligibility filtering, and a scope that was never synced is still searched. Matched lines are redacted before they are printed.

```bash
memory grep "pnpm dlx"
memory grep "HS256" --ignore-case --context 2
memory grep 'error_class: port-conflict' --regex
memory grep "RS256" --scope project --json
```

Options: `--scope {project,global,all}` (default `all`), `--regex`, `--ignore-case`, `--context N` (max 5 lines each side), `--limit N` (default 200, capped at 200). Regex mode rejects nested variable-length repetitions such as `^(a+)+$`, caps pattern and line lengths, and stops after a bounded scan. `truncated` in the JSON output reports whether a cap was reached, so a bounded answer is never mistaken for a complete one. Without `--json` the output is plain `id:line: text` lines.

### `memory explain <id>`

Show full provenance for a memory: source session/turn, recall telemetry, and the supersession chain.

```bash
memory explain mem_01J8Z...
```

### `memory session-start`

Generate the stratified session-start bundle (core.md + open loops + task-matched facts + skills).

```bash
memory session-start --file src/auth/jwt.py --task "Fix token refresh skew"
memory session-start --budget 1500
```

Options: `--file <path>` (repeatable), `--task <hint>`, `--budget N` (proactive token budget, default 1500).

### `memory gc`

Run decay archival (unrecalled L1 episodic/provisional memories older than the cutoff) and transcript rotation.

```bash
memory gc
memory gc --days 90
```

Options: `--days N` (default 90).

### `memory import-docs`

Cold-start importer for `README.md`, `CONTRIBUTING.md`, `AGENTS.md`, `CLAUDE.md`, and `docs/adr/*.md`.

```bash
memory import-docs
memory import-docs --repo /path/to/repo
```

Options: `--repo <path>`.

### `memory drill-down <id>`

Hydrate raw `L0` transcript turns from an `L1`/`L2` memory's `session_id` and `transcript_anchor` with automatic secret redaction.

```bash
memory drill-down mem_01J8Z... --context-turns 2
memory drill-down mem_01J8Z... --content --start 3 --end 12
```

Options: `--context-turns N` (default 2), `--content` (slice canonical memory content instead of transcript turns), `--start N` / `--end N` (1-based inclusive content lines, require `--content`), `--scope {project,global,all}`.

Memory-content slices exclude frontmatter, preserve blank lines, redact before slicing, and return `id`, `scope`, `version`, `total_lines`, the effective `start_line`/`end_line`, `truncated`, and the `lines`/`content` payload. An end past EOF clips; a start past EOF returns an empty slice. Malformed, zero, negative or reversed ranges fail. One slice is bounded to 200 lines; a wider request is clipped and reports `truncated` with `next_start` for paging. IDs are resolved exactly and are never treated as file paths.

### `memory evolve-skill <skill>`

Stage or apply a self-healing `v+1` procedural skill patch (`SKILL.md`) with pitfalls and updated steps.

```bash
memory evolve-skill pytest-runner --pitfall "Activate .venv/bin/pytest when PYTHONPATH is unset"
memory evolve-skill pytest-runner --steps "1. Run .venv/bin/pytest -q" --auto-approve
```

Options: `--pitfall <note>`, `--steps <markdown>`, `--auto-approve`, `--scope {project,global}`.

### `memory import-transcripts [paths ...]`

Cold-start importer for historical coding-agent JSONL session transcripts (Claude Code, Factory Droid, Codex, or native L0 JSONL logs).

```bash
memory import-transcripts ~/.claude/projects ~/.factory/sessions --max-sessions 20
```

Options: `--max-sessions N` (default 20), `--scope {project,global}`.

### `memory eval`

Run the retrieval benchmark suite. Reports `recall_at_5_semantic`, `recall_at_5_episodic`, `recall_at_5_procedural`, `precision_at_5`, `p95_latency_ms`, and a `passed` verdict.

```bash
memory eval
memory eval --fixtures path/to/fixtures.json
```

Options: `--fixtures <path>` (JSON/YAML fixture file; a built-in default suite ships otherwise).

### `memory adapter-config <agent>`

Print the exact MCP server entry and `SessionStart`/`Stop` hook config snippets for an agent.

```bash
memory adapter-config claude-code
memory adapter-config codex
memory adapter-config kimi
memory adapter-config devin
memory adapter-config omp
memory adapter-config droid
memory adapter-config amp
memory adapter-config opencode
```

Agents: `claude-code`, `codex`, `devin`, `droid`, `kimi`, `minimax`, `omp`, `opencode`, `amp`.
See [docs/ADAPTERS.md](docs/ADAPTERS.md).

### `memory install`

Wire the Agent Memory MCP server and lifecycle hooks into every coding agent found on this
machine. This is the recommended way to activate Agent Memory — it writes the right file
and the right dialect for each agent instead of hand-editing configs.

```bash
memory install                 # install into every detected agent
memory install --dry-run       # report what would change, write nothing
memory install --agents claude-code,codex
memory install --no-hooks      # MCP server only, no SessionStart/Stop hooks
memory install --project-dir /path/to/repo   # pin AGENT_MEMORY_PROJECT_DIR
memory install --rules         # opt in to managed steering guidance
```

Options: `--agents <ids>` (comma-separated), `--mcp-command <path>`, `--cli-command <path>`,
`--project-dir <path>`, `--no-hooks`, `--include-missing` (also configure agents that are not
installed), `--dry-run`, `--check`, `--rules`.

The installer is idempotent: re-running it replaces only the Agent Memory entries and leaves
every other MCP server and hook untouched. Each file is backed up to `<name>.agent-memory.bak`
before the first write.

`memory install --check` reports per-agent status without writing: `installed`, `partial`
(MCP present, hooks missing), `missing`, `broken` (the registered MCP command path no longer
exists on disk), `not_detected`, or `unsupported`.

#### Optional steering rules (`--rules`)

Plain `memory install` never edits instruction files. With `--rules`, the installer also
writes one small managed Markdown block into each agent's documented **native global
instruction file**. The block teaches the agent to search before non-trivial work, verify
what it recalls against the repository and the user's current instructions, add concise
redacted facts with honest scope and confidence, and use `memory correct` (or
`memory_correct`) instead of appending contradictions. Memories are described as context,
not as authority.

| Agent | Native instruction file |
|---|---|
| Claude Code | `~/.claude/CLAUDE.md` |
| OpenAI Codex | `~/.codex/AGENTS.md` |
| Factory Droid | `~/.factory/AGENTS.md` |
| Kimi CLI | `~/.kimi-code/AGENTS.md` |
| MiniMax Code / Mavis | `~/.minimax/AGENTS.md` |
| Devin | `~/.config/devin/AGENTS.md` (`%APPDATA%\devin` on Windows) |
| OMP (Tern omp) | `~/.omp/agent/AGENTS.md` |
| OpenCode | `~/.config/opencode/AGENTS.md` |
| Amp | `~/.config/amp/AGENTS.md` |

The block is delimited by unique HTML-comment markers. Only that block is ever replaced or
removed; every other byte stays untouched. Existing files are backed up before an edit,
re-running the install is idempotent, and `--dry-run` reports the pending write without
touching the file. `memory install --check --rules` reports `present`, `absent`, `conflict`
or `invalid` per agent.

The installer refuses duplicate, unbalanced, reversed or inline ownership markers, invalid
UTF-8, and non-file targets instead of replacing user content. `memory uninstall --rules`
removes only the owned block (and its separator newline), preserving later user edits; it
never restores an old backup over them.

Writing a file does not prove the agent loaded it: no model session is started. Known
loading caveats are reported per adapter, including Codex's nonempty `AGENTS.override.md`
precedence and `CODEX_HOME` relocation, MiniMax's 32 KiB global-instruction limit, Devin's
`agents_standard: false`, OMP's disableable context-file discovery, Amp's
`AMP_IGNORE_GUIDANCE_FILES`, and Kimi Code's separate `SYSTEM.md` (which Agent Memory never
modifies).

### `memory uninstall`

Remove the Agent Memory MCP server entry and lifecycle hooks from agent configs, preserving
every other server and hook. Mirrors `memory install` flag-for-flag.

```bash
memory uninstall                 # remove from every detected agent
memory uninstall --dry-run       # report what would change, write nothing
memory uninstall --agents claude-code,codex
memory uninstall --no-hooks      # MCP entry only, leave hooks in place
memory uninstall --rules         # also remove the managed instruction block
```

Options: `--agents <ids>`, `--no-hooks`, `--include-missing`, `--dry-run`, `--rules`. Files are
backed up to `<name>.agent-memory.bak` before the first write, same as install.

### `memory promote <id>`

Move a memory between the project and global scopes — e.g. a convention learned inside one
repo that turns out to be a general preference. The record keeps its id and provenance; the
target store recomputes the canonical markdown path and re-embeds the summary.

```bash
memory promote mem_01abc --to global      # move (default)
memory promote mem_01abc --to project     # demote a global memory into this repo
memory promote mem_01abc --to global --copy   # copy, keeping the source record
```

Options: `--to project|global` (default `global`), `--copy`. Fails with exit 1 and a JSON
error on `missing_id`, `not_found`, `already_in_scope`, or `id_exists_in_target`.

### `memory hook <event>`

Handle an adapter lifecycle hook event (used by agent hook configs).

```bash
memory hook session-start --payload-json '{"session_id":"ses_1"}'
memory hook pre-prompt --payload-json '{"session_id":"ses_1","prompt":"docker port conflict"}'
memory hook post-response --payload-json '{"session_id":"ses_1","plan":"ship it"}'
memory hook stop --payload-json '{"session_id":"ses_1"}'
memory hook stop --payload-json '{"session_id":"ses_1"}' --async-consolidation
```

Events: `session-start`, `pre-prompt`, `post-response`, `stop`. Options: `--payload-json JSON`
(default: read the payload from stdin, which is how agents deliver it), `--text` (print the
session-start bundle as plain text for context injection), `--async-consolidation` (stop event
only).

`--async-consolidation` makes the `stop` event return immediately: the session is written to the
scope's durable `queue/` directory and a detached worker (`python -m agent_memory.consolidate`)
is spawned to drain it. The queue entry is the source of truth, so a queued session survives the
hook process, a worker that could not be spawned and a machine restart; a later session drains
whatever is left. The other three events ignore the flag and keep their synchronous contract.

There are exactly four hook events. There is no `session-end` event — the session-end hook is `stop`, which saves the final working state and marks the session `pending_consolidation` for the next `memory consolidate` or `memory_consolidate` call.

Ready-to-copy wrapper scripts live in [`examples/hooks/`](examples/hooks), one per event: `session_start.sh`, `pre_prompt.sh`, `post_response.sh`, and `stop.sh` (the session-end hook). Each reads its JSON payload from stdin (or from `$1`) and execs the matching `memory hook` command; `stop.sh` additionally shows the full session-end flow (recall telemetry, then consolidation with `--agent` and `--open-loop`).

### `memory watch <transcript_dir>`

Poll a directory of agent `.jsonl` session transcripts, mirror new turns into the scope's `transcripts/` (secret-redacted), and consolidate sessions once they go idle. This is the universal fallback for agents with no hook or MCP support — point it at whatever directory the agent writes transcripts to.

```bash
memory watch ~/.some-agent/transcripts                 # poll every 30s until Ctrl-C
memory watch ~/.some-agent/transcripts --once          # single pass (cron/systemd timers)
memory watch ~/.some-agent/transcripts --interval 10 --session-timeout 60
```

Options: `--interval <seconds>` (default 30), `--once`, `--session-timeout <seconds>` (default 30), `--state-file <path>` (default `<transcript_dir>/.watcher_state.json`). Per-poll reports are printed as JSON lines whenever turns were ingested or sessions completed. See [docs/ADAPTERS.md](docs/ADAPTERS.md) for the watcher contract.

### `memory snapshot <action>`

Immutable, scope-local snapshots of the canonical files, plus a preview-first restore. A snapshot captures `memories/**` (semantic, episodic, skill assets such as `check.sh`, staging, archive and `core.md`) and `config.yaml` presence/content. It deliberately excludes `memory.db`/WAL/SHM, `working/`, `transcripts/`, Git metadata and `.gitignore` content, adapter configuration outside the scope, unrelated root files and previous snapshots.

```bash
memory snapshot create --reason "before refactor"     # project scope by default
memory snapshot list
memory snapshot diff <snapshot-id>                    # snapshot -> current state
memory snapshot diff <a> --against <b>                # snapshot -> snapshot
memory snapshot restore <snapshot-id> --preview       # read-only plan
memory snapshot restore <snapshot-id>                 # backup, apply, reload, rebuild
memory snapshot list --scope global                   # explicit global scope only
```

Each published snapshot stores a versioned `manifest.json` (ID, UTC time, scope, reason, sorted relative paths with sizes/SHA-256, captured absence) and a `payload/` tree under `<scope>/snapshots/<id>/`. Publication is atomic: an interrupted temporary directory is never listed. `list`, `diff` and `--preview` do not initialize a vault, open the SQLite index or change canonical bytes.

An actual restore validates every manifest path, payload type, size and hash plus symlink ancestry before replacing anything. It then publishes a mandatory `pre-restore` safety snapshot, replaces only the owned canonical set (including file deletions and `config.yaml` absence), reloads the scope configuration and rebuilds the selected index, vectors and link edges. Current safety gating is applied during that rebuild, so restored scanner-positive content is quarantined instead of becoming active; the response lists any files rewritten or moved by that gate. Other scopes, existing runtime content, previous snapshots and Git metadata are left alone (restore may create the normal cooperative `<scope>/working/.mutation.lock` file). Invalid input, conflicting writes and deterministic backup/application/rebuild failures fail without silently half-applying a restore; application and rebuild faults recover the canonical state from the safety snapshot and report any incomplete derived recovery.

### `memory doctor [--fix]`

Read-only diagnosis of one vault, followed by optional repair of *derived* drift only.

```bash
memory doctor                         # diagnose the project vault (default)
memory doctor --scope global          # explicit global vault; no fallback
memory doctor --json                  # always JSON, for tooling
memory doctor --fix                   # rebuild derived drift, then re-diagnose
```

The doctor reads raw canonical Markdown with a strict frontmatter parser and opens an existing SQLite index read-only. It is dispatched before `MemoryEngine` construction, so it never creates a missing scope, layout, database or runtime directory, and it never synchronizes before looking. A missing project vault returns `project_scope_unavailable`; it is not initialized and the global vault is never substituted. `--scope global` selects only the global vault.

Six fixed categories are always reported in this order:

| Category | Findings |
|---|---|
| `links` | Broken authored links (`links.broken_explicit`) and broken correction/supersession targets (`links.broken_correction`), one finding per unresolved target |
| `anchors` | Explicit provenance anchors whose transcript source is missing/unreadable, is malformed, or points past the recorded turns |
| `duplicates` | Duplicate active IDs (`duplicates.active_id`) and identical active content (`duplicates.active_content`), with intentional skill mirrors and L3 promotion clones reported as non-error exemptions |
| `queue` | Staged/quarantined review items and pending amendment proposals |
| `core` | `core.md` over the 20-line structural limit or the configured `retrieval.core_token_budget` |
| `drift` | Malformed canonical frontmatter plus Markdown/index/vector/link drift, including derived category drift (`drift.category_missing`, `drift.category_stale`, `drift.category_leaf`, `drift.category_orphan`) |

Findings have stable codes, severities (`error`, `warning`, `info`) and sorted subjects. The 0-100 score is deterministic: each category starts at 100 and loses 60 per error and 20 per warning (info costs nothing), floored at 0; an unavailable check scores 0 because missing evidence is not health. The overall score is the half-up rounded mean of the six category scores. The complete policy is returned in the report's `scoring` object. Exit status is 0 only for a healthy report; any warning, error, unavailable check or command-level failure returns 1 while still printing the full JSON diagnosis.

`--fix` only runs when derived drift is present. It rebuilds the selected scope's SQLite index, vectors and link edges from the existing canonical files, then diagnoses again and reports remaining findings, `fix.errors` and `fix.unrepairable_codes`. It never deletes, approves, merges, truncates or rewrites memories, `core.md`, `config.yaml` or another scope; scanner-positive unapproved content stays out of the rebuilt active index and is reported through `fix.safety_held` for the normal review path.

## MCP Server

Two equivalent console scripts start the same stdio MCP server — `agent-memory` and `agent-memory-mcp`. Both are installed by `pip install -e .` and both resolve to `agent_memory.mcp_server:main`, so either name works in an agent's MCP config:

```bash
agent-memory            # stdio MCP server (identical to agent-memory-mcp)
agent-memory-mcp
```

`AGENT_MEMORY_CWD` tells the server which working directory to resolve the project scope from. It is the environment-variable equivalent of the CLI's `--cwd` flag, and it exists because an MCP server is launched by the agent rather than typed by you:

```bash
AGENT_MEMORY_CWD=/path/to/repo agent-memory-mcp
```

| Environment variable | Effect |
|---|---|
| `AGENT_MEMORY_CWD` | Working directory used to resolve the project scope (repo-root discovery). Unset → the server's own working directory. |
| `AGENT_MEMORY_PROJECT_DIR` | Overrides the project scope directory directly (normally `<repo>/.agent-memory`). Set by `memory adapter-config`. |
| `AGENT_MEMORY_GLOBAL_DIR` | Overrides the global scope directory (normally `~/.agent-memory`). |

The server exposes 12 tools:

### `memory_search(query, type?, scope?, limit?, as_of?, filters?, category?, include_archived?, tier?)`

Hybrid search across project and global agent memories (FTS5 + local vectors + entity graph). Omitting `tier` returns the legacy text injection output; passing `l0`/`l1`/`l2` returns the same shared disclosure projection as the CLI as JSON.

```json
{"query": "how do we run database migrations?", "type": "procedural", "scope": "all", "limit": 8}
{"query": "auth", "tier": "l1", "as_of": "2026-03-01T00:00:00Z"}
{"query": "auth", "filters": {"status": "verified", "metadata.env": "prod"}}
```

`filters` is the same composable AST as the CLI's `--filter`, applied after ranking. `category` is a namespace scope rather than a filter: `auth` also covers `auth/oauth`, and it is resolved before ranking and before link expansion picks its seeds, so a scoped search never spends rank on records it will discard. An unknown path scopes to nothing rather than silently matching everything.

### `memory_grep(pattern, scope?, regex?, ignore_case?, context?, limit?)`

Search canonical memory Markdown for a literal (or `regex`) pattern. Reads the files on disk rather than the derived index, so it cannot be stale and works on a scope that was never synced. Matched lines are redacted before they are returned.

```json
{"pattern": "pnpm dlx", "ignore_case": true, "context": 2}
```

### `memory_recall(entity?, limit?, drill_down_id?, context_turns?, tier?, memory_content?, start_line?, end_line?, scope?)`

Retrieve active memories and 1-hop related entities for an entity (e.g. `path:src/auth.py`, `topic:auth`), optionally projecting a disclosure tier. `drill_down_id` alone preserves the legacy transcript-anchor mode; add `memory_content: true` with optional 1-based inclusive `start_line`/`end_line` to slice that memory's canonical content.

```json
{"entity": "path:src/auth/jwt.py", "limit": 20}
{"drill_down_id": "mem_01J8Z...", "memory_content": true, "start_line": 3, "end_line": 12}
```

### `memory_add(content, type?, scope?, confidence?, trust?, entities?, categories?, metadata?, expires_at?, ttl_policy?, session_id?, agent?)`

Explicitly store a memory record (`user-stated` indexes as `verified`; `agent-inferred` indexes as `provisional` or stages skills). Returns the new record's id, status, scope, and path. `trust` (`user` or `verified_agent`, default `user`) is provenance metadata, not authentication. A scanner-positive payload is returned with `quarantined: true` and staged for review instead of being indexed. `session_id` and `agent` (both default `mcp`) are recorded in the record's provenance — they are the MCP counterparts of the CLI's `memory add --session-id` and `--agent` flags, and `memory explain <id>` reads them back. `categories`, `metadata`, `expires_at` and `ttl_policy` mirror the CLI flags: they are redacted, scanned and part of the payload-bound approval fingerprint, and an elapsed expiry makes the record ineligible for retrieval.

```json
{"content": "Always use pnpm instead of npx", "type": "semantic", "scope": "project",
 "confidence": "user-stated", "trust": "verified_agent", "entities": ["topic:tooling"], "session_id": "ses_8f3a", "agent": "droid"}
```

### `memory_correct(target, content?, mode?, scope?, summary?, body?, entities?, reason?, actor?, session_id?, agent?, trust?)`

Correct an existing memory by exact ID or uniquely resolving query. `mode` is `amend` (default, keeps the ID and records canonical history) or `supersede` (new ID; the predecessor is retired only when the replacement is accepted). Ambiguous queries, cross-scope ID collisions and a missing explicit project scope return `{"ok": false, "error": ...}` without mutation. `verified`/core/scanner-positive changes return `pending: true` and appear in `memory_review`; `trust` never upgrades the target's provenance.

```json
{"target": "mem_01J8Z...", "content": "Always run .venv/bin/python -m pytest", "reason": "clarify tooling", "scope": "project"}
{"target": "deployment guidance", "summary": "Use canary deploys", "mode": "supersede", "reason": "new rollout policy"}
```

### `memory_forget(id)`

Delete a memory record by ID from both the Markdown store and the SQLite index.

```json
{"id": "mem_01J8Z..."}
```

### `memory_dispute(id, reason)`

Challenge an inaccurate or harmful memory — demotes it immediately to `staging/` for human review.

```json
{"id": "mem_01J8Z...", "reason": "Migrated from pnpm to bun"}
```

### `memory_edit(target, summary?, body?, entities?, categories?, metadata?, scope?, reason?, actor?, session_id?, agent?, trust?)`

Patch an existing memory record. `target` is an exact ID or a query that resolves to exactly one active memory — never a ranked guess. Omitted fields are preserved. The edit goes through the same correction gates as `memory_correct`, so a `verified`, core-backed, already-reviewed or scanner-positive target returns a pending proposal for `memory_review` instead of changing approved content; an unknown or ambiguous target fails without mutation.

```json
{"target": "mem_01J8Z...", "summary": "Prefer bun over pnpm", "categories": ["tooling"]}
```

### `memory_search_replace(target, search_pattern, replace_text, scope?, reason?, actor?, session_id?, agent?, trust?)`

Replace every occurrence of one literal pattern inside the body of one memory record. An empty pattern, a pattern that does not occur (`pattern_not_found`) and an unknown or ambiguous target all fail without mutation; otherwise the same amendment/pending-proposal gates apply as for `memory_edit`.

```json
{"target": "mem_01J8Z...", "search_pattern": "pnpm dlx", "replace_text": "bunx"}
```

### `memory_promote(id, to_scope?, copy?)`

Move or copy a memory record between `project` and `global` scopes while preserving its ID and provenance.

```json
{"id": "mem_01J8Z...", "to_scope": "global", "copy": false}
```

### `memory_consolidate(session_id?, atoms?, atoms_json?, telemetry?, open_loops?, agent?, scope?)`

Dual-mode L1 session consolidation. Call with no `atoms` to receive the extraction prompt + JSON schema (Tier 1, agent-driven); pass extracted `atoms` + `telemetry` (+ `open_loops`) to ingest them. `atoms` also accepts a full Tier-1 payload object with `atoms` / `open_loops` / `telemetry` keys, and `atoms_json` takes the same payload as a JSON string.

`atoms_json` is accepted in either form: the MCP SDK pre-parses JSON-encoded arguments before validation, so a payload sent as a JSON string may reach the tool already decoded. Both the JSON string and the decoded object are accepted, and the two are equivalent.

`agent` (default `mcp`) is recorded in each ingested atom's provenance, alongside `session_id` (default `default`) and the `scope` it is written to (default `project`).

```json
{"session_id": "ses_8f3a"}
```

```json
{"session_id": "ses_8f3a", "scope": "project", "agent": "droid",
 "atoms": [{"type": "semantic", "summary": "...", "confidence": "agent-inferred", "entities": ["topic:auth"]}],
 "telemetry": [{"memory_id": "mem_...", "label": "used"}],
 "open_loops": ["Add rate limiting to auth API"]}
```

```json
{"session_id": "ses_8f3a", "agent": "droid",
 "atoms_json": "{\"atoms\": [{\"type\": \"semantic\", \"summary\": \"...\", \"confidence\": \"agent-inferred\"}], \"open_loops\": [\"Add rate limiting to auth API\"]}"}
```

### `memory_review(action?, id?, promote_to_core?)`

List, approve, or reject pending candidate memories in `staging/` and pending same-ID amendment proposals.

```json
{"action": "list"}
{"action": "approve", "id": "mem_01J8Z...", "promote_to_core": true}
{"action": "reject", "id": "mem_01J8Z..."}
```

## Agent Adapters

| Agent | Integration |
|---|---|
| Claude Code | MCP server (`stdio`) + `SessionStart` / `Stop` hooks |
| Factory Droid | MCP server + hooks (`memory hook ...`) |
| Amp | MCP tools + hooks |
| OpenCode | MCP server + hooks |
| OpenAI Codex | MCP server (`~/.codex/config.toml`) + hooks (`~/.codex/hooks.json`) |
| Kimi CLI | MCP server (`~/.kimi-code/mcp.json`) + hooks (`~/.kimi-code/config.toml`) |
| MiniMax Code / Mavis | MCP server (`~/.minimax/mcp.json`) |
| Devin | MCP server (`mcp_config.json`) + hooks (`config.json`) |
| OMP (Tern omp) | MCP server (`~/.omp/agent/mcp.json`) |
| Anything else | MCP stdio server, or the `TranscriptWatcher` universal fallback |

Generate the exact config snippets with `memory adapter-config <agent>` — see
[docs/ADAPTERS.md](docs/ADAPTERS.md) for copy-paste setup per agent.

To activate Agent Memory across every agent on the machine in one step:

```bash
memory install
```

The installer writes the MCP server entry and the `SessionStart` / `Stop` hooks into each
agent's own configuration file and dialect, is idempotent, and backs every file up first.
Use `memory install --dry-run` to preview the changes.

## Evaluation

```bash
memory eval
```

Targets: Recall@5 (semantic) ≥ 0.85, Recall@5 (episodic) ≥ 0.70, Precision@5 ≥ 0.70, warm `memory_search` p95 < 150 ms.

For the cross-project behavioural contract and retrieval benchmark, see [How it compares](#how-it-compares).

## Privacy & Security

All storage is strictly local; the memory server itself makes zero external network calls. Secrets (API keys, bearer tokens, PEM blocks, high-entropy `api_key = ...` assignments) are redacted to `[REDACTED]` before anything touches disk — in transcripts, memory content, nested skill triggers, provenance, and working state alike. Project scopes are physically isolated SQLite databases, so cross-project leakage is impossible by construction.

Records also carry `source.trust` (`user`, `verified_agent`, `transcript`, `untrusted`) as provenance metadata, not authentication. A dependency-free heuristic scanner stages scanner-positive payloads (prompt injection, exfiltration, destructive commands, hidden or encoded instructions) for `memory review` instead of indexing them as active memory; findings record stable codes only, never the matched text. Detection is best-effort, so a clean scan is not proof of safety. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#security--secret-redaction) for the redaction pipeline, quarantine ingress routes, and scanner limitations.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) — dev setup, the `./scripts/check_all.sh` quality gate, and conventions. Operational playbooks live in [docs/RUNBOOKS.md](docs/RUNBOOKS.md), and release notes in [CHANGELOG.md](CHANGELOG.md). Security reports: [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE) © qbitodev
