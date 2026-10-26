# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning follows
[Semantic Versioning](https://semver.org/).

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
