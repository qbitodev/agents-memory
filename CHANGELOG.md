# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning follows
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- **Opt-in coverage rerank**: `retrieval.coverage_rerank_weight` (default 0)
  multiplies fused scores by `1 + w * query_coverage`. At 0.5, pack MRR@5
  rises from 0.84 to 0.97 (see `benchmarks/results/coverage-rerank.md`).
- **Hard benchmark cases**: 12 `hard` pack turns (terse, typo, vocabulary
  mismatch) over existing records; pack MRR@5 drops 0.90 -> 0.84 and
  procedural Recall@5 to 0.94, so retrieval experiments have headroom.
- **RRF k sweep**: `benchmarks/rrf_k_sweep.py` and
  `benchmarks/results/rrf-k-sweep.md` measure the MRR@5 / Precision@5
  trade-off of RRF `k` (default unchanged).
- **Benchmark per-tag recall and MRR@5**: `run_eval` reports
  `recall_at_5_by_tag` and `mrr_at_5`; the scorecard prints the pack's per-tag
  table (reported, not gated).
- **Abstention benchmark**: the eval pack gains 8 unanswerable `intent: abstain`
  turns; `run_eval(min_coverage=...)` reports `abstention_rate`, and the
  benchmark scorecard prints a `--min-coverage` sweep (reported, not gated).
- **Search abstention**: `memory search --min-coverage X` and `memory_search(min_coverage=X)`
  drop results covering less than fraction `X` (0-1) of the query's terms and
  entities (`abstention.py`), so an empty result is an explicit "nothing
  relevant" answer. Omitting it keeps ranking and output unchanged.
- **Erasure receipts**: `memory forget` / `memory_forget` append a content-free
  receipt (id, scope, type, level, status, timestamps, redacted `--reason`)
  to `<scope>/receipts/erasures.jsonl` and return it. Receipts never hold the
  summary, body, entities or a digest of the erased memory (`erasure.py`).
- **`outline` disclosure tier**: `--tier outline` on `search`/`recall` (and the
  MCP `tier` argument) returns the body's Markdown heading structure — level,
  text and 1-based content line number for `memory_get` slicing — without any
  body prose. Headings inside fenced code are ignored; at most 40 are listed.
- **`memory stats` near-duplicate health**: `health.near_duplicates` counts
  active pairs at the L2 merge Jaccard threshold (null above 2000 active
  records), giving roadmap M1 the data to choose a semantic duplicate probe.
- **Stateful invariant machine**: a Hypothesis `RuleBasedStateMachine`
  (`tests/test_stateful_machine.py`) drives random add/correct/dispute/forget/
  hand-edit/delete/gc/export-import sequences and checks every invariant law
  after each step. `hypothesis` joins the `dev` extra.
- **MCP parity**: `memory_explain`, `memory_graph` (read-only; recording
  recommendations stays CLI-only) and `memory_categories` expose the matching
  CLI commands to agents. `memory_explain` withholds the summary and
  transcript excerpts of quarantined records.
- **`memory stats`** / `memory_stats`: read-only per-scope counts by type,
  level, status and top-level category; health counts (expired, stale after
  `--stale-days`, default 90, and staged); and recall telemetry
  (used/ignored/harmful events and `used_rate`) (`stats.py`).
- **Export/import bundles**: `memory export [--scope] [--output]` /
  `memory_export` write a redacted JSONL bundle (header + one eligible memory
  per line); `memory import BUNDLE [--scope]` / `memory_import` re-add each
  entry through the normal add path, so redaction, ingress scanning and
  exact-duplicate collapse run again. Imported records carry `untrusted`
  provenance, `verified` confidence is downgraded to `user-stated`, and
  imported skills always arrive as staged proposals (`portable.py`).
- **Duplicate collapse on add**: `memory add` and `memory_add` reuse an active
  memory of the same type and scope whose redacted summary and body match
  exactly (whitespace- and case-insensitive) and return it with
  `"duplicate": true` instead of writing a second file (`dedupe.py`).
  `--allow-duplicate` / `allow_duplicate=True` restores the old behaviour.
  Archived, superseded (including successor-invalidated), staged, expired and
  TTL-bound records never absorb a write; skills and TTL-bound writes are
  never collapsed. The scope is synced first so hand edits are honoured.

### Fixed
- Structured transcript redaction no longer replaces ordinary sentences with
  `[REDACTED]`; only whitespace-free opaque values and `Bearer`/`Basic`
  credentials are masked.
- `memory gc` near-duplicate merge picks its keeper deterministically (highest
  recall count/version, then oldest, then lowest ID) instead of depending on
  `created_at` tie order.

### Changed
- **Per-channel candidate floor 30 -> 60** in `hybrid_search`: pack
  Precision@5 rises from 0.76 to 0.80 with MRR@5 and recall unchanged and
  about 5 ms more p95 (`benchmarks/results/candidate-pool.md`).
- `MemoryEngine.remote_sync` delegates to the new `remote_sync` module, bringing
  `engine.py` back under the 1200-line gate.
- Test suite pruned from 776 to 379 cases, keeping per-test coverage-unique
  tests, security/invariant suites and one real CLI/MCP flow per surface.

## [0.4.0] - 2026-12-01

### Added
- **Code quality metrics reporting**: `scripts/quality_metrics.py` runs the
  test suite (with and without coverage), the static checks, the security
  review and the feature-flag census, and persists one snapshot to
  `benchmarks/results/quality-metrics.md` plus an append-only JSONL history in
  `benchmarks/results/quality-metrics.jsonl` (last 200 runs), so coverage,
  test duration, check verdicts and size profile are tracked locally without
  any external dashboard.
- **Agent skills packages**: Claude-standard `.factory/skills/` entries for
  `memory-operations`, `quality-gate` and `release-checklist`, so coding agents
  can follow the project's memory, gate and release workflows without
  re-deriving them from AGENTS.md.
- **Architecture boundary enforcement**: import-linter contracts
  (`[tool.importlinter]`) pin the intended layering (`cli`/`mcp_server` ->
  `engine` -> domain -> `store` -> `models`/`config`), forbid `models` from
  importing any other in-package module and forbid `models` -> `mcp`. The
  seven known delegate/cycle edges are explicitly ignored in the contract.
  Run with `.venv/bin/lint-imports`; also a pre-commit hook and gate step.
- **Dead feature flag detection**: `scripts/check_feature_flags.py` extracts
  the flag registry from `FeatureFlags` via `dataclasses.fields`, counts
  word-boundary references per flag across source/tests/docs/tooling and fails
  (exit 1) when a flag is referenced nowhere outside its definition module.
  TEST-ONLY/DOC-ONLY flags warn without failing.
- **Automated security review generation**: `scripts/security_review.py` scans
  `src/agent_memory` and `scripts/` (AST + regex) for credential-shaped
  strings, `eval`/`exec`, `shell=True`, unsafe YAML/pickle, weak hashes,
  disabled TLS verification, `mktemp`, `os.system` and f-string SQL. It emits
  a Markdown/JSON report with severity, redacted evidence and remediation
  hints; exit 1 only on HIGH findings. Inline
  `# security: allow <RULE> -- reason` markers downgrade a finding to INFO and
  keep the justification visible.
- **Error-to-insight pipeline**: `scripts/error_insights.py` reads the JSONL
  error log written by `capture_exception()` (via `AGENT_MEMORY_ERROR_LOG`),
  groups errors by `error_type|operation|top-frame` fingerprint, ranks them,
  maps each group to a `docs/RUNBOOKS.md` play, and renders suggested issue
  title/body drafts. `--create-issues` files the top groups via `gh` (best
  effort); `--dry-run` prints drafts without calling GitHub.
- **Cross-project conformance and retrieval comparison**: a development-only
  `conformance/` package that runs one shared behavioural contract and one
  shared retrieval benchmark against this engine and against real peer
  implementations, each in its own interpreter. Four engines are executable
  here — this repository, the Tigerless `agent-memory` core, Semantica's
  `AgentMemory` and the Xerj agent-memory REST API — while all eleven cloned
  projects are covered by a source-backed review in
  `docs/MEMORY_PROJECT_COMPARISON.md`. The suite is a development tool: it is
  not part of the production wheel and it does not change engine behaviour.
  `benchmarks/fixtures/memory_comparison.json` is a synthetic 40-record /
  24-query corpus; `benchmarks/results/` holds the measured reports.
- **Composable search filters** for `memory search --filter` (repeatable; repeated
  flags are AND-ed) and the `memory_search` MCP tool (`filters`). A filter is
  `None`, a JSON string, a list (implicit AND), a logical combination
  (`and`/`or`/`not` with the `$and`/`$or`/`$not` and `all`/`any`/`none`
  aliases), an implicit-AND map of field conditions, or a single
  `{"field", "op", "value"}` condition. Field conditions accept equality
  shorthand (`{"type": "semantic"}`), operator dicts (`eq`, `ne`, `in`, `nin`,
  `contains`, `gt`, `gte`, `lt`, `lte`, `exists`, `startswith`, `endswith`,
  `regex` — each with `$`-prefixed aliases), dotted paths (`metadata.env`) and
  metadata shorthand (`{"metadata": {"env": "prod"}}`); a bare `key=value`
  string is accepted as a convenience. Filters are applied after ranking, so
  they narrow a result set without changing scores, and every record the
  channels already returned is still filtered through the same shared
  eligibility policy. `filters.py` is dependency-free and has no SQL surface.
- **Categories and metadata** on records: `memory add`/`memory correct` gained
  `--category` (repeatable, order-preserving dedupe) and `--metadata` (JSON
  object), mirrored by `categories`/`metadata` on `memory_add`,
  `memory_correct` and `memory_edit`. Both round-trip through canonical
  frontmatter and SQLite, are secret-redacted before storage, are covered by
  the poisoning scanner, and are part of the payload-bound review fingerprint,
  so a meaningful edit restages a reviewed record instead of silently changing
  approved content.
- **TTL and explicit expiry**: `memory add --expires-at <ISO>` and `--ttl`
  (`session`, `30d`, `90d`, `permanent`, or `Nd`), mirrored by `expires_at` /
  `ttl_policy` on `memory_add`. An elapsed expiry makes a record ineligible for
  retrieval, session bundles, skill matching and graph endpoints; `memory gc`
  archives explicitly expired non-staged records instead of leaving them to
  decay, and a pending proposal never inherits an expiry it did not ask for.
- **Self-edit surfaces**: the `memory_edit` MCP tool patches an existing
  record's summary, body, entities, categories and/or metadata, and
  `memory_search_replace` replaces every occurrence of a literal pattern inside
  one record's body. Both resolve their target through the shared correction
  surface (exact ID or a query that resolves to exactly one active memory —
  never a ranked guess), and both route through the same amendment gates, so a
  verified, core-backed, previously reviewed or scanner-positive target files a
  payload-bound pending proposal for `memory review` rather than changing
  approved content. An empty pattern or an unknown/ambiguous target fails
  without mutation.
- **Async consolidation on the stop hook**: `memory hook --async-consolidation`
  writes a durable job under `<scope>/queue/` and spawns a detached worker
  (`python -m agent_memory.consolidate`) so the hook returns `queued`
  immediately instead of blocking on extraction. The queue entry is the source
  of truth and survives the hook process, a worker that cannot be spawned and a
  machine restart; a later session or `process_consolidation_queue` drains it.
  Only the `stop` event is affected — `session-start`, `pre-prompt` and
  `post-response` keep their synchronous contract — and the worker runs the
  same engine ingestion gates as the inline path, including staged quarantine.
- **Temporal memory links**: `memory_links` gained `valid_from`, `valid_to` and
  `invalidated_reason`. A real supersession now derives an `invalidates` edge
  (target = predecessor) alongside its `supersedes` edge, and a current search
  hides any record an active successor invalidates even when that record's own
  `superseded_by` frontmatter is stale or absent. `--as-of` reads and
  `--include-archived` reads deliberately still return retired records, and a
  staged proposal or an L3 promotion clone never retires its target: a
  promotion clone records a `promotes` edge and no `invalidates` edge, because
  it is provenance rather than a replacement.
- **Hierarchical category namespace**: a `/` in a category makes it a path, so
  `auth/oauth` is filed under `auth` as well. Ancestors are *derived*, never
  authored — canonical frontmatter keeps exactly what was typed — and live in a
  rebuildable `memory_categories` table (`(memory_id, path, leaf)`, one row per
  ancestor) maintained inside the same transaction that writes the record, so a
  single write can never leave the index describing a record that no longer
  exists. Scoping a subtree is therefore one exact-match indexed lookup instead
  of a scan over every record's category list.
- **Subtree-scoped search**: `memory search --category auth` returns everything
  under `auth` (`auth/jwt`, `auth/oauth`, ...) and never anything outside it.
  The scope resolves after every retrieval channel has contributed and *before*
  ranking and before link-expansion seeds, so an out-of-scope record can
  neither earn RRF rank nor drag its neighbours along on a one-hop edge. An
  unknown path narrows to nothing rather than silently matching everything; an
  empty path means "no scope". `--as-of` reads are deliberately unscoped,
  because a historical read asks for a retired revision. `memory categories
  [prefix]` lists the tree with direct and subtree record counts in one query,
  per scope.
- **`memory grep`** over canonical Markdown (`memory_grep` on MCP): a literal or
  `--regex` pattern searched against the files themselves, with `--ignore-case`,
  `--context` (bounded at 5 lines) and `--limit`. It is deliberately not a
  search: no ranking, no embeddings, no eligibility filtering, and it never
  opens, creates or trusts the derived index, so a hand-edited file the index
  has never seen is still searched and a scope that was never indexed still
  answers. Matches report `memory_id`, line and text; every line is redacted
  again before it is returned, because a grep result is quoted verbatim into an
  agent's context. Malformed files are skipped with a stable reason rather than
  parsed permissively into an invented identity, and `truncated` says when the
  match cap was reached so a bounded answer is never mistaken for a complete
  one.
- The invariant oracle now treats the derived category index as part of the
  Markdown ↔ SQLite bijection: it must hold exactly the ancestor expansion of
  canonical frontmatter, with the leaf flag set only on authored leaves and no
  rows for unknown records. `memory doctor` reports the same comparison as
  `drift.category_missing` / `category_stale` / `category_leaf` /
  `category_orphan`, so `--fix` repairs it.

### Changed
- **Indexing, retrieval and sync performance**: parse-once Markdown indexing,
  ID-first vector scoring that hydrates full rows only for winners, narrow
  `session-start` candidate reads with pick-only hydration, incremental link
  vector loading restricted to entity-sharing records, link-free hydration skip
  during authored link rebuilds, warm-sync clean skill-scan reuse, GC
  near-duplicate scan/token caching, memoized automatic-link freshness
  fingerprints, cached per-token hash-embedder slots, deferred FastEmbed import
  and cached `MemoryEngine` instances across MCP tool calls.
- **Core module decomposition**: oversized modules were split along existing
  architecture boundaries (`_session_start.py`, `_consolidation_extract.py`,
  `_cli_parser.py`, etc.) while keeping every file under the 1,200-line gate.
- **README overview and comparison**: the README opens with a "Why Agent
  Memory" summary, a features-at-a-glance table and a "How it compares"
  section (feature matrix against the eleven reviewed projects, measured
  conformance and retrieval results, and where peers are ahead). The CLI
  reference table now lists all 30 subcommands, including `memory categories`
  and `memory grep`.
- **Comparison re-run**: `benchmarks/results/memory_comparison.{json,md}` and
  `docs/MEMORY_PROJECT_COMPARISON.md` are refreshed against current peer
  heads (2026-11-19). The conformance catalog now reports this repository's
  checked-out revision instead of a hardcoded one.
- **Quality gate additions**: `scripts/check_all.sh`, `scripts/check_all.ps1`
  and `.pre-commit-config.yaml` now also run import-linter architecture
  contracts, the feature-flag census and the automated security review
  (all local tooling; the gate still runs without any CI service).
- **Security hardening markers**: inline `# security: allow <RULE> -- reason`
  annotations now document why the operator-controlled `shell=True` extractor
  call, the non-security MD5 feature hashes in the offline embedder, and the
  hardcoded SQLite DDL f-strings are accepted by the new security review,
  keeping suppressions explicit and auditable.

### Fixed
- Fixed `session-start` candidate ranking crash on snapshot-bound hydration and
  restored a green gate on `master` (#30).
- Reused ranked results in text search instead of re-running retrieval (#28) and
  reused already-read canonical text and frontmatter in `memory grep`.
- Updated optional/transitive dependencies for upstream CVEs (`fastembed>=0.9.1`
  and `pillow>=13.0.0`, `opentelemetry-api>=1.45.2`).
- `memory doctor` reports one `links` finding per unresolved target instead of
  one per derived edge, so a `supersedes` reference to a missing ID (which
  yields both a `supersedes` and an `invalidates` edge) is counted once. The
  folded relations and `via` markers stay in the finding detail, and the
  category score, counts and `--fix` report are unchanged.

## [0.3.0] - 2026-10-26

### Added
- **Progressive disclosure tiers** for `memory search` / `memory recall` and their MCP tools:
  `--tier l0` returns a compact abstract plus identity, `l1` a bounded overview with
  entities/authored anchors and an explicit truncation marker, and `l2` the selected
  revision's full redacted content. Tiers are independent of the `L0`-`L3` distillation
  levels and of eligibility. Omitting `--tier` preserves the legacy text and summary-only
  JSON output; revisions and pending proposals are never serialized into a projection.
- **Memory-content drill-down**: `memory drill-down <id> --content --start/--end` and MCP
  `memory_recall(drill_down_id=..., memory_content=true, ...)` slice canonical content with
  1-based inclusive ranges, redaction before slicing, EOF clipping/empty slices, malformed
  range rejection and a 200-line bound with `truncated`/`next_start` paging.
- **Correction surfaces**: `memory correct <target> [content]` and `memory_correct` accept an
  exact ID or a query that resolves to exactly one active memory, never a ranked guess.
  A clean `amend` preserves the ID and `created_at`, increments the version once and
  keeps the prior content in nonrecursive canonical revisions; `supersede` creates a new ID
  and retires the predecessor only on activation. Ambiguous queries, cross-scope collisions
  without `--scope` and an unavailable explicit project scope fail without mutation.
- **Pending amendments**: verified, core-backed, previously reviewed and scanner-positive
  corrections persist a payload-bound `pending_amendment` for `memory review` instead of
  changing approved content. Approval re-checks the base version/fingerprint, activates at
  the approval instant and updates only durably owned `core.md` bullets; rejection leaves
  current content untouched.
- **As-of revision selection** with half-open `[effective_from, effective_to)` intervals.
  Historical search matches and ranks the content/entities selected at the requested time;
  future content and pending proposals never appear. Legacy records read as
  `[created_at, open)`.
- **Authored memory links and evolution**: canonical `links`/`evolution` frontmatter and
  same-scope `[[memory-id]]` wikilinks (code examples ignored) are indexed as `explicit`
  edges. Unresolved authored targets stay inspectable as `dangling` but are never
  traversed. The `memory graph [id]` surface reports direction, relation, origin,
  automatic score/backend identity and dangling diagnostics; its only write,
  `--record-recommendations`, records at most three redacted recommendations on the
  inspected record and never edits neighbor files.
- **Embedding-derived automatic neighbors**: up to three same-scope eligible neighbors with
  a shared normalized entity/tag and embedding cosine >= 0.65, ordered by descending cosine
  then target ID. Document/query preparation uses one redacted normalized input and persists
  content plus effective backend/model/dimension/algorithm/input fingerprints; unknown,
  stale, foreign-space, dimension-mismatched and non-finite vectors are refreshed or
  excluded rather than compared. The existing offline hash provider remains the mandatory
  fallback and no lexical cosine substitute is used.
- **Bounded memory-link retrieval**: one hop from at most five direct seeds per scope, three
  eligible authored-before-automatic neighbors per seed and fifteen unique candidates,
  with no recursion. Scope/type/lifecycle filters are rechecked and `--as-of` reads omit
  current automatic edges.
- **Scoped canonical snapshots** (`memory snapshot create|list|diff|restore`): immutable,
  atomically published manifests of `memories/**` (including skill assets and `core.md`)
  plus `config.yaml` presence, excluding derived indexes, runtime state, Git metadata and
  previous snapshots. Read-only list/diff/preview never initialize a scope or index; a
  restore backs up first, validates paths/hashes/types/symlink ancestry, replaces exactly
  the owned canonical set, reloads configuration, reapplies safety gating and rebuilds the
  selected derived state, recovering from application/rebuild faults.
- **`memory doctor [--fix]`**: deterministic read-only diagnosis of raw canonical files and
  an existing index in six fixed categories (`links`, `anchors`, `duplicates`, `queue`,
  `core`, `drift`), with stable codes, a documented six-category 0-100 score and an exit
  status of 0 only for a healthy report. It dispatches before engine construction, never
  initializes an absent vault or falls back to another scope, and `--fix` rebuilds only
  derived index/vector/link drift without editing, approving or deleting canonical content.
- **Opt-in `memory install --rules`** managed steering guidance for all nine adapters,
  written into each agent's documented native global instruction file
  (`CLAUDE.md`/`AGENTS.md`). One bounded marker-delimited block teaches search/add/correct
  and memory-as-context; outside bytes are preserved, existing files are backed up,
  reinstalls are idempotent, dry-run/status are read-only, and `memory uninstall --rules`
  removes only the owned block. Malformed/duplicate markers and invalid targets are refused,
  and known loader caveats (Codex override shadowing, MiniMax size limit,
  disabled/shadowed discovery) are reported without claiming model injection.
- **Provenance trust metadata**: `source.trust` (`user | verified_agent | transcript |
  untrusted`) round-trips through Markdown and SQLite; legacy records read back as
  `untrusted`. Direct CLI/MCP writes default to `user`, imports to `untrusted`, transcript
  extraction to `transcript`. Trust is provenance, not authentication.
- **Dependency-free poisoning scanner** (`src/agent_memory/security.py`): instruction
  override, exfiltration, role hijack, deception, safety bypass, destructive and
  remote-code commands, privilege escalation, hidden Unicode, and base64-encoded
  instruction payloads. Findings store stable codes and field names only.
- **Staged quarantine** on every named ingress route: `memory add`, promotion, imports/watch,
  markdown sync/rebuild, consolidation merges and contradictions, GC near-duplicate merges,
  skill creation/evolution/recovery, and hook working state. Scanner-positive payloads are
  staged for `memory review` before side effects and never overwrite good active
  predecessors or active skill assets.
- **Payload-bound review approval** for canonical content and sibling skill scripts:
  meaningful edits, script add/modify/remove and new scanner findings require renewed
  review, while telemetry, provenance, rebuilds and scope moves preserve approval.
  Generated `core.md` bullets carry hidden ownership markers so only owned lines are
  retracted.
- `memory add --trust` / `memory_add(trust=...)`; `add`, `import-docs`, and
  `import-transcripts` report `quarantined`; `explain` exposes findings.
- Recursive secret redaction for nested triggers, provenance, and working state.

### Changed
- `memory import-docs` now attributes documents to `untrusted` provenance and
  stages scanner-positive content instead of indexing it.
- Rebuilds do not re-stage findings a human already reviewed; approved records
  keep their findings metadata for auditability.
- New options are additive: omitted `--tier`, `--scope`, `--trust` and correction modes
  keep the previous CLI/MCP shapes, and legacy Markdown without new fields reads with
  backward-compatible defaults.
- Generated `docs/CLI_AND_MCP_REFERENCE.md` now lists nested subcommands and public
  options/parameters, including the snapshot, doctor and correction surfaces.
- `scripts/check_all.ps1` mirrors the bash gate's disposable project/global eval scopes so
  the Windows quality gate never opens a live memory; it is not claimed to have been
  executed on Windows in this release.
- The old "wiki link graphs" non-goal is narrowed: scoped memory-ID links and their derived
  graph are supported, while general wiki/title-resolution/editing platforms remain out of
  scope.

### Fixed
- The two legacy tests that touched the live project store were repaired to use temporary
  project/global scopes: the hardcoded live-store invariant test and the stdin-hook
  subprocess test now run without deselection.

### Security
- Documented trust as a claim rather than authentication, and the scanner/quarantine as a
  best-effort review gate rather than a security boundary. Snapshots and restores preserve
  canonical bytes but the post-restore rebuild re-applies the same ingress quarantine;
  doctor is read-only and `--fix` cannot approve or rewrite content.

## [0.2.0] - 2026-10-26

### Added
- MIT `LICENSE`, `CONTRIBUTING.md`, `SECURITY.md`, and this changelog.
- `scripts/check_all.sh` and `scripts/check_all.ps1` — single-command local
  quality gates for POSIX and Windows PowerShell (lint, types, dead code,
  deps, docs, requirements sync, tests, eval).
- `scripts/sync_requirements.py` — regenerates `requirements.txt` from
  `uv.lock` in canonical machine-independent form (with `--check` drift gate).
- `py.typed` marker and PyPI classifiers/license/project URLs in `pyproject.toml`.
- `memory eval` now exits non-zero when the benchmark suite fails, so it can
  act as a real regression gate.
- `memory watch <dir>` — CLI surface for `TranscriptWatcher`, the universal
  fallback for agents without hooks/MCP; `--once`, `--interval`,
  `--session-timeout`, `--state-file`.
- `memory install --check` — per-agent install status (`installed`, `partial`,
  `missing`, `broken`, `not_detected`, `unsupported`) without writing.
- `memory uninstall` — remove the Agent Memory MCP entry and hooks from agent
  configs while preserving unrelated servers and hooks (`--agents`,
  `--no-hooks`, `--include-missing`, `--dry-run`).
- `memory promote <id>` and `memory_promote` MCP tool — move or copy a memory
  between project and global scopes while preserving its ID and provenance
  (`--to`, `--copy`).
- `memory remote-sync` — Git-based multi-machine synchronization for canonical
  Markdown memories (`memories/`, `config.yaml`, `.gitignore`) with automatic
  `git pull --rebase --autostash`, `memory sync --rebuild`, and `git push`
  while keeping `memory.db*`, `working/`, and `transcripts/` machine-local.
- `validate_docs.py` now guards `requirements.txt` against lockfile drift:
  every `name==version` pin must exist in `uv.lock`, and every pyproject
  runtime dependency must be pinned.
- Eval fixture pack expanded and diversified: 40 evaluation queries over 38
  records (including 12 near-miss engineering distractors and multi-paragraph
  noisy bodies); 51 fixtures run per benchmark.
- Expanded in-process test suite covering CLI dispatch, adapter hooks,
  `TranscriptWatcher`, Tier-2/3 consolidation extractors, skill evolution,
  and multi-machine Git `remote-sync`.

### Fixed
- Query intent classification gave episodic temporal markers ("last session")
  a half-point edge over bare action verbs ("deploy"), restoring episodic
  Recall@5 to 1.0 on the default suite (was 0.75, at the gate threshold).
- `requirements.txt` no longer pins an absolute machine-local path.
- `docs/RUNBOOKS.md` `memory gc` invocation corrected to `--days`.
- `docs/ARCHITECTURE.md` and `AGENTS.md` command lists synced with the
  24-subcommand CLI and 8-tool MCP server.

## [0.1.0] - 2026-10-21

### Added
- Local-first memory system for coding agents: canonical Markdown + YAML
  frontmatter store with a rebuildable per-scope SQLite (WAL) index.
- L0–L3 memory tiers (transcripts → atoms → merged scenarios → human-gated
  `core.md`) across isolated `project` and `global` scopes.
- Hybrid retrieval: FTS5 BM25 + 1-hop entity co-occurrence graph + local
  vector search (fastembed, deterministic hash fallback) fused via RRF (k=60)
  with deterministic reranking and token-budgeted formatting.
- `memory` CLI (19 subcommands) and MCP stdio server (`memory_search`,
  `memory_recall`, `memory_add`, `memory_forget`, `memory_dispute`,
  `memory_consolidate`, `memory_review`) over a shared `MemoryEngine`.
- Deterministic consolidation: agent-driven MCP extraction, headless CLI/API
  fallback, heuristic offline extractor, lazy L1→L2 merge, contradiction /
  supersession handling, and human-gated L3 promotion via `staging/`.
- Procedural skills (`SKILL.md` + trigger fingerprints + `check.sh`),
  skill evolution, and closed-loop recall telemetry (`used|ignored|harmful`).
- Secret redaction pipeline, session working-state recovery, transcript
  watcher + agent hooks, cold-start importers (`import-docs`,
  `import-transcripts`), `memory gc`, and `memory eval` benchmark harness.
