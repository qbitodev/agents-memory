# Agent Memory

**Your coding agent forgets everything between sessions. This gives it a long-term memory you can read with `cat`.**

One `memory` CLI and one MCP stdio server give `claude-code`, `codex`, `droid`, `kimi`, `devin`, `omp`, `opencode`, `amp` and MiniMax Code a shared memory built on plain Markdown files in your repo, with a rebuildable SQLite index (FTS5 + entity graph + local vectors) for search. **No daemon, no Docker, no dedicated memory LLM, no API key.**

[![Python 3.11–3.13](https://img.shields.io/badge/python-3.11%E2%80%933.13-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-stdio%20server-purple)](#mcp-and-hooks)

- **Markdown is the source of truth.** Every memory is a `.md` file you can read, grep, review in a PR, and diff. Delete `memory.db` and `memory sync --rebuild` restores the index from the files.
- **Nothing overwrites an approved memory without you.** `verified` and core-backed records change only through `memory review`.
- **Everything lands on disk redacted and scanned.** Secrets are stripped before storage; prompt-injection-shaped content is quarantined for review instead of being indexed.

---

## What your agent gets

Real output from a fresh scope, reflowed for width — nothing invented. First, two facts saved during a working session:

```console
$ memory add "Always run pytest as .venv/bin/python -m pytest; the system python has no pytest." \
    --type semantic --scope project --category tooling
{ "id": "mem_01a2bd5cfb14_db6b71d0", "status": "verified", "scope": "project",
  "rel_path": "memories/semantic/mem_01a2bd5cfb14_db6b71d0.md", "quarantined": false }

$ memory add "EADDRINUSE on 8080 came from a stale uvicorn worker; kill it with taskkill /F /IM uvicorn.exe." \
    --type episodic --scope project --entity path:src/server.py --entity topic:port-conflict
{ "id": "mem_01a2bd5d07ae_0dee3419", "status": "verified", "scope": "project", ... }
```

The session ends, the `Stop` hook fires:

```console
$ memory hook stop --payload-json '{"session_id": "ses_demo_1"}'
{ "ok": true, "event": "stop", "session_id": "ses_demo_1",
  "consolidation": { "session_id": "ses_demo_1", "status": "pending_consolidation" } }
```

Next session, the `SessionStart` hook injects this — **≈180 tokens** (a chars/4 estimate) out of the 1500-token default budget:

```console
$ memory session-start --task "Fix the EADDRINUSE when the auth server starts"
# Session start memory bundle

**Task:** Fix the EADDRINUSE when the auth server starts

## Open loops
- EADDRINUSE on 8080 came from a stale uvicorn worker; kill it with taskkill /F /IM uvicorn.exe.

## Project facts
- [memory:episodic | status:verified | project | recalled 0x | 2026-12-28]
EADDRINUSE on 8080 came from a stale uvicorn worker; kill it with taskkill /F /IM uvicorn.exe.
(provenance: session manual turn 0 id:mem_01a2bd5d07ae_0dee3419) [STALE FILE WARNING: missing: src/server.py]
- [memory:semantic | status:verified | project | recalled 0x | 2026-12-28]
Always run pytest as .venv/bin/python -m pytest; the system python has no pytest.
(provenance: session manual turn 0 id:mem_01a2bd5cfb14_db6b71d0)
```

Note the `[STALE FILE WARNING]`: the memory points at `src/server.py`, which does not exist in that scratch repo, and the bundle says so instead of pretending the fact is still fresh.

---

## Install

```bash
git clone https://github.com/qbitodev/agents-memory && cd agents-memory
pip install -e .              # provides `memory`, `agent-memory`, `agent-memory-mcp`
pip install -e ".[vectors]"   # optional: sqlite-vec + fastembed (BAAI/bge-small-en-v1.5, ~33 MB, downloaded once)
```

> **Not on PyPI yet** — `pip install agent-memory` is not available; use the checkout above.

Wire your agents in (idempotent, backs up every file it touches):

```bash
memory install            # every detected agent: MCP server + SessionStart/Stop hooks
memory install --dry-run  # show what would change, write nothing
memory install --check    # per-agent status: installed | partial | missing | broken | not_detected
```

`memory install --agents claude-code,codex` limits it; `memory adapter-config <agent>` prints the raw snippet if you prefer to edit configs yourself.

---

## Platforms

**Linux, macOS and Windows.** The store is the same on all three: UTF-8 Markdown
with LF endings, POSIX-style relative paths in the index, atomic writes. The
only platform-specific code is where the OS forces it — file locking, the
detached consolidation worker, hook command quoting, and file names Windows
refuses.

| | Linux | macOS | Windows |
|---|---|---|---|
| `memory` CLI, MCP server, hooks | yes | yes | yes |
| Quality gate | `./scripts/check_all.sh` | `./scripts/check_all.sh` | `pwsh ./scripts/check_all.ps1` |
| Verified | Ubuntu 26.04, Py 3.11/3.12/3.13 | macOS 27.2 arm64, Py 3.12 | Windows 11, Py 3.12 |

Details, the per-platform code paths and the known limits (Windows `MAX_PATH`,
case-insensitive filesystems, symlink tests): [docs/PLATFORMS.md](docs/PLATFORMS.md).
On Windows the venv binaries live in `.venv\Scripts`, not `.venv/bin`, and the
hook wrappers are `examples/hooks/*.cmd`.

---

## Quickstart

```bash
memory add "Always use pnpm instead of npx" --type semantic --scope project
memory search "package manager preference"
memory session-start --task "Add rate limiting to the auth API"
memory review list        # anything staged for a human
memory doctor             # read-only health check of the vault
```

Project memories live in `<repo>/.agent-memory/` (committable via git); global memories in `~/.agent-memory/`. Writes pick a scope with `--scope`; reads always cover both. Cold-starting an existing repo:

```bash
memory import-docs      # index README / CONTRIBUTING / AGENTS / CLAUDE / docs/adr/*.md
memory sync --rebuild   # rebuild the SQLite index from Markdown
memory eval             # run the retrieval fixture suite
```

---

## Why this exists

Coding agents start every session from zero. The alternatives are heavyweight (a server, a database, a memory LLM, a key) or naive (append everything to a prompt file until the agent stops trusting it). This is the third option: the discipline of a curated memory, in files you can review.

| | |
|---|---|
| **Readable store** | `.agent-memory/memories/` — `core.md` (≤ 20 lines), `semantic/`, `episodic/YYYY/MM/`, `skills/<slug>/SKILL.md`, `staging/`, `archive/`. YAML frontmatter, atomic writes, `(path, mtime, sha256)` sync that picks up hand edits, `rm` and `git pull`. |
| **Retrieval that works offline** | FTS5 BM25 + 1-hop entity graph + one bounded memory-link hop + optional local vectors, fused with RRF (`k = 60`), a project-scope boost, and a deterministic rerank. No provider key; `fastembed` is optional. |
| **Corrections with a paper trail** | Same-ID amendments keep canonical revision history; supersession retires the predecessor only when the replacement is accepted; anything touching a `verified` record becomes a pending proposal. |
| **Safety on every ingress route** | Secret redaction before anything touches disk, a dependency-free poisoning scanner, staged quarantine, payload-bound approval. |
| **Operable** | Immutable snapshots, a six-category read-only `memory doctor`, TTL/expiry with `memory gc`, literal `memory grep` over the canonical files, `memory stats`, `memory export`/`import`. |

---

## What is measured

Everything below was produced by a command in this repository, on a named machine, at a named revision. Numbers are **local scorecards**, not production accuracy claims.

```bash
# quality gate
./scripts/check_all.sh
# scorecard + targets
.venv/bin/python benchmarks/run_benchmark.py --json-out benchmarks/results/scorecard.json
# dense-leg modes + scale curve
.venv/bin/python benchmarks/external_benchmarks.py --report benchmarks/results/external_benchmarks.json
# shared behavioural contract and retrieval benchmark
.venv/bin/python -m conformance --adapter agent-memory --report benchmarks/results/conformance_self.md
```

### Quality gate

`./scripts/check_all.sh` (POSIX) or `pwsh ./scripts/check_all.ps1` runs ruff lint + format, `mypy --strict`, three import-linter architecture contracts, vulture, deptry, a dead-feature-flag census, the security review, doc checks, and pytest with a coverage gate.

| | |
|---|---|
| Tests | **438 collected** in 48 flat test files — 430 passed, 8 skipped on the last full run (plus a 7-law invariant oracle in `tests/invariants.py`) |
| Coverage | **85.1%** (gate: 65%) |
| Typing / arch | `mypy --strict` clean on 62 source files; 3 import-linter contracts kept |
| Security | automated review: **0 HIGH** findings |
| Status | the whole gate passes on this checkout — ruff, format, mypy, import-linter, vulture, deptry, feature flags, security review, docs, requirements, release, generated docs, pytest and the eval gate, 364 s end to end |

### Head-to-head on a shared corpus

Four engines ran the same 16-case behavioural contract and the same 40-record / 24-query corpus in lexical mode (no dense leg for any of them). Run of 2026-11-19; raw report in [benchmarks/results/memory_comparison.md](benchmarks/results/memory_comparison.md), intervals in [benchmarks/results/memory_comparison_ci.md](benchmarks/results/memory_comparison_ci.md).

| Engine | Contract | Hit@1 | Recall@5 | MRR@10 | nDCG@10 |
|---|---|---|---|---|---|
| **this repo** | **15 / 16** (1 unsupported) | 0.950 [0.850, 1.000] | 0.925 [0.833, 1.000] | 0.975 [0.925, 1.000] | 0.946 [0.890, 0.993] |
| Xerj | 9 / 16 | 0.800 [0.600, 0.950] | 0.933 [0.817, 1.000] | 0.863 [0.725, 0.975] | 0.883 [0.761, 0.974] |
| agent-memory (Tigerless) | 12 / 16 | 0.750 [0.550, 0.900] | **0.942** [0.875, 1.000] | 0.839 [0.706, 0.950] | 0.870 [0.762, 0.961] |
| Semantica | 8 / 16 | 0.450 [0.250, 0.650] | 0.458 [0.250, 0.658] | 0.481 [0.275, 0.688] | 0.465 [0.261, 0.665] |

**Read the intervals, not the point estimates.** There are only 20 answerable queries, so one query moves a macro average by 0.05. A paired bootstrap (10 000 resamples, seed 20261119) over the same queries gives:

| This repo minus… | Hit@1 | Recall@5 | MRR@10 | nDCG@10 |
|---|---|---|---|---|
| Semantica | +0.500 [+0.300, +0.700] | +0.467 [+0.267, +0.667] | +0.494 [+0.294, +0.694] | +0.481 [+0.290, +0.678] |
| Tigerless | +0.200 [+0.050, +0.400] | **−0.017 [−0.050, +0.000]** | +0.136 [+0.037, +0.255] | +0.076 [+0.016, +0.148] |
| Xerj | +0.150 [0.000, +0.300] | −0.008 [−0.067, +0.058] | +0.113 [0.000, +0.250] | +0.064 [+0.005, +0.141] |

An interval that touches zero means the gap is inside sampling noise. So: **clearly ahead of Semantica; ahead of Tigerless on Hit@1, MRR and nDCG but not on Recall@5; not distinguishable from Xerj on Hit@1, Recall@5 or MRR@10.** No engine failed a contract case — the gaps there are capabilities a peer does not have (`metadata_filter_narrows_results`, `reviewed_update_requires_approval`, `secret_shaped_content_is_redacted`).

**Contract row, since updated.** The pinned run recorded 15/16 here because the adapter never declared `dedupe`, so `duplicate_content_is_collapsed` came back *unsupported* rather than failed. The adapter now declares and exercises it: the self-run at `89f18d1` passes **16/16**, and it reproduces the retrieval column exactly on a different OS and interpreter — Hit@1 0.950, Recall@5 0.925, MRR@10 0.975, nDCG@10 0.946 ([benchmarks/results/conformance_self.md](benchmarks/results/conformance_self.md)).

### Dense leg: what the shipped vector path actually does

Same 24-query corpus, three configurations, one idle machine (Windows 11, Python 3.12.16, `89f18d1`, 2026-12-28). Report: [benchmarks/results/external_benchmarks.md](benchmarks/results/external_benchmarks.md).

| Mode | Hit@1 | Recall@5 | MRR@10 | nDCG@10 | Warm p50 / p95 |
|---|---|---|---|---|---|
| lexical only (no vectors) | **0.950** | 0.925 | **0.975** | **0.946** | 8.6 / 10.3 ms |
| + deterministic hash embedder | 0.850 | 0.908 | 0.904 | 0.888 | 17.3 / 24.2 ms |
| + `fastembed` bge-small-en-v1.5 | 0.900 | **0.950** | 0.950 | 0.929 | 28.5 / 51.3 ms |

The dense leg buys Recall@5 (0.925 → 0.950) and costs latency; on this corpus it does **not** improve Hit@1 or MRR@10. The hash embedder is the offline fallback and is worse than no vectors at all — it is a fallback, not a default. The same three rows measured on this machine earlier (at `e42c6fa`, before the `_walk_markdown` fix described under Scale, with other work running) came out at 65, 60 and 122 ms p95, so read the latency column as a range, not a constant.

### Fixture suites and their verdicts

| Suite | Size | Result at `89f18d1` |
|---|---|---|
| `memory eval` (built-in) | 11 turns / 25 records | Recall@5 1.00 / 1.00 / 1.00, Precision@5 0.89 with `fastembed` (0.93 with the hash fallback), p95 **43.6 ms** (37.7 ms) — all five targets met |
| Coding-agent pack | 60 turns / 38 records (52 answerable, 8 abstention) | Recall@5 0.94 semantic / 1.00 episodic / 1.00 procedural, Precision@5 0.77, pack MRR@5 0.77 |
| Both, one scorecard | 71 turns / 63 records | p95 **69.8 ms** — every target met ([benchmarks/results/scorecard.md](benchmarks/results/scorecard.md)) |
| LoCoMo- / LongMemEval-**shaped** local fixtures | 6 records each, n = 2 per category | not those datasets; they exercise `--as-of`, amend, supersede and abstention mechanics |

The targets are defined once, in `agent_memory.eval_harness.DEFAULT_TARGETS`, and the scorecard, `memory eval` and the test suite all read them: Recall@5 ≥ 0.85 semantic / 0.75 episodic / 0.80 procedural, Precision@5 ≥ 0.70, p95 < 75 ms.

**The latency target sits on the edge on this machine.** Three consecutive scorecard runs at the same revision measured 69.8, 75.8 and 80.8 ms p95 — two passed, one missed. That is why the quality gate runs `memory eval --quality-only` (recall and precision are deterministic; the latency budget is reported, not asserted) while the published scorecard keeps enforcing all five. Treat every latency number here as machine- and load-specific.

### Scale

Single machine, Windows 11 / Python 3.12.16, `89f18d1`, generated records ([benchmarks/results/external_benchmarks.md](benchmarks/results/external_benchmarks.md)):

| Records | Write (s) | Rebuild (ms) | Search p50 / p95 (ms) | DB size |
|---:|---:|---:|---:|---:|
| 50 | 1.02 | 137 | 15 / 17 | 216 KB |
| 200 | 3.50 | 443 | 27 / 34 | 420 KB |
| 1000 | 24.50 | 2627 | 96 / 119 | 1304 KB |

Every search syncs the scope first, so the walk over `memories/` is inside that latency. It used to dominate: `_walk_markdown` called `Path.resolve()` per file to prove containment, which cost 0.9 s for 1000 records on Windows. `af50a76` replaced it with `os.walk(followlinks=False)` plus an `is_symlink` check — same guarantee, no per-file resolve — and 1000-record search went from 994 ms to 96 ms p50. Before that fix the same run measured 1434 ms p95.

Above 1000 records there is no measurement, so there is no claim. `memory stats` reports near-duplicate health only below 2000 active records and returns `null` above it.

### What is *not* measured

- Retrieval quality on more than 40 records / 24 queries, or on anyone else's corpus.
- The peer engines' dense modes (Xerj `semantic`/`hybrid`, Tigerless vectors) — all four ran lexical-only.
- Dense retrieval on a second corpus; the fastembed numbers come from one 24-query fixture.
- Abstention and erasure receipts in the shared contract — they ship here but are not contract cases, so the peers have no comparable column.
- Anything above 1000 records — for latency, parse cost or screening cost.

---

## How it compares

The full source-cited review of eleven open-source memory projects — every claim carrying a file-and-line citation or a measured report — is [docs/MEMORY_PROJECT_COMPARISON.md](docs/MEMORY_PROJECT_COMPARISON.md). Summary matrix in [the comparison doc §8](docs/MEMORY_PROJECT_COMPARISON.md#8-feature-matrix).

**Where peers are ahead** (verified against their source at the revisions in the comparison doc):

- **LLM-driven extraction, multimodal memory, hosted multi-tenant serving** — headline features of cognee, honcho, Memori, EverOS and supermemory that the shared suite does not measure.
- **Deletion-proof property testing** — EverOS ships a Hypothesis state machine over arbitrary edit sequences. This repo now has one too (`tests/test_stateful_machine.py`), but theirs came first.
- **Cross-engine vocabulary** — Semantica models causal/temporal graphs and provenance tiers more explicitly than the co-occurrence graph here.

Things this repo has that no peer in that set had at review time: reviewed corrections with revision history, staged quarantine with payload-bound approval, secret redaction on the write path, and a Markdown-canonical store that survives `rm memory.db`. Those three contract cases (`metadata_filter_narrows_results`, `reviewed_update_requires_approval`, `secret_shaped_content_is_redacted`) pass only here.

Reproduce the self-adapter run: `.venv/bin/python -m conformance --adapter agent-memory` (Windows: `.venv/Scripts/python`).

---

## Honest status

**Works and is tested:** storage, hybrid retrieval, corrections/review gating, quarantine, snapshots, doctor, install/uninstall across nine agents, remote sync, export/import, stats, grep, TTL/gc. The full gate runs green on Linux, macOS and Windows ([docs/PLATFORMS.md](docs/PLATFORMS.md)).

**Known gaps:**

- **Not on PyPI.** Install from a clone. `.github/workflows/quality-gate.yml` runs the same gate as `./scripts/check_all.sh` on push and pull request, so a badge would mean something once the repository is public — but nothing is published yet.
- The peer comparison predates the current code: it was made at `fd64c23` (0.3.0) and the engine has changed since. The per-query results, the CI script and a fresh self-run are committed, so re-running is mechanical.
- The shared corpus is small and self-authored (40 records, 24 queries, 20 answerable). This repository's own roadmap says it needs to grow.
- The eval corpus is deterministic now — seeded and ranked against `EVAL_REFERENCE_NOW`, so two runs rank every turn identically — but the latency targets are not: they come from one machine and move with load.
- The poisoning scanner is a dependency-free heuristic: a clean scan is not proof of safety.
- One latency assertion in the test suite is calibrated for a Linux dev box and can fail on slower machines.

---

## Architecture

**Four tiers** — L0 raw transcripts (`transcripts/*.jsonl`), L1 extracted atoms (indexed `provisional`), L2 deduplicated scenarios and verified `SKILL.md` skills, L3 `core.md` (≤ 20 lines per scope, human-gated).

```
<repo>/.agent-memory/
├── memory.db                  # SQLite (WAL): memories, FTS5, file_index, entity_graph, vectors, links
├── config.yaml
├── memories/                  # canonical source of truth (committable)
│   ├── core.md                # L3, ≤ 20 lines
│   ├── semantic/<id>.md       # facts and L2 scenarios
│   ├── episodic/YYYY/MM/<id>.md
│   ├── skills/<slug>/SKILL.md # procedural skills (+ optional check.sh)
│   ├── staging/               # pending human review
│   └── archive/               # superseded / decayed
├── working/<session>.json     # crash-recoverable session state
├── queue/                     # durable async-consolidation queue
├── receipts/erasures.jsonl    # content-free erasure receipts
└── transcripts/<session>.jsonl
```

**Retrieval** — `query → sync check → understand → candidates → RRF fusion → deterministic rerank → filters → budget`.

- FTS5 BM25 over summary/body/entities/rel_path; 1-hop entity co-occurrence expansion.
- Bounded link expansion: 5 seeds per scope, 3 eligible neighbours per seed, 15 unique candidates per scope, exactly one hop.
- Optional local vectors (`BAAI/bge-small-en-v1.5`), fingerprinted by content and embedding space so stale or mixed-space vectors are refreshed or excluded, never compared.
- RRF `k = 60` across channels with a 1.15× project-scope boost; rerank `rrf × type_prior × status_weight × recency_decay × (1 + 0.25·ln(1+recall)) × 0.85^ignored`.
- Composable post-ranking filters (`--filter`), category subtrees resolved before ranking, `--as-of` historical reads, and `--tier l0|outline|l1|l2` disclosure.

**Consolidation** — the agent you already run does the extraction (Tier 1: `memory_consolidate` returns a prompt + schema; the host submits atoms back), with a headless agent-CLI fallback and an optional lite API/Ollama endpoint. L1 → L2 merging is deterministic: cosine ≥ 0.88 or Jaccard ≥ 0.75 merges; contradictions against `provisional` records supersede, against `verified` records they land in `staging/`.

Full data model, scoring and lifecycle gates: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## MCP and hooks

`agent-memory` and `agent-memory-mcp` both start the same stdio server (18 tools):

```bash
AGENT_MEMORY_CWD=/path/to/repo agent-memory-mcp   # resolve the project scope from a working directory
```

| Environment variable | Effect |
|---|---|
| `AGENT_MEMORY_CWD` | Working directory used to resolve the project scope |
| `AGENT_MEMORY_PROJECT_DIR` | Overrides the project scope directory (default `<repo>/.agent-memory`) |
| `AGENT_MEMORY_GLOBAL_DIR` | Overrides the global scope directory (default `~/.agent-memory`) |

**Tools (18):** `memory_search`, `memory_grep`, `memory_recall`, `memory_add`, `memory_correct`, `memory_edit`, `memory_search_replace`, `memory_forget`, `memory_dispute`, `memory_promote`, `memory_consolidate`, `memory_review`, `memory_explain`, `memory_graph`, `memory_categories`, `memory_stats`, `memory_export`, `memory_import`.

**Hook events (4):** `session-start`, `pre-prompt`, `post-response`, `stop`. There is no `session-end` — the session-end hook is `stop`, which saves working state and marks the session `pending_consolidation`. `memory hook stop --async-consolidation` returns immediately and hands the work to a detached worker through the durable `queue/`.

**Adapters (9):** Claude Code, OpenAI Codex, Factory Droid, Kimi CLI, MiniMax Code, Devin, OMP, OpenCode, Amp. Anything else: the MCP stdio server or the `memory watch <dir>` transcript fallback. Copy-paste configs per agent: [docs/ADAPTERS.md](docs/ADAPTERS.md); hook wrappers in [`examples/hooks/`](examples/hooks).

---

## Command index

33 subcommands. Flags, exit codes and MCP signatures: [docs/CLI_AND_MCP_REFERENCE.md](docs/CLI_AND_MCP_REFERENCE.md) (generated from the live parser).

| Command | What it does |
|---|---|
| `memory search <query>` | Hybrid retrieval across project and global scopes (`--type`, `--scope`, `--limit`, `--as-of`, `--filter`, `--category`, `--tier`, `--min-coverage`) |
| `memory grep <pattern>` | Literal or `--regex` search over the canonical Markdown, no index, no ranking |
| `memory recall <entity>` | Everything active for an entity plus 1-hop related entities |
| `memory add <content>` | Store a memory (`--type`, `--category`, `--metadata`, `--ttl`, `--expires-at`, `--trust`, `--agent`, `--session-id`) |
| `memory correct <target> [content]` | Amend in place (keeps the ID, records history) or supersede with a new ID |
| `memory forget <id>` | Delete from Markdown and index, writing a content-free erasure receipt (`--reason`) |
| `memory dispute <id> <reason>` | Demote a wrong or harmful memory to staging for review |
| `memory review [action] [id]` | List, approve or reject staged items and pending amendment proposals |
| `memory consolidate` | L1 extraction: print the prompt/schema, or ingest atoms, telemetry and open loops |
| `memory telemetry` | Record recall outcomes (`--used` / `--ignored` / `--harmful`) |
| `memory session-start` | Build the session-start bundle (`--file`, `--task`, `--budget`) |
| `memory explain <id>` | Provenance, telemetry and the supersession chain |
| `memory graph [id]` | Inspect link edges, automatic neighbours and dangling links |
| `memory categories [prefix]` | The derived category tree with direct and subtree counts |
| `memory stats [--scope] [--stale-days N]` | Counts, expired/stale/staged/near-duplicate health, recall used-rate |
| `memory export` / `memory import` | Redacted JSONL bundle out, re-added through the normal add path in |
| `memory promote <id>` | Move or copy a memory between project and global scope |
| `memory sync` | Reconcile Markdown with the SQLite index (`--rebuild` for a full rebuild) |
| `memory remote-sync` | Git-backed sync of canonical Markdown across machines |
| `memory snapshot create\|list\|diff\|restore` | Immutable canonical snapshots with preview and safety backup |
| `memory doctor [--fix]` | Read-only six-category diagnosis; `--fix` repairs derived drift only |
| `memory gc` | Decay archival and transcript rotation |
| `memory import-docs` | Cold-start import of README / CONTRIBUTING / AGENTS / CLAUDE / ADRs |
| `memory import-transcripts` | Cold-start import of historical agent JSONL transcripts |
| `memory drill-down <id>` | Hydrate L0 transcript turns, or slice canonical memory content |
| `memory evolve-skill <skill>` | Stage or apply a v+1 skill patch with pitfalls |
| `memory eval` | Run the retrieval fixture suite |
| `memory install` / `memory uninstall` | Wire or unwire MCP + hooks (+ optional managed rules) across agents |
| `memory adapter-config <agent>` | Print the raw MCP/hook config for one agent |
| `memory hook <event>` | Adapter lifecycle hook entrypoint |
| `memory watch <dir>` | Poll agent transcripts into memory (universal fallback) |

---

## Security and privacy

All storage is local; the memory server makes no external network calls. Secrets (API keys, bearer tokens, PEM blocks, high-entropy assignments) are redacted to `[REDACTED]` before anything touches disk — in transcripts, content, entities, nested skill triggers, provenance and working state.

Records carry `source.trust` (`user`, `verified_agent`, `transcript`, `untrusted`) as provenance metadata, **not authentication**. A dependency-free heuristic scanner stages injection-, exfiltration- and destructive-command-shaped payloads for `memory review` instead of indexing them; findings record stable codes, never the matched text. Detection is best-effort, so a clean scan is not proof of safety. Details and limitations: [docs/ARCHITECTURE.md § Security & secret redaction](docs/ARCHITECTURE.md#security--secret-redaction). Reporting: [SECURITY.md](SECURITY.md).

---

## Reference

| Document | What is in it |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Data model, scoring, lifecycle gates, security pipeline |
| [docs/CLI_AND_MCP_REFERENCE.md](docs/CLI_AND_MCP_REFERENCE.md) | Every flag, argument and MCP signature (generated) |
| [docs/ADAPTERS.md](docs/ADAPTERS.md) | Per-agent setup, hook contracts, the transcript watcher |
| [docs/MEMORY_PROJECT_COMPARISON.md](docs/MEMORY_PROJECT_COMPARISON.md) | Source-cited review of eleven memory projects |
| [docs/ROADMAP.md](docs/ROADMAP.md) | What is planned, measured and deliberately not built |
| [docs/RUNBOOKS.md](docs/RUNBOOKS.md) | Operational playbooks |
| [benchmarks/results/](benchmarks/results) | Every measured report referenced above |
| [CHANGELOG.md](CHANGELOG.md) | Release notes (Keep a Changelog, SemVer) |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) — dev setup, the quality gate, and conventions. `examples/demo_workflow.py` runs six staged operations end to end in an isolated temp workspace with no network.

## License

[MIT](LICENSE) © qbitodev
