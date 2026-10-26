# Agent Memory — Status & Roadmap

Snapshot of `v0.3.0` (2026-10-26). For the original design spec see
[`plan.md`](../plan.md); for module contracts see
[`src/agent_memory/INTERFACES.md`](../src/agent_memory/INTERFACES.md).

## 1. Current features (shipped in 0.3.0)

### Safety foundation
- Inspectable provenance trust: `source.trust` (`user`, `verified_agent`,
  `transcript`, `untrusted`) round-trips through Markdown and SQLite. It is a
  claim, not authentication; legacy records read as `untrusted`.
- Dependency-free poisoning scanner with stable finding codes and no raw-secret
  excerpts. Scanner-positive payloads are staged for `memory review` instead of
  becoming active memories or skill scripts.
- Shared eligibility policy for retrieval, session bundles, skill matching and
  graph endpoints, so quarantined records cannot steer injection.
- Payload-bound review approval: meaningful content/script edits and new
  findings require renewed review; telemetry, provenance, index rebuilds and
  scope moves preserve it. Generated `core.md` bullets carry owner markers so
  only owned lines are retracted.

### Store & data model
- Canonical Markdown + YAML frontmatter under `.agent-memory/memories/`
  (`semantic/`, `episodic/`, `skills/`, `staging/`, `archive/`, `core.md`) —
  every record is `cat`/`grep`/`git diff`-able.
- Rebuildable per-scope SQLite WAL index: FTS5 BM25 + 384-dim cosine vectors
  (`sqlite-vec`/`fastembed` optional, deterministic hash-embedding fallback) +
  1-hop entity co-occurrence graph + derived memory links, fused via RRF (k=60).
- Physically isolated scopes: project (`<repo>/.agent-memory/`, git-committable)
  and global (`~/.agent-memory/`).
- L0→L3 progressive distillation: raw transcripts → L1 atoms → lazy-merged L2
  scenarios → human-gated L3 `core.md`.
- Secret redaction before any write (transcripts and memory content alike),
  bi-temporal `--as-of` search, file staleness detector, L0 anchor persistence,
  L3↔L2 heat swap.

### Retrieval, links and correction
- `hybrid_search`: query understanding (entities, tokens, intent) → FTS +
  vector + entity + bounded link channels → RRF → deterministic rerank (type
  prior, status weight, recency decay, recall/ignore telemetry).
- Progressive disclosure independent of distillation level: `l0` compact
  abstract, `l1` bounded overview with entities/anchors, `l2` full selected
  revision. Omitted tiers preserve the legacy text and summary-only JSON.
- Memory-content line slicing (`memory drill-down --content` and MCP
  `memory_recall`) with 1-based inclusive ranges, redaction, EOF clipping and a
  200-line bound.
- Authored links/evolution and same-scope `[[memory-id]]` wikilinks indexed as
  explicit edges; dangling authored targets stay inspectable but untraversable.
- Embedding-derived automatic neighbors: up to three same-scope eligible
  records sharing a normalized entity/tag with cosine ≥ 0.65, ordered by
  cosine then ID. Vectors track content plus effective
  backend/model/dimension/algorithm fingerprints; stale, unknown and mixed
  spaces are refreshed or excluded, never compared.
- Bounded link expansion in search: five seeds, three neighbors per seed,
  fifteen unique candidates, one hop. As-of reads omit current automatic edges.
- `memory correct` / `memory_correct`: exact-ID or uniquely resolved query
  targeting, same-ID amendments with canonical revisions, new-ID supersession,
  and pending amendments for verified/core/reviewed/suspicious targets.
- `memory graph [id]`: scoped direction/relation/origin inspection, automatic
  score/backend identity, dangling diagnostics and bounded authored evolution.
  `--record-recommendations` is the only explicit write and touches only the
  inspected record.
- Stratified `session-start` bundle: core.md + open loops + file-matched facts
  + global preferences, with recent-ignored novelty suppression.
- Closed-loop recall telemetry (`used | ignored | harmful`) feeding rerank
  and L3 promotion/demotion.

### CLI (`memory`, 28 subcommands)
- Memory ops: `add`, `search`, `recall`, `correct`, `forget`, `dispute`,
  `promote`, `explain`, `drill-down`, `review`, `sync`, `remote-sync`, `graph`.
- Lifecycle: `consolidate`, `telemetry`, `session-start`, `gc`, `evolve-skill`.
- Cold start: `import-docs`, `import-transcripts`.
- Maintenance/quality: `eval` (exits non-zero on regression), `watch`,
  `snapshot` (`create`/`list`/`diff`/`restore` with read-only preview and safety
  backup), `doctor [--fix]` (six-category read-only diagnosis and derived-only
  repair).
- Agent wiring: `adapter-config`, `install` (`--check`, opt-in `--rules` managed
  instruction guidance), `uninstall`, `hook`.

### MCP stdio server (`agent-memory` / `agent-memory-mcp`)
- 9 tools: `memory_search`, `memory_recall`, `memory_add`, `memory_correct`,
  `memory_forget`, `memory_dispute`, `memory_promote`, `memory_consolidate`,
  `memory_review`.
- Disclosure tiers, memory-content drill-down, correction modes and trust are
  available through the same MCP tools as the CLI.

### Agent adapters
- First-class configs for 9 agents (`claude-code`, `codex`, `devin`, `droid`,
  `kimi`, `minimax`, `omp`, `opencode`, `amp`) covering JSON and TOML dialects.
- `memory install` / `uninstall` / `install --check`: idempotent per-agent
  MCP+hook writes, `.bak` backups, status reporting
  (`installed`/`partial`/`missing`/`broken`); opt-in `--rules` writes one managed
  search/add/correct block into each native global instruction file and reports
  known loader/shadowing caveats without claiming injection.
- `TranscriptWatcher` + `memory watch`: universal fallback for agents without
  hooks or MCP.
- 4 lifecycle hook events (`session-start`, `pre-prompt`, `post-response`,
  `stop`); stdin payloads, per-agent event-name translation.

### Maintenance
- `memory snapshot create|list|diff|restore`: immutable scoped manifests of
  canonical memories/skill assets/core plus `config.yaml` presence, excluding
  derived indexes, runtime state, Git metadata and previous snapshots. Preview
  is read-only; restore validates input, publishes a mandatory pre-restore
  safety snapshot, replaces exactly the owned canonical set and rebuilds the
  derived index.
- `memory doctor [--fix]`: read-only six-category diagnosis of links, anchors,
  duplicates, queue, core budget and index/vector/link drift, with stable codes
  and a documented 0-100 score. `--fix` rebuilds only derived drift and reports
  what remains; it never edits or approves canonical content.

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
  `memory evolve-skill` v+1 patching. Script bundles share the payload-bound
  review and quarantine rules.

### Quality pipeline (`scripts/check_all.sh` & `scripts/check_all.ps1`)
- ruff lint+format, mypy --strict, vulture, deptry, AGENTS.md/docs freshness,
  generated-docs drift, `scripts/sync_requirements.py --check`, release
  version/changelog/lockfile parity, pytest (coverage ≥65% + invariant oracle),
  and `memory eval` regression gate. Both gates point eval at disposable
  project/global scopes.

## 2. Highlights in 0.3.0 (since 0.2.0)

| Area | Addition |
|---|---|
| Safety | Provenance trust, heuristic poisoning scanner, staged quarantine on every ingress route, payload-bound approval and skill-script bundles |
| Disclosure | `l0`/`l1`/`l2` tiers for search/recall (CLI + MCP) independent of distillation levels; memory-content line slicing |
| Correction | Exact-ID/unique-query `memory correct` and `memory_correct`; same-ID revisions, new-ID supersession, pending amendments and half-open as-of reads |
| Links | Authored links/evolution/wikilinks, dangling diagnostics, bounded link retrieval, embedding automatic neighbors with effective-space tracking, `memory graph` |
| Maintenance | Immutable scoped snapshots with safe restore, read-only six-category `memory doctor`, opt-in `memory install --rules` |
| Release | v0.3.0 docs, nested generated CLI/MCP reference, metadata/lockfile/changelog parity, Windows gate eval isolation |

Local fixture scorecard (run `.venv/bin/memory eval`; these are repository
fixtures, not external benchmarks): Recall@5 = 1.00 for semantic, episodic and
procedural; Precision@5 = 0.93; p95 ≈ 25.5 ms.

## 3. Roadmap completion

All six v0.3.0 roadmap areas are implemented and documented:

1. **Safety foundation** — implemented.
2. **Disclosure and memory-content drill-down** — implemented.
3. **Links, embedding neighbors and graph inspection** — implemented.
4. **Correction, revisions and as-of behavior** — implemented.
5. **Scoped snapshots and doctor** — implemented.
6. **Optional steering rules and v0.3.0 release** — implemented.

Previously shipped in `0.2.0`:
1. **Git-based multi-machine sync helper (`memory remote-sync`)**.
2. **In-process coverage expansion (`adapters.py`, `cli.py`, `consolidate.py`, `skills.py`)**.
3. **MCP surface parity (`memory_promote`)**; `memory watch` remains CLI-only by
   design as a long-running poller.
4. **0.2.0 release cut**.
5. **Evaluation fixture corpus diversification**.
6. **Requirements regeneration helper (`scripts/sync_requirements.py`)**.
7. **Windows verification script (`scripts/check_all.ps1`)**.

## 4. Design rationale and non-goals

The approved design compares two failure modes rather than making benchmark
claims about named external projects: heavyweight team-memory stacks require
extra services and credentials, while naive prompt injection accumulates
untrusted text until the agent stops relying on it. Agent Memory keeps the
distillation discipline (provenance, review gates, decay, skills) in one local
process with Markdown as the inspectable source of truth. The comparison is a
design rationale, not a measured claim about any other project.

Explicit non-goals remain: team governance/ACLs, code-graph indexing, general
wiki platforms (title/path resolution, link-editing UI), unstructured
mid-conversation auto-writes, background daemons, and GitHub automation. Scoped
memory-ID links and their derived graph are supported; they are not a wiki
engine.
