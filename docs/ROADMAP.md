# Agent Memory — Status & Roadmap

Snapshot of master @ `cdb32ec` (2026-10-26). For the original design spec see
[`plan.md`](../plan.md); for module contracts see
[`src/agent_memory/INTERFACES.md`](../src/agent_memory/INTERFACES.md).

## 1. Current features (shipped)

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

### CLI (`memory`, 23 subcommands)
- Memory ops: `add`, `search`, `recall`, `forget`, `dispute`, `promote`,
  `explain`, `drill-down`, `review`, `sync`.
- Lifecycle: `consolidate`, `telemetry`, `session-start`, `gc`, `evolve-skill`.
- Cold start: `import-docs`, `import-transcripts`.
- Ops/quality: `eval` (exits non-zero on regression), `watch`.
- Agent wiring: `adapter-config`, `install` (+`--check`), `uninstall`, `hook`.

### MCP stdio server (`agent-memory` / `agent-memory-mcp`)
- 7 tools: `memory_search`, `memory_recall`, `memory_add`, `memory_forget`,
  `memory_dispute`, `memory_consolidate`, `memory_review`.

### Agent adapters
- First-class configs for 9 agents (`claude-code`, `codex`, `devin`, `droid`,
  `kimi`, `minimax`, `omp`, `opencode`, `amp`) covering JSON and TOML dialects.
- `memory install` / `uninstall` / `install --check`: idempotent per-agent
  MCP+hook writes, `.bak` backups, status reporting
  (`installed`/`partial`/`missing`/`broken`).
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

### Quality pipeline (`scripts/check_all.sh`)
- ruff lint+format, mypy --strict, vulture, deptry, AGENTS.md/docs freshness,
  generated-docs drift, pytest (coverage ≥65% + invariant oracle), `memory
  eval` regression gate, and `requirements.txt`↔`uv.lock` pin sync.

## 2. New features (unreleased, since 0.1.0)

| Area | Addition |
|---|---|
| CLI | `memory watch <dir>` — TranscriptWatcher as a command (`--once`, `--interval`, `--session-timeout`, `--state-file`) |
| Installer | `memory install --check` status report; `memory uninstall` (removes only Agent Memory entries, all dialects) |
| CLI | `memory promote <id>` — move/copy records between project and global scope |
| Retrieval | Episodic intent edge: temporal markers (`"last session"`) beat bare verbs (`"deploy"`) on ties — episodic Recall@5 0.75 → 1.0 |
| Benchmark | Fixture pack 27 → 40 cases; 51 fixtures per run (plan.md ~50 target met); mcp_server.py coverage 0% → 92% |
| Ops | `requirements.txt`↔`uv.lock` drift guard in `validate_docs.py` |
| Packaging | MIT LICENSE, CONTRIBUTING, SECURITY, CHANGELOG, `py.typed`, PyPI classifiers, `check_all.sh` |

Current scorecard: Recall@5 = 1.00 across semantic/episodic/procedural,
Precision@5 = 0.84–0.90, p95 ≈ 20 ms.

## 3. Next steps

Ordered by value/effort. Only item 1 remains from the plan.md roadmap;
the rest are hardening work surfaced this cycle.

1. **Git-based multi-machine sync helper** *(plan.md Phase 4, last declared
   item)* — `.agent-memory/memories/` is already git-committable; the helper
   is a thin wrapper (e.g. `memory remote-sync` or documented recipe) that
   pulls, runs `memory sync --rebuild`, and pushes. Open design questions:
   remote layout (bare repo vs. submodule vs. per-scope remote), conflict
   semantics (Markdown is merge-friendly; `memory.db` is derived and never
   committed), and whether transcripts/ and working/ ever sync (probably
   not — they're machine-local by design).
2. **Coverage on the remaining thin spots** — `adapters.py` 28%,
   `cli.py` 40%, `consolidate.py` 67%, `skills.py` 65%. Targets: watcher
   internals, tier-2/3 extraction paths, CLI dispatch tails, skill
   evolution edges.
3. **MCP surface parity decision** — `promote` and `watch` are CLI-only;
   decide whether `memory_promote` belongs in the 7-tool MCP surface
   (watch is a long-running poller — probably stays CLI-only).
4. **Cut 0.2.0** — the Unreleased changelog section is full; version bump,
   tag, and regenerate `docs/CLI_AND_MCP_REFERENCE.md` at release.
5. **Fixture diversification** — the eval corpus is still homogeneous;
   longer/noisier bodies and more distractor families would make the gate
   harder to game.
6. **Requirements regeneration helper** — a `scripts/` wrapper around
   `uv export` that rewrites `requirements.txt` in canonical form, so
   fixing drift is one command instead of manual editing.
7. **Windows hardening** — the 0.1.x Windows fixes landed without CI;
   consider a documented `check_all.ps1` or WSL-based verification path
   (full CI stays out of scope by design).

### Explicit non-goals (plan.md §3)
Team governance/ACLs, code-graph indexing, wiki link graphs, unstructured
mid-conversation auto-writes, and any background daemon — keep it that way.
