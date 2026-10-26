# Agent Memory — Status & Roadmap

Snapshot of `v0.2.0` (2026-10-26). For the original design spec see
[`plan.md`](../plan.md); for module contracts see
[`src/agent_memory/INTERFACES.md`](../src/agent_memory/INTERFACES.md).

## 1. Current features (shipped in 0.2.0)

### Store & data model
- Canonical Markdown + YAML frontmatter under `.agent-memory/memories/`
  (`semantic/`, `episodic/`, `skills/`, `staging/`, `archive/`, `core.md`) —
  every record is `cat`/`grep`/`git diff`-able.
- Rebuildable per-scope SQLite WAL index: FTS5 BM25 + 384-dim cosine vectors
  (`sqlite-vec`/`fastembed` optional, deterministic hash-embedding fallback) +
  1-hop entity co-occurrence graph, fused via RRF (k=60).
- Physically isolated scopes: project (`<repo>/.agent-memory/`, git-committable)
  and global (`~/.agent-memory/`).
- L0→L3 progressive distillation: raw transcripts → L1 atoms → lazy-merged L2
  scenarios → human-gated L3 `core.md`.
- Secret redaction before any write (transcripts and memory content alike),
  bi-temporal `--as-of` search, file staleness detector, L0 anchor persistence,
  L3↔L2 heat swap.

### Retrieval & lifecycle
- `hybrid_search`: query understanding (entities, tokens, intent) → FTS +
  vector + entity channels → RRF → deterministic rerank (type prior, status
  weight, recency decay, recall/ignore telemetry).
- Stratified `session-start` bundle: core.md + open loops + file-matched
  facts + global preferences, with recent-ignored novelty suppression.
- Closed-loop recall telemetry (`used | ignored | harmful`) feeding rerank
  and L3 promotion/demotion.

### CLI (`memory`, 28 subcommands)
- Memory ops: `add`, `search`, `recall`, `forget`, `dispute`, `promote`,
  `explain`, `drill-down`, `review`, `sync`, `remote-sync`.
- Lifecycle: `consolidate`, `telemetry`, `session-start`, `gc`, `evolve-skill`.
- Cold start: `import-docs`, `import-transcripts`.
- Ops/quality: `eval` (exits non-zero on regression), `watch`, `snapshot`
  (`create`/`list`/`diff`/`restore` with read-only preview and safety backup),
  `doctor [--fix]` (six-category read-only diagnosis and derived-only repair).
- Agent wiring: `adapter-config`, `install` (+`--check`, opt-in `--rules` managed
  instruction guidance), `uninstall`, `hook`.

### MCP stdio server (`agent-memory` / `agent-memory-mcp`)
- 8 tools: `memory_search`, `memory_recall`, `memory_add`, `memory_forget`,
  `memory_dispute`, `memory_promote`, `memory_consolidate`, `memory_review`.

### Agent adapters
- First-class configs for 9 agents (`claude-code`, `codex`, `devin`, `droid`,
  `kimi`, `minimax`, `omp`, `opencode`, `amp`) covering JSON and TOML dialects.
- `memory install` / `uninstall` / `install --check`: idempotent per-agent
  MCP+hook writes, `.bak` backups, status reporting
  (`installed`/`partial`/`missing`/`broken`); opt-in `--rules` writes one managed
  search/add/correct block into each native global instruction file.
- `TranscriptWatcher` + `memory watch`: universal fallback for agents without
  hooks or MCP.
- 4 lifecycle hook events (`session-start`, `pre-prompt`, `post-response`,
  `stop`); stdin payloads, per-agent event-name translation.

### Consolidation (4-tier extraction)
- Tier 1: agent-driven MCP extraction (prompt + JSON schema).
- Tier 2: headless CLI subprocess fallback (`extractor.cli_command`).
- Tier 3: HTTP API fallback (`extractor.api_base_url`).
- Deterministic heuristic extractor (preferences, resolved errors, decisions,
  open TODOs) always available offline.
- Deterministic gates: lazy L1→L2 merge, contradiction/supersession, staged
  L3 promotion via `memory review`.

### Skills
- Procedural `SKILL.md` records with trigger fingerprints (`tool`,
  `error_class`, `os`, `path_glob`), `check.sh`, `success_rate`, and
  `memory evolve-skill` v+1 patching.

### Quality pipeline (`scripts/check_all.sh` & `scripts/check_all.ps1`)
- ruff lint+format, mypy --strict, vulture, deptry, AGENTS.md/docs freshness,
  generated-docs drift, `scripts/sync_requirements.py --check`, pytest
  (coverage ≥65% + invariant oracle), and `memory eval` regression gate.

## 2. Highlights in 0.2.0 (since 0.1.0)

| Area | Addition |
|---|---|
| Multi-machine sync | `memory remote-sync` — Git-backed synchronization for `memories/`, `config.yaml`, and `.gitignore` with automatic pull/rebase, `sync --rebuild`, and push |
| CLI & MCP | `memory promote <id>` + `memory_promote` MCP tool; `memory watch <dir>` CLI command |
| Installer | `memory install --check` status report; `memory uninstall` (removes only Agent Memory entries across all dialects) |
| Retrieval | Episodic intent edge: temporal markers (`"last session"`) beat bare verbs (`"deploy"`) on ties — episodic Recall@5 0.75 → 1.0 |
| Benchmark | Fixture pack expanded to 40 queries over 38 records (12 near-miss engineering distractors, longer noisy bodies); 51 fixtures per run |
| Ops & Cross-platform | `scripts/sync_requirements.py` (`--check`) + `validate_docs.py` lockfile guard; `scripts/check_all.sh` + `scripts/check_all.ps1` |
| Coverage | High in-process test coverage across `mcp_server.py` (92%), `adapters.py` (90%), `cli.py` (89%), `consolidate.py` (74%), and `skills.py` (70%); overall 83% |
| Packaging | MIT LICENSE, CONTRIBUTING, SECURITY, CHANGELOG, `py.typed`, PyPI classifiers |

Current scorecard: Recall@5 = 1.00 across semantic/episodic/procedural,
Precision@5 = 0.82–0.90, p95 ≈ 25 ms.

## 3. Completed roadmap items (plan.md Phases 1–4)

All items from `plan.md` Phases 1–4 and the 0.2.0 hardening cycle are now complete:
1. **Git-based multi-machine sync helper (`memory remote-sync`)** — Shipped in `0.2.0`.
2. **In-process coverage expansion (`adapters.py`, `cli.py`, `consolidate.py`, `skills.py`)** — Shipped in `0.2.0`.
3. **MCP surface parity (`memory_promote`)** — Shipped in `0.2.0` (8 MCP tools; `memory watch` remains CLI-only by design as a long-running poller).
4. **0.2.0 release cut** — Shipped in `0.2.0`.
5. **Evaluation fixture corpus diversification** — Shipped in `0.2.0` (38 records including 12 near-miss distractors and multi-paragraph noisy bodies).
6. **Requirements regeneration helper (`scripts/sync_requirements.py`)** — Shipped in `0.2.0`.
7. **Windows verification script (`scripts/check_all.ps1`)** — Shipped in `0.2.0`.

### Explicit non-goals (plan.md §3)
Team governance/ACLs, code-graph indexing, general wiki platforms (title/path
resolution, link editing UI), unstructured mid-conversation auto-writes, and any
background daemon — keep it that way. Scoped memory-ID links and their derived
graph are supported; they are not a wiki engine.
