# Agent Memory — Status & Roadmap

Snapshot of `v0.4.0` (2026-12-01). Section 1 covers the baseline shipped through
`v0.3.0`; Section 1b covers the `v0.4.0` additions; Section 5 tracks the
post-`0.4.0` forward roadmap. For the original design spec see
[`plan.md`](../plan.md); for module contracts see
[`src/agent_memory/INTERFACES.md`](../src/agent_memory/INTERFACES.md).

## 1. Baseline features (shipped through 0.3.0)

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

### CLI (`memory`, 30 subcommands)
- Memory ops: `add`, `search`, `recall`, `correct`, `forget`, `dispute`,
  `promote`, `explain`, `drill-down`, `review`, `sync`, `remote-sync`, `graph`,
  `categories`, `grep`.
- Lifecycle: `consolidate`, `telemetry`, `session-start`, `gc`, `evolve-skill`.
- Cold start: `import-docs`, `import-transcripts`.
- Maintenance/quality: `eval` (exits non-zero on regression), `watch`,
  `snapshot` (`create`/`list`/`diff`/`restore` with read-only preview and safety
  backup), `doctor [--fix]` (six-category read-only diagnosis and derived-only
  repair).
- Agent wiring: `adapter-config`, `install` (`--check`, opt-in `--rules` managed
  instruction guidance), `uninstall`, `hook`.

### MCP stdio server (`agent-memory` / `agent-memory-mcp`)
- 12 tools: `memory_search`, `memory_recall`, `memory_add`, `memory_correct`,
  `memory_edit`, `memory_search_replace`, `memory_grep`, `memory_forget`,
  `memory_dispute`, `memory_promote`, `memory_consolidate`, `memory_review`.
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

## 1b. Shipped in 0.4.0 (since 0.3.0)

Landed after the v0.3.0 cut and shipped in `v0.4.0`. Every addition keeps prior
behavior when the new option is omitted.

### Composable filters
- `memory search --filter` (repeatable; repeated flags are AND-ed) and the
  `filters` argument of `memory_search` narrow a ranked result set through a
  dependency-free, SQL-free filter AST in `filters.py`.
- Logical combinators `and`/`or`/`not` (aliases `$and`/`$or`/`$not`,
  `all`/`any`/`none`), field operators (`eq`, `ne`, `in`, `nin`, `contains`,
  `gt`, `gte`, `lt`, `lte`, `exists`, `startswith`, `endswith`, `regex`),
  dotted metadata paths (`metadata.env`) and metadata shorthand. A bare
  `key=value` string is accepted as a convenience.
- Filtering is post-ranking and only narrows; hard lifecycle filters stay in
  the shared eligibility policy, so a filter can never widen a result set.

### Categories, metadata and TTL
- `memory add` / `memory correct` gained `--category` (repeatable,
  order-preserving dedupe), `--metadata` (JSON object), `--expires-at` (ISO
  timestamp) and `--ttl` (`session`, `30d`, `90d`, `permanent`, `Nd`); the MCP
  tools gained `categories`, `metadata`, `expires_at` and `ttl_policy`.
- Both new fields round-trip through Markdown and SQLite, are redacted and
  scanned before storage, and are part of the payload-bound review
  fingerprint, so a meaningful edit restages a reviewed record.
- An elapsed expiry makes a record ineligible for retrieval, session bundles,
  skill matching and graph endpoints, and `memory gc` archives expired
  non-staged records instead of leaving them to decay.

### Self-edit surfaces
- `memory_edit` patches an existing record's summary, body, entities,
  categories and/or metadata (omitted fields preserved);
  `memory_search_replace` replaces every occurrence of one literal pattern in a
  record's body and reports `pattern_not_found` when nothing matches.
- Both resolve their target through the shared correction surface (exact ID or
  a uniquely resolving query, never a ranked guess) and route through `correct`,
  so the same amendment/pending-proposal gates apply and approved content is
  never changed without review.

### Async consolidation queue
- `memory hook --async-consolidation` affects only the `stop` event: the
  session is written to the durable `<scope>/queue/` directory and a detached
  worker (`python -m agent_memory.consolidate`) is spawned, so the hook returns
  `status: "queued"` immediately.
- The queue entry is the source of truth and survives the hook process, a
  worker that could not be spawned and a machine restart;
  `process_consolidation_queue` drains every pending job in order and is
  importable for in-process use. Queued jobs run the same engine ingestion
  gates as the inline path.

### Temporal memory links
- `memory_links` gained `valid_from`, `valid_to` and `invalidated_reason`; a
  real supersession derives an `invalidates` edge beside its `supersedes` edge,
  and an L3 promotion clone derives `promotes` only.
- A current search drops any record an active successor invalidates, which
  catches a predecessor whose own `superseded_by` frontmatter is stale or
  absent. `--as-of` and `--include-archived` reads deliberately skip that drop,
  and a staged proposal never retires its target.

### Category namespace and subtree-scoped search
- A `/` in a category makes it a path. Ancestors are derived, not authored:
  canonical frontmatter keeps the typed casing and a disposable
  `memory_categories` table materializes `(memory_id, path, leaf)` for every
  ancestor, maintained in the same transaction as the record row and rebuilt by
  `sync(rebuild=True)` and by `memory doctor --fix`.
- `memory search --category auth` scopes to the whole `auth` subtree. The scope
  resolves after every channel has contributed and before ranking and before
  link-expansion seeds, so an out-of-scope record can neither earn RRF rank nor
  drag its neighbours in on a one-hop edge. An unknown path narrows to nothing;
  an empty path means "no scope"; `--as-of` reads stay unscoped.
- `memory categories [prefix]` lists the tree per scope with direct
  (`records`) and subtree (`subtree_records`) counts from a single statement, so
  a wide tree cannot introduce an N+1 query.
- The oracle counts the category index as part of the Markdown ↔ SQLite
  bijection, and the doctor reports drift as `drift.category_missing`,
  `drift.category_stale`, `drift.category_leaf` and `drift.category_orphan`.

### Literal grep over canonical Markdown
- `memory grep <pattern>` (MCP `memory_grep`) answers "where does this exact
  string appear?" against the canonical files themselves, with `--regex`,
  `--ignore-case`, `--context` (≤5 lines) and `--limit`.
- It is deliberately not a retrieval path: no ranking, no embeddings, no
  eligibility filter, and it never opens, creates or trusts the derived index —
  so a hand-edited file the index has never seen is searched, and a scope that
  was never indexed still answers.
- Every matched line is redacted again before it is returned, malformed files
  are skipped with a stable reason, and `truncated` marks a capped answer.

### Cross-project comparison and shared benchmark
- `conformance/` is a development-only package that runs one shared behavioural
  contract and one shared retrieval benchmark against this engine and against
  real peer implementations, each in its own interpreter. It is not shipped in
  the wheel and it changes no engine behaviour.
- Executable here: this repository, the Tigerless `agent-memory` core,
  Semantica's `AgentMemory` and the Xerj agent-memory REST API. The other
  eight cloned projects are covered by a source-backed review only — their
  documented quality paths need provider credentials, model downloads or a
  service stack that a credential-free local run cannot provide.
- `benchmarks/fixtures/memory_comparison.json` is a synthetic 40-record /
  24-query corpus with explicit gold ids; the measured reports land in
  `benchmarks/results/`.
- The comparison, the feature matrix and the prioritised adoption shortlist
  live in [`docs/MEMORY_PROJECT_COMPARISON.md`](MEMORY_PROJECT_COMPARISON.md).
  **No engine change is authorised by that shortlist yet**: the shortlist is a
  decision, this work is the evidence for it.

## 2. Highlights in 0.3.0 (since 0.2.0)

| Area | Addition |
|---|---|
| Safety | Provenance trust, heuristic poisoning scanner, staged quarantine on every ingress route, payload-bound approval and skill-script bundles |
| Disclosure | `l0`/`l1`/`l2` tiers for search/recall (CLI + MCP) independent of distillation levels; memory-content line slicing |
| Correction | Exact-ID/unique-query `memory correct` and `memory_correct`; same-ID revisions, new-ID supersession, pending amendments and half-open as-of reads |
| Links | Authored links/evolution/wikilinks, dangling diagnostics, bounded link retrieval, embedding automatic neighbors with effective-space tracking, `memory graph` |
| Maintenance | Immutable scoped snapshots with safe restore, read-only six-category `memory doctor`, opt-in `memory install --rules` |
| Release | v0.3.0 docs, nested generated CLI/MCP reference, metadata/lockfile/changelog parity, Windows gate eval isolation |

Highlights in `0.4.0` (since `0.3.0`): composable post-ranking search filters,
categories/metadata/TTL fields with expiry-aware eligibility, `memory_edit` and
`memory_search_replace` self-edit surfaces behind the existing correction
gates, an async Stop-hook consolidation queue with a detached worker, temporal
memory links whose `invalidates` edges let a current search retire a
predecessor whose own frontmatter is stale, a derived category namespace with
subtree-scoped search (`memory search --category`, `memory categories`), a
literal `memory grep` over canonical Markdown that never touches the index,
architecture/flag/security quality gates, and indexing/retrieval/sync
performance optimizations.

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

## 5. Forward roadmap (post-0.4.0)

Source of candidates: the adoption shortlist in
[MEMORY_PROJECT_COMPARISON.md](MEMORY_PROJECT_COMPARISON.md) §9, the shared
benchmark gaps in `benchmarks/results/external_benchmarks.md`, and the
`0.4.0` baseline listed in §1b. Items are ordered by dependency, not by date.
"Measure" items change no behaviour until a benchmark justifies them.

### Phase 0 — Cut 0.4.0 — shipped
- Released the §1b work (filters, categories/TTL, self-edit, async queue,
  temporal links, category namespace, `memory grep`, quality gates and
  performance optimizations) via `.factory/skills/release-checklist`: version,
  changelog, lockfile parity, installed metadata and generated CLI/MCP
  reference.
- Refreshed `benchmarks/results/quality-metrics.md` and JSONL history.

### Phase 1 — Trust and test quality — shipped
- **A5 Stateful invariant testing** (shipped: `tests/test_stateful_machine.py`):
  Hypothesis state machine applying arbitrary add/correct/dispute/forget/
  hand-edit/hand-delete/gc/export-import sequences, asserting the laws in
  `tests/invariants.py` after every step. Test-only change.
- **A1 Erasure receipt on `memory forget`** (shipped: `receipts/erasures.jsonl`,
  `memory forget --reason`): auditable receipt in the scope's
  canonical tree; must not contain deleted content.
- **Abstention policy** (shipped: `--min-coverage` / `min_coverage`, query-term coverage rather than RRF score): the benchmarks show 0.0 hit on adversarial/abstention
  categories and no engine returns "nothing relevant". Add a score-threshold
  or margin-based abstain option for `search`/`recall` (opt-in, default
  unchanged), measured on the LoCoMo/LongMemEval-shaped local fixtures.
  Shipped as `--min-coverage`; `benchmarks/run_benchmark.py` now reports an
  abstention sweep over 8 unanswerable pack turns. At 0.5 it abstains on 7/8
  while mean Recall@5 holds at 0.97 and Precision@5 rises 0.81 -> 0.89.

### Phase 2 — Retrieval quality (measure first)
- **A3 Query-length-aware lexical/dense weighting** inside RRF.
- **M5 Adaptive RRF k** and **M4 rerank leg** as benchmark experiments.
  Fixed-k sweep measured (`benchmarks/results/rrf-k-sweep.md`): lower k raises
  MRR@5 (0.90 -> 0.95 at k = 30) but costs Precision@5 (0.82 -> 0.76); the
  default stays 60. Query-length-adaptive k shows the same trade-off in every
  bucket, so it was not pursued. M4 shipped as opt-in
  `retrieval.coverage_rerank_weight` (`benchmarks/results/coverage-rerank.md`):
  at 0.5, pack MRR@5 rises from 0.84 to 0.97 and recall to 1.00, while
  Precision@5 drops from 0.76 to 0.73, so the default stays off. Raising the
  per-channel candidate floor from 30 to 60 (`benchmarks/results/candidate-pool.md`)
  lifts pack Precision@5 from 0.76 to 0.80 for about 5 ms of p95. With the new
  floor, w = 0.5 holds the old Precision@5 (0.76), which makes it a
  default-on candidate.
- Grow the fixture corpus beyond 40 records/24 queries so deltas are
  statistically meaningful; track per-category metrics in the eval gate.
  Per-tag Recall@5 and MRR@5 are now reported by `benchmarks/run_benchmark.py`;
  12 `hard` pack cases (terse, typo and vocabulary-mismatch phrasings) take
  the scorecard off saturation: pack MRR@5 0.84, procedural Recall@5 0.94, and
  one vocabulary-mismatch miss ("move session state off the cache") for M4 to
  target.
- Exit: any retrieval change must improve or hold per-category metrics and
  stay under the p95 latency target (75 ms).

### Phase 3 — Disclosure and drill-down
- **A2 `outline` disclosure tier** between `l0` and `l2` (shipped: `--tier outline`).
- **A4 Transcript anchors**: confirm what `memory drill-down` already covers,
  then close the remaining gap (anchors in consolidated Markdown that restore
  exact tool calls). Treat the anchor format as a compatibility surface.
  Confirmed covered: `transcript_anchor` is written to the memory's Markdown
  frontmatter and `memory drill-down` returns the anchored turns with their
  exact, redacted `tool_calls`. Pinned by
  `test_drill_down_restores_exact_redacted_tool_calls`.

### Phase 4 — Write-path policy (decide with data)
- **M1 Duplicate collapse on add** (exact-hash collapse shipped in
  `memory add` / `memory_add`; semantic probe still open): measure near-duplicate rate in real
  sessions; choose exact-hash collapse vs semantic probe. Measurement
  shipped: `memory stats` reports `health.near_duplicates`, the active pairs
  at the configured L2 merge Jaccard threshold (`l2_merge_jaccard_threshold`, default 0.75) that exact-hash collapse lets
  through. Decide the semantic probe once real vaults report this number.
- **M2 Perspective-indexed memory (`observed_by`)**: prototype only.
- **M3 Cascade erase**: revisit only if vectors/graph gain independent
  lifetimes.

### Phase 5 — Maintainability
- Split the largest modules (`store.py`, `skills.py`, `retrieval.py`,
  `doctor.py`) along existing import-linter layers without behaviour change.
- Add more adapters through the existing `memory install` / `adapter-config`
  path as agents expose hooks or MCP.
- Keep CI-free local gate fast: track test duration (currently ~3m40s) in
  quality metrics and set a budget.

### Out of scope (unchanged)
Team governance/ACLs, code-graph indexing, wiki platform features, unstructured
mid-conversation auto-writes, background daemons, cloud/multi-tenant serving.
