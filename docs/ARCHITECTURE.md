# Architecture (v0.4.0)

Agent Memory is a single-process, SQLite-backed memory system for coding agents. This document describes the data model, storage layout, retrieval scoring, correction/disclosure surfaces, maintenance operations, consolidation gates, and the secret-redaction pipeline. For per-agent setup see [ADAPTERS.md](ADAPTERS.md); for usage see the [README](../README.md).

## Design principles

- **Markdown is the source of truth; SQLite is a derived, rebuildable index.** Every memory is a human-readable `.md` file with YAML frontmatter. `memory.db` can always be rebuilt from `memories/` with `memory sync --rebuild`.
- **Write is harder than read.** Conservative promotion, aggressive decay. The system fails by forgetting, never by flooding.
- **Multi-session safe without a daemon.** SQLite WAL mode plus atomic Markdown writes (`tempfile` + `os.replace`) let several terminals share a scope safely.
- **Zero-LLM distillation below L1.** L1 → L2 merging, retrieval, and L3 promotion are 100% deterministic. An LLM is used only for L0 → L1 extraction, and only optionally (Section 5).
- **Human-gated promotion.** Nothing modifies `core.md` or overwrites a `verified` memory without `memory review`.

## Interfaces

Agent Memory exposes two programmatic surfaces over the same `MemoryEngine`: a CLI and an MCP stdio server. Both resolve the same two scopes, write the same canonical Markdown, and update the same SQLite index.

### CLI (`memory`)

The `memory` console script (`agent_memory.cli:main`) has exactly 30 subcommands. Global flags: `--cwd <path>` (working-directory override) and `--json` (machine-readable output where supported).

`agent_memory.cli` owns the entry point, global options, and command dispatch. `_cli_parser.py` defines subcommands and their arguments for both dispatch and generated reference docs.

| Subcommand | Purpose | Key flags |
|---|---|---|
| `search <query>` | Hybrid retrieval across project and global scopes | `--type`, `--scope`, `--limit`, `--as-of`, `--filter`, `--category`, `--include-archived`, `--tier` |
| `recall <entity>` | Active memories for an entity + 1-hop related entities | `--limit`, `--tier` |
| `add <content>` | Explicitly store a memory | `--type`, `--scope`, `--confidence`, `--trust`, `--entity`, `--category`, `--metadata`, `--expires-at`, `--ttl`, `--agent`, `--session-id` |
| `correct <target> [content]` | Amend in place or supersede with a new ID | `--mode`, `--scope`, `--summary`, `--body`, `--entity`, `--category`, `--metadata`, `--reason`, `--actor`, `--agent`, `--session-id`, `--trust` |
| `forget <id> [--reason]` | Delete a memory from Markdown and the index; append a content-free receipt to `<scope>/receipts/erasures.jsonl` | — |
| `dispute <id> <reason>` | Challenge a memory and move it to staging | — |
| `consolidate` | L1 extraction / atom ingestion | `--session-id`, `--agent`, `--scope`, `--atoms-json`, `--telemetry-json`, `--open-loops-json`, `--open-loop`, `--schema-only` |
| `telemetry` | Record recall outcomes | `--session-id`, `--scope`, `--used`, `--ignored`, `--harmful`, `--telemetry-json` |
| `review [action] [id]` | List, approve, or reject staging items | `--action`, `--id`, `--core`, `--scope` |
| `sync` | Reconcile Markdown files with the SQLite index | `--rebuild` |
| `remote-sync` | Synchronize canonical Markdown memories across machines via Git + rebuild SQLite | `--scope`, `--remote`, `--branch`, `--remote-url`, `--init`, `-m`, `--no-pull`, `--no-push` |
| `explain <id>` | Provenance and supersession chain | — |
| `graph [id]` | Inspect scoped authored/automatic link edges, dangling links and evolution | `--scope`, `--direction`, `--record-recommendations` |
| `categories [prefix]` | List the derived category namespace, optionally scoped to a subtree | `--scope` |
| `grep <pattern>` | Search canonical memory Markdown for a literal or regex pattern | `--scope`, `--regex`, `--ignore-case`, `--context`, `--limit` |
| `snapshot create\|list\|diff\|restore` | Immutable scoped canonical snapshots with preview, safety backup and derived rebuild | `--scope`, `--reason`, `--against`, `--preview`/`--dry-run` |
| `doctor [--fix]` | Read-only six-category diagnosis and conservative derived-only repair | `--scope`, `--fix` |
| `drill-down <id>` | Drill into raw L0 transcript turns behind a memory | `--context-turns`, `--content`, `--start`, `--end`, `--scope` |
| `evolve-skill <id>` | Stage or apply a v+1 skill patch | `--pitfall`, `--steps`, `--auto-approve`, `--scope` |
| `session-start` | Stratified session-start bundle | `--file`, `--task`, `--budget` |
| `gc` | Decay archival and transcript rotation | `--days` |
| `import-docs` | Cold-start import of repo docs | `--repo` |
| `import-transcripts` | Cold-start import of historical agent transcripts | `paths`, `--max-sessions`, `--scope` |
| `eval` | Retrieval benchmark suite | `--fixtures` |
| `adapter-config <agent>` | MCP and hook config for an agent | — |
| `install` | Wire MCP server + hooks into every detected agent config | `--agents`, `--mcp-command`, `--cli-command`, `--project-dir`, `--no-hooks`, `--include-missing`, `--dry-run`, `--check`, opt-in `--rules` |
| `uninstall` | Remove MCP server + hooks from agent configs | `--agents`, `--no-hooks`, `--include-missing`, `--dry-run`, `--rules` |
| `promote <id>` | Move a memory between project and global scope | `--to`, `--copy` |
| `hook <event>` | Handle an adapter lifecycle hook event | `--payload-json`, `--text`, `--async-consolidation` (payload defaults to stdin) |
| `watch <dir>` | Poll agent `.jsonl` transcripts into memory (universal fallback) | `--interval`, `--once`, `--session-timeout`, `--state-file` |

The provenance flags `--agent` and `--session-id` (on `add` and `consolidate`) are written into each record's `source` block and read back by `memory explain`.

`consolidate` resolves its open loops and telemetry by precedence: the explicit `--open-loops-json` / `--telemetry-json` flags win outright, then the repeated `--open-loop` values, then the `open_loops` / `telemetry` keys of a full Tier-1 payload passed via `--atoms-json`. With none of them supplied, the deterministic fallback extractor runs on the transcript.

### MCP stdio server

Two console scripts — `agent-memory` and `agent-memory-mcp` — both resolve to `agent_memory.mcp_server:main` and start the same stdio server. Either name may be used in an agent's MCP config; `memory adapter-config` emits `agent-memory-mcp`.

The server exposes 12 tools: `memory_search`, `memory_recall`, `memory_add`, `memory_correct`, `memory_forget`, `memory_dispute`, `memory_promote`, `memory_consolidate`, `memory_review`, `memory_edit`, `memory_search_replace`, `memory_grep`.

Parameters that carry provenance and payloads:

- `memory_search(query, type?, scope?, limit?, as_of?, category?, filters?, include_archived?, tier?)` — `filters` is the composable filter AST described in the retrieval pipeline, applied after ranking; `category` scopes the search to a category subtree, resolved before ranking (Section 5.9). With a `tier` (`l0`/`l1`/`l2`) the tool returns the shared disclosure projection as JSON; omitted keeps the legacy text injection output. An invalid tier returns `{"ok": false, "error": "invalid_tier"}`.
- `memory_recall(entity?, limit?, drill_down_id?, context_turns?, tier?, memory_content?, start_line?, end_line?, scope?)` — `tier` projects the entity recall. `drill_down_id` alone keeps the legacy transcript anchor/context output; `drill_down_id` with `memory_content=true` slices that memory's canonical content instead and returns the `id`/`scope`/`version`/`total_lines`/range envelope.
- `memory_add(content, type?, scope?, confidence?, trust?, entities?, categories?, metadata?, expires_at?, ttl_policy?, session_id?, agent?)` — `session_id` and `agent` (both default `mcp`) are the MCP counterparts of `memory add --session-id` / `--agent`. `trust` defaults to `user`; it is recorded provenance, not authentication, and never bypasses scanning. `categories`/`metadata`/`expires_at`/`ttl_policy` mirror the CLI flags, and expiry makes the record ineligible for retrieval once elapsed.
- `memory_edit(target, summary?, body?, entities?, categories?, metadata?, scope?, reason?, actor?, session_id?, agent?, trust?)` — patches an existing record; omitted fields are preserved. Target resolution and the amendment/pending-proposal gates are the shared correction surface's, so a verified, core-backed, already-reviewed or scanner-positive target returns a pending proposal for `memory_review` instead of changing approved content.
- `memory_search_replace(target, search_pattern, replace_text, scope?, reason?, actor?, session_id?, agent?, trust?)` — replaces every occurrence of one literal pattern inside one record's body. An empty pattern, a pattern that does not occur (`pattern_not_found`) and an unknown or ambiguous target all fail without mutation.
- `memory_grep(pattern, scope?, regex?, ignore_case?, context?, limit?)` — literal (or `--regex`) search over canonical Markdown; see Section 5.9. `scope` defaults to `all`. It is a read over files, not over the index, so it answers for a scope that has never been indexed.
- `memory_correct(target, content?, mode?, scope?, summary?, body?, entities?, reason?, actor?, session_id?, agent?, trust?)` — `target` is an exact ID or a query matching exactly one active record. `mode` is `amend` or `supersede`. Ambiguous targets, cross-scope ID collisions without `scope`, and an unavailable explicit project scope return an error object without mutation; review-required changes return `pending: true` and are resolved with `memory_review`.
- `memory_consolidate(session_id?, atoms?, atoms_json?, telemetry?, open_loops?, agent?, scope?)` — `agent` (default `mcp`) is recorded in each ingested atom's provenance. `atoms` accepts a full Tier-1 payload object (`atoms` / `open_loops` / `telemetry` keys); `atoms_json` takes the same payload as a JSON string. MCP clients that JSON-encode complex arguments are pre-parsed by the SDK before validation, so `atoms_json` may arrive already decoded — the JSON string and the decoded object are both accepted.

### Hook events

`memory hook <event>` handles four lifecycle events: `session-start`, `pre-prompt`, `post-response`, `stop`. `stop` is the session-end hook (there is no `session-end` event); it saves the final working state and marks the session `pending_consolidation` for the next consolidation call. With `--async-consolidation` the `stop` event instead queues the session and spawns the detached worker, returning `status: "queued"` immediately (Section 5.8); the other three events ignore the flag. Copy-ready wrapper scripts live in `examples/hooks/`, one per event.

## Data model

### `MemoryRecord` (the core record)

Every memory is a `MemoryRecord` serialized as Markdown with YAML frontmatter plus a body:

```yaml
---
id: mem_01J8Z...
type: semantic                  # semantic | episodic | procedural
level: L1                       # L1 (atom) | L2 (scenario) | L3 (core)
status: verified                # provisional | verified | staged | archived
scope: project                  # global | project
entities: [repo:api, topic:auth, path:src/auth/jwt.py]
categories: [security, auth]    # authored labels, order-preserving dedupe
metadata: {env: prod, team: core}   # free-form key/value, redacted like content
source:
  agent: claude-code
  session_id: ses_8f3a
  turn: 42
  confidence: user-stated       # user-stated | agent-inferred | verified
created_at: 2026-10-20T14:22:00Z
last_recalled_at: 2026-10-20T16:10:00Z
recall_count: 3
ignored_count: 0
supersedes: null
superseded_by: null
links: []                       # authored outgoing links (target ID + relation)
evolution: []                   # authored evolution history (target ID + relation)
ttl_policy: permanent           # session | 30d | 90d | permanent
expires_at: null                # explicit ISO expiry, overrides ttl_policy
version: 1
trigger: {tool: docker, error_class: port-conflict}   # procedural skills only
success_rate: 1.0               # procedural skills only
---
# Summary line (embedded for vector search & FTS title weight)

Detailed body or scenario context...
```

Field semantics:

| Field | Meaning |
|---|---|
| `type` | `semantic` (stable facts), `episodic` (what happened), `procedural` (verified workflows / skills) |
| `level` | Distillation tier: `L1` atom, `L2` merged scenario, `L3` core |
| `status` | `provisional` (auto-indexed, decays), `verified` (trusted), `staged` (pending human review), `archived` (cold) |
| `entities` | `kind:value` tags (`path:…`, `repo:…`, `topic:…`, `error:…`, `symbol:…`, `tool:…`) feeding FTS and the entity graph |
| `categories` | Authored labels (repeatable flag, order-preserving dedupe). A `/` makes a label a path and its ancestors are derived, not authored (Section 5.9). Serialized only when non-empty, so legacy files are unchanged. Redacted, scanned and fingerprinted like content |
| `metadata` | Free-form key/value map, serialized only when non-empty. Dotted lookups (`metadata.env`) address one key in filters. Values are redacted and scanned, and the whole map is part of the payload-bound approval fingerprint |
| `source` | Provenance: which agent, session, turn, and extraction confidence produced the record |
| `source.trust` | Claimed origin: `user`, `verified_agent`, `transcript`, or `untrusted` (legacy records default to `untrusted`) |
| `security_findings` / `security_scan` | Scanner results and scope-relative script identity/presence/content hashes. `security_scan` also holds the payload-bound `approval` fingerprint (record fields + scripts + scanner + findings), `review_required` reason, and `changed_fields`. Only codes/hashes are stored, never matched text or script bytes |
| `recall_count` / `ignored_count` | Closed-loop telemetry counters (Section 5.5) |
| `supersedes` / `superseded_by` | Version chain for contradiction handling (Section 5.3) and new-ID correction replacements |
| `effective_from` / `effective_to` | Half-open validity interval for the current content. Legacy files omit both and read as `effective_from = created_at`, no closing bound |
| `revisions` | Nonrecursive snapshots of previous content (revision, summary, body, entities, level/status, validity interval, replacement reason/actor). Snapshots never embed other history or proposals |
| `pending_amendment` | Proposal for a reviewed target: proposal ID, base version/content fingerprint, redacted proposed content, reason/actor/time and scanner findings. The approved content/status/version stay unchanged until review |
| `correction_kind` | `supersede` on new-ID replacements, distinguishing them from L3 promotion clones that also carry `supersedes` |
| `links` / `evolution` | Authored graph metadata: exact same-scope target IDs plus optional relation/reason. Serialized only when present, so legacy files are unchanged. Automatic neighbors are never written here |
| `ttl_policy` / `expires_at` | Expiry. `ttl_policy` is `session` (one day), `90d`, `permanent`, or `Nd`; `expires_at` is an explicit ISO timestamp that overrides the policy. An elapsed expiry makes the record ineligible everywhere retrieval, bundles, skill matching and graph endpoints share one policy; `memory gc` archives expired non-staged records (Section 5.7). Records without the field read as `permanent` |
| `trigger` / `success_rate` / `version` | Skill metadata (Section 6) |

Supporting records: `CandidateAtom` (schema-validated L1 extraction atom), `TelemetryItem` (`used | ignored | harmful` recall feedback), `SearchResult` (ranked hit with RRF score and matched channels), and `SessionWorkingState` (crash-recoverable working memory mirrored to `working/<session_id>.json`).

### Canonical revisions and amendments

`corrections.py` owns the guarded transitions. A clean, provisional, non-core record is amended in place: the ID and `created_at` are preserved, the prior content becomes one `revisions` entry, and the version increments exactly once. `verified` or core-backed targets, already-reviewed payloads, and scanner-positive proposed content instead receive a `pending_amendment`; the review queue lists, approves or rejects it. Approval re-checks the proposal's base version and content fingerprint, snapshots the old revision, activates at the approval timestamp, and rewrites only the durably owned `core.md` bullet. Duplicate, stale-base and archived-target approvals fail without changing accepted content. Supersession creates a new ID and closes the predecessor's interval only on activation, so a gated replacement never retires a usable predecessor.

`correction_surface.py` is the shared public boundary used by `memory correct` and `memory_correct`. An exact ID wins over query matching; the same ID in both scopes is ambiguous unless `--scope` names one; a query must match exactly one eligible record and is never resolved from a ranked result list. Only active content is matched, so pending proposals and historical revisions cannot be targeted. An explicit project scope that is not configured is an error rather than a global fallback. The target's entities are preserved when the caller omits them, and creating a supersede replacement never upgrades provenance trust.

As-of search (`memory search --as-of` and MCP `memory_search`) selects the revision whose half-open `[effective_from, effective_to)` interval contains the requested instant. The FTS and vector indexes describe only the current revision, so a historical request instead performs one bounded batch lexical/entity scan over canonical records and matches the selected revision's own summary, body and entities. It does not use current automatic entity edges, requires no historical vector index, and never exposes a pending proposal or a replacement that had not activated yet. Legacy records read as `[created_at, open)`; a legacy archive without a closing bound falls back to its successor's activation or creation time. Approving a gated replacement records the approval instant as the new revision's activation and closes the predecessor at exactly the same instant, so consecutive half-open intervals meet without overlap. `history.py` owns this selection logic.

### Progressive disclosure and memory-content slicing

`disclosure.py` is the shared projection boundary for `memory search`/`memory recall`, their MCP tools and memory-content drill-down. Disclosure tiers are independent of the `L0`-`L3` distillation levels and never change eligibility:

- `l0` — a compact derived abstract plus identity (`id`, type, status, scope, version, created_at, line count). No body.
- `l1` — a deterministic overview bounded to 12 lines / 600 characters, an explicit `truncated` marker, and the available entities plus authored anchors (IDs and relations only).
- `l2` — the full selected revision's redacted summary/body content.

The projection never serializes `revisions`, `pending_amendment`, `links` or `evolution`, so nested JSON cannot leak unapproved or historical bodies. As-of search projects the historically selected revision. Missing legacy metadata is derived on read: the abstract comes from the redacted summary, and the line count comes from canonical content (summary plus body, no frontmatter). Neither derivation rewrites the Markdown, so identity, version and bytes stay stable across rebuilds. Text, JSON and MCP responses use the same projection helper. Omitting the tier preserves the legacy output, including summary-only CLI search JSON and transcript drill-down.

Memory-content drill-down (`memory drill-down <id> --content` / MCP `memory_recall` with `drill_down_id` and `memory_content=true`) slices canonical memory content rather than transcript turns. Ranges are 1-based inclusive over redacted content lines, blank lines are preserved, an end past EOF clips and a start past EOF returns an empty slice. Malformed, zero, negative and reversed ranges fail. One slice is bounded to `MAX_SLICE_LINES = 200`; wider requests are clipped and report `truncated` with `next_start`. The envelope reports `id`, `scope`, `version`, `total_lines` and the effective range. IDs are validated as exact IDs and are never opened as paths. The legacy transcript anchor/context mode is unchanged.

### Self-edit surfaces

Two MCP tools let an agent edit a memory it already owns, and both are correction surfaces rather than raw writers. `memory_edit` patches a target's summary, body, entities, categories and/or metadata (omitted fields are preserved); `memory_search_replace` replaces every occurrence of one literal pattern inside a target's body and reports a `pattern_not_found` error when nothing matches, so a typo cannot silently rewrite nothing. Both resolve their target through `correction_surface.resolve_correction_target` — an exact ID, or a query that resolves to exactly one active memory, never a ranked guess — so a cross-scope ID collision without an explicit scope fails without mutation. Both then route through `correct`, which means the same gates apply as everywhere else: a clean provisional non-core target amends in place with one canonical revision, while a verified, core-backed, already-reviewed or scanner-positive target files a payload-bound `pending_amendment` for `memory review` instead of changing approved content. Categories and metadata are redacted and scanned before storage and are part of the approval fingerprint.

Revisions cover changes performed through the system. An arbitrary external edit to a Markdown file cannot reconstruct history that was never recorded; the next `sync` sees only the new content. Multi-file transitions use a cooperative per-scope lock under `working/` and explicit recoverable failure results rather than a filesystem-wide transaction.

### Memory links and embedding neighbors

Authored links are canonical: `links` and `evolution` frontmatter entries, `[[memory-id]]` wikilinks in the summary/body, and the existing `supersedes`/`superseded_by` chain. Wikilink scanning ignores inline code spans and fenced code blocks, and resolution is exact same-scope ID matching only — a title or path is never guessed into a memory. Unresolved authored targets remain in the canonical file and are indexed as `dangling` edges for inspection; they are never traversable. Direction is always source → target as authored.

`memory_links.py` derives an explicit edge per authored reference (origin `explicit`, with `via` marking frontmatter/wikilink/evolution) and up to three automatic neighbor edges (`origin = automatic`, `via = embedding`) per eligible source record. Automatic selection requires:

- both records active (`eligibility.is_eligible`) and distinct;
- at least one shared normalized entity/tag label (trimmed, whitespace-collapsed, lower-cased);
- vectors fresh under the store's *current* effective embedding space (matching backend/model/dimensions/algorithm/input version, content fingerprint and finite non-zero vector);
- embedding cosine ≥ `0.65`.

Selection sorts by descending cosine then target ID and keeps at most three, allowing zero. Each automatic row records its score plus the effective backend/model/dimensions/algorithm/space key and both content fingerprints. No lexical similarity is substituted. The scope-wide selection is recomputed after content, entity, membership, lifecycle and provider changes because one record's edit can alter another record's ranking; deletions and moves leave no stale derived endpoints. Sync/rebuild rebuilds the same derived rows for the same canonical inputs and provider without rewriting any Markdown. All graph reads are batched, so cost does not grow with a record's candidate count.

Search adds one bounded link channel beside (not instead of) the entity channel. Direct FTS/entity/vector candidates for a scope seed the expansion in deterministic rank order; at most five seeds are used, each contributes at most three eligible outgoing neighbors (authored edges before automatic ones), and at most fifteen unique candidates are expanded per scope. Expanded records never become seeds, so cycles and fan-out cannot recurse. Both endpoints are re-read from the current index: an ineligible seed contributes nothing, ineligible targets are skipped, and a target reached from several seeds or through several relations enters once. Dangling authored edges are never traversed. Historical (`as_of`) reads skip this channel entirely, so current automatic edges cannot reveal a relationship that did not exist at the requested instant.

`memory graph [id]` (`graph_surface.py`) is the inspection surface. Each node reports its scope, type, status, level, current summary, whether a pending proposal or recorded history exists, the effective embedding space, incoming/outgoing edges (`direction`, `relation`, `origin`, `via`, automatic `score`/backend, `dangling`), unresolved authored links, automatic-neighbor recommendations, and a redacted, bounded projection of authored `evolution`. It never returns bodies, revision snapshots or pending proposal content. Without an ID it reports per-scope edge/origin counts and dangling links. Inspection reconciles only the disposable SQLite index; canonical Markdown is not edited. An explicit unavailable project scope is an error rather than a global fallback, and the same ID in both scopes yields one node per scope with scope-local edges.

The one explicit evolution write is `memory graph <id> --record-recommendations`. It stores at most three recommendations (`target`, `relation: recommends`, effective `score`/`backend`, timestamp) in the inspected record's own `evolution` list, replacing the previous generated set and preserving authored entries and links. Redaction applies to the projected history, and no neighbor file is touched. Plain reads, searches, syncs and rebuilds never call this path, so derived maintenance cannot manufacture authored history.

Edges are temporal. Each row carries `valid_from` (the rebuild instant that materialized it), `valid_to` (`NULL` while the relationship holds) and `invalidated_reason`. A real supersession derives an `invalidates` edge beside its `supersedes` edge, both targeting the predecessor; an L3 promotion clone derives `promotes` only, because it records provenance rather than a replacement and must not retire its source. `select_link_expansion` traverses neither an `invalidates` edge nor a closed interval.

Retrieval uses that interval as a cross-check on eligibility. `retrieval._invalidated_ids` collects the targets of open `invalidates` edges whose source is not `staged`, and a **current** search drops those IDs. This catches the case frontmatter cannot: a predecessor whose own `superseded_by` was never written (hand edit, or a record written before the field existed) but which an active successor still names. Three guards keep it conservative — a staged source is an unapproved proposal, so its target stays searchable until activation; `--as-of` reads must still see content that was invalidated later, so they skip the check; and `--include-archived` explicitly asks for retired records, so it skips it too. The check is one batched query per scope and never re-reads a record.

### Memory tiers (L0 → L3)

| Tier | Content | Write path | Retention |
|---|---|---|---|
| **L0** | Raw transcripts | Appended to `transcripts/<session>.jsonl` after redaction | Rotated after 90 days |
| **L1** | Extracted atoms, open loops | Session-end extraction; indexed immediately as `provisional` | Decays; archived after 90 days unrecalled |
| **L2** | Merged scenarios, skills | Deterministic lazy merge (Section 5.2); skills via `create_skill` | Permanent, recall-reinforced |
| **L3** | Core memory | `memories/core.md` ≤ 20 lines; human-gated promotion | Permanent |

## Storage layout

Two physically isolated scopes, each pairing canonical Markdown with one SQLite index:

```
~/.agent-memory/                  # global scope
<repo>/.agent-memory/             # project scope (git worktree-aware via --git-common-dir)
├── .gitignore                    # ignores memory.db*, working/, transcripts/
├── memory.db                     # SQLite (WAL) index
├── config.yaml                   # per-scope configuration
├── memories/                     # canonical source of truth
│   ├── core.md                   # L3 core memory (≤ 20 non-comment lines)
│   ├── semantic/<id>.md
│   ├── episodic/YYYY/MM/<id>.md
│   ├── skills/<slug>/SKILL.md    # + optional executable check.sh
│   ├── staging/                  # pending human review
│   └── archive/                  # superseded / decayed records
├── working/<session_id>.json     # SessionWorkingState
├── transcripts/<session_id>.jsonl
└── snapshots/<id>/               # immutable canonical snapshots (manifest.json + payload/)
```

Snapshot directories are ignored by the narrow `.gitignore` entry added on first
capture; they are never part of the derived index or canonical capture set.

### SQLite schema (`memory.db`)

- `memories` — all `MemoryRecord` metadata + `summary`, `body`, `rel_path`, `updated_at` (primary key `id`).
- `memories_fts` — `VIRTUAL TABLE USING fts5(id UNINDEXED, summary, body, entities, rel_path)`.
- `file_index(rel_path PRIMARY KEY, mtime_ns, sha256, memory_id)` — incremental sync reconciliation.
- `entity_graph(entity_a, entity_b, weight, PRIMARY KEY (entity_a, entity_b))` — co-occurrence counts.
- `recall_events(id, session_id, memory_id, label, reason, created_at)` — recall telemetry log.
- `vector_embeddings(memory_id PRIMARY KEY, dim, vector_json, space_key, space_json, content_fingerprint, embedded_at)` — plus a `vec0` virtual table when `sqlite-vec` is importable (clean fallback otherwise). `space_key`/`content_fingerprint` record the effective backend identity and canonical input that produced each vector; legacy rows with `NULL` metadata are unknown and refreshed rather than compared.
- `memory_links(source_id, target_id, relation, origin, via, score, backend, model, dimensions, algorithm, space_key, source_fingerprint, target_fingerprint, dangling, valid_from, valid_to, invalidated_reason, updated_at, PRIMARY KEY(source_id, target_id, relation, origin))` — derived explicit/automatic edges. `origin` is `explicit` or `automatic`; `via` records frontmatter/wikilink/evolution/embedding provenance, `dangling` marks unresolved authored IDs, and automatic rows carry their effective backend identity. `valid_from`/`valid_to`/`invalidated_reason` make an edge temporal: `valid_to IS NULL` means the relationship still holds, and an `invalidates` row marks a predecessor retired by a real supersession.
- `memory_categories(memory_id, path, leaf, PRIMARY KEY(memory_id, path))` — derived category namespace, one row per *(record, ancestor path)* with `leaf = 1` only on the record's own full path. Indexed on `path` (Section 5.9).

Connections run `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA synchronous=NORMAL;`. Writes are `INSERT … ON CONFLICT(id) DO UPDATE` (idempotent upserts).

`agent_memory.store.ScopeStore` owns connection lifetime, canonical record writes, and index updates. It delegates connection setup and migrations to `_store_schema.py`, reconciliation to `_store_sync.py`, row decoding, FTS lookup, and entity-graph lookup to `_store_queries.py`, and query-budget instrumentation to `_store_query_budget.py`.

### Incremental sync

Before retrieval, `ScopeStore.sync()` walks `memories/{semantic,episodic,skills,staging,archive}` (recursively, excluding `core.md`), compares `(rel_path, mtime_ns, sha256)` against `file_index`, re-indexes added/modified files via `MemoryRecord.from_markdown`, and removes DB rows for deleted files. Returns `{"added", "updated", "removed"}`. `sync --rebuild` clears and rebuilds everything from disk. Canonical record placement (`target_rel_path`):

- `status == "staged"` → `memories/staging/<id>.md`
- `status == "archived"` or `superseded_by` → `memories/archive/<id>.md`
- `type == "procedural"` → `memories/skills/<slug>/SKILL.md` (slug from `trigger["name"]` or the record id)
- `type == "episodic"` → `memories/episodic/YYYY/MM/<id>.md`
- otherwise → `memories/semantic/<id>.md`

### Snapshots and restore

`agent_memory.snapshots` exposes the maintenance API and implements list/diff. `_snapshot_state.py` owns canonical inventory and manifest validation, `_snapshot_create.py` captures and publishes snapshots, and `_snapshot_restore.py` plans restores and owns application, rollback, and rebuild. None runs Git commands.

One snapshot owns `memories/**` (all regular files: semantic/episodic/staged/archived records, `core.md`, `SKILL.md`, sibling scripts, revision/proposal frontmatter and malformed Markdown) plus `config.yaml` content or captured absence. Databases and WAL/SHM, `working/`, `transcripts/`, `.gitignore` content, Git metadata, adapter configuration and unrelated root files are excluded. Symlinked or special files inside the owned tree are refused rather than silently omitted.

Each published `<scope>/snapshots/<id>/` contains a versioned `manifest.json` (ID, UTC timestamp, scope, kind, reason, sorted path/size/SHA-256 entries, captured absence) and a byte-mirrored `payload/`. Publication writes a temporary directory and renames it into place, so list never sees an unfinished snapshot. Capture re-inventories the tree after reading and rejects a file that changed mid-capture.

`list`, `diff` and `restore --preview` are dispatched before `MemoryEngine` construction. They only read configuration and canonical files: no scope layout, database, runtime directory or index is created, and `diff` is directional (`base -> target`; `added` exists only in the target). Restore plans `add`/`replace`/`delete` operations, validates every manifest path (relative, normalized, inside `memories/` or the exact `config.yaml`), entry type, size, hash and payload inventory, and checks destination/payload ancestors for symlinks before touching anything.

An actual restore then publishes a mandatory `pre-restore` snapshot (which does not touch `.gitignore`), re-verifies the baseline hashes (a concurrent edit becomes `conflicting_write`), applies only the planned canonical operations, prunes empty directories created by deletions, reloads the effective configuration and calls `ScopeStore.sync(rebuild=True)` with `initialize_layout=False` so captured `config.yaml` absence is not recreated. That rebuild re-applies the shared safety ingress: scanner-positive restored content is staged/quarantined, and the response reports `post_restore_changes` and `safety_restaged` instead of claiming byte-identical activation. Application failures restore touched paths from the safety payload without overwriting paths that were edited externally; rebuild failures keep the safety snapshot, recover canonical files the same way and report `derived_state: "incomplete"` plus a rebuild hint. Restore holds the shared `working/.mutation.lock` cooperative lock; it may create that normal runtime lock file but never rewrites runtime content, the other scope or Git metadata.

### Doctor and conservative repair

`doctor.py` implements `memory doctor [--fix]`. Like snapshot reads, it is dispatched in `_main_impl` before `MemoryEngine` construction, so it never creates a missing scope, layout, database or runtime directory. It loads configuration and reads canonical Markdown through `canonical_files.py`, which validates the raw frontmatter envelope, YAML mapping, ID and `created_at` before constructing a record. A malformed file is reported explicitly (never assigned a synthetic ID or timestamp) and is skipped by the derived rebuild. An existing SQLite file is opened with `mode=ro`; transient `-shm`/`-wal` bookkeeping may be created by SQLite but no logical row is altered. An absent project vault is `project_scope_unavailable`, never initialized and never replaced by the global vault.

Diagnosis always reports six categories in fixed order: `links`, `anchors`, `duplicates`, `queue`, `core`, `drift`.

- `links` compares authored frontmatter/wikilink/evolution edges with same-scope canonical IDs. A broken `supersedes`/`superseded_by` target is an error; any other dangling authored link is a warning and stays canonical.
- `anchors` resolves explicit `transcript_anchor` provenance against the scope transcript files (or an explicit transcript path). Missing/unreadable sources, malformed anchors and ranges past the last recorded turn are warnings.
- `duplicates` groups canonical files by ID and eligible records by normalized redacted content. Identical-ID files with identical content where one path is `SKILL.md` are an informational skill mirror; an identical-content group whose extra members are L3 clones pointing at the group source is an informational promotion clone. Other duplicate IDs are errors and other duplicate content is a warning.
- `queue` reports staged records (`queue.staged` or `queue.quarantined` with stable finding codes only) and pending amendments (`queue.pending_amendment`, proposal ID only; no proposed body).
- `core` counts non-comment/non-empty lines against the 20-line structural limit and estimates tokens against `retrieval.core_token_budget`. It never truncates or rewrites core; a missing or unreadable `core.md` is an unavailable check.
- `drift` compares canonical files with `file_index` (missing/stale/identity/orphan), vectors with the current effective embedding space and content fingerprints (missing/stale/foreign-space/invalid/orphan), and derived links with canonical authored edges, endpoints and the link-state marker (pending/missing/extra/stale endpoint/foreign space). It also compares the derived category index with canonical frontmatter (missing/stale/leaf/orphan), so a namespace that would mis-answer a subtree scope is reported and repaired rather than trusted. Missing or unreadable databases and missing schema tables are explicit unavailable checks.

Findings carry a stable code, severity and subject and are sorted by fixed category order, then code, subject and detail. Each category scores `max(0, 100 - (60 * errors + 20 * warnings))` (info costs nothing; an unavailable check scores 0). The overall 0-100 score is the half-up rounded mean of the six category scores. Repeated unchanged inputs produce identical reports and scores. A completed diagnosis exits 0 only when every category is healthy; any warning, error, unavailable check or command-level failure exits 1 after printing the full JSON report.

`--fix` is conservative: it runs only when derived `drift` findings exist, then calls `ScopeStore.rebuild_derived_state()`. That method clears and rebuilds only the disposable index/vector/link tables, uses the strict canonical parser, preserves every canonical mirror path in `file_index`, and applies the shared ingress safety decision in memory (scanner-positive unapproved content is indexed as ineligible, counted in `safety_held`, and left on disk for the normal review/quarantine path). It never writes Markdown or configuration, retracts core text, moves scripts, approves, merges or deletes content, or touches another scope. The post-fix diagnosis lists remaining findings, `fix.errors`, `fix.unrepairable_codes` and the rebuilt counts.

## Retrieval pipeline

```
query → [1] sync check → [2] understand → [3] candidates → [4] RRF fusion → [5] rerank → [6] filter → [7] budget & format
```

1. **Sync check** (< 5 ms): stat `memories/` against `file_index` so manual edits are reflected.
2. **Understand** (no LLM): extract entities (`path:…`, `repo:…`, `error:…`, `topic:…`, quoted phrases, error codes), normalized non-stopword tokens, and classify intent (`procedural` | `episodic` | `semantic` | `general`) by keyword rules. Expand entities 1 hop via `entity_graph`.
3. **Candidates** (top-`max(3 * limit, 60)` per channel per store, across project + global):
   - **FTS5 BM25** over summary/body/entities/rel_path (always on).
   - **Entity recall** for each expanded entity (`recall_by_entity`).
   - **Bounded memory-link hop** from at most five direct seeds per scope (three eligible neighbors each, fifteen unique candidates, no recursion). Historical reads omit this channel.
   - **Vector KNN** over summary/body content embeddings when a provider is available (fastembed `BAAI/bge-small-en-v1.5`; deterministic feature-hashing fallback, dim 384, fully offline). Documents and queries share one normalized redacted input, and only vectors from the same effective backend/model/dimension/algorithm/input space are compared. If a configured model provider falls back mid-write or mid-query, required vectors are regenerated under the actual effective (hash) space before scoring; unknown legacy and mixed-space rows are never compared.
4. **RRF fusion.** Each channel contributes $\text{boost} / (k + \text{rank} + 1)$ with $k = 60$ (`retrieval.rrf_k`), summed per record:
   Optional coverage rerank (`retrieval.coverage_rerank_weight`, default 0 = off): each final score is multiplied by `1 + w * coverage`, where coverage is the abstention query-coverage fraction (`abstention.query_coverage`). Measured in `benchmarks/results/coverage-rerank.md`.

   $$\text{rrf}(m) = \sum_{c \in \{\text{fts}, \text{entity}, \text{vector}\}} \sum_{r : m \text{ at rank } r \text{ in } c} \frac{\text{boost}}{k + r + 1} + \frac{\text{boost}}{k + 5 + r_{\text{link}} + 1}$$

   Scope boost: project memories get $\text{boost} = 1.15$, global memories $\text{boost} = 1.00$. Hard filters drop `archived`, `staged`, and superseded records.
5. **Deterministic rerank:**

   $$\text{score} = \text{rrf} \times \text{type\_prior} \times \text{status\_weight} \times e^{-\text{age\_days}/365} \times \bigl(1 + 0.25 \ln(1 + \text{recall\_count})\bigr) \times 0.85^{\text{ignored\_count}}$$

   - `type_prior`: intent map — matching type `1.25`, others `0.90–1.00` (all `1.00` for `general`); an explicit `--type` filter gives `1.30` for matches and `0.85` for non-matches.
   - `status_weight`: `verified` 1.10, `provisional` 1.00, `staged` 0.60, `archived` 0.40.
   - Recency decay: exponential with a 365-day time constant from `created_at`.
   - Ties break by `created_at` (newer first), then `id`.
6. **Filter** (optional, post-ranking): `--filter` / the `filters` argument applies a composable filter AST (`filters.py`) to the already-ranked results, so filtering narrows a set without re-scoring it. Hard lifecycle filters (archived, staged, superseded, expired) still run earlier in the shared eligibility policy; the filter stage only narrows further, and a filter never widens a result set. A current search additionally drops records an active successor invalidated (see *Memory links and embedding neighbors*); `--as-of` and `--include-archived` reads skip that drop. A `--category` scope is resolved earlier still — before ranking, and before link-expansion seeds (Section 5.9).
7. **Budget & format.** Hard token budgets (1500 proactive injection / 800 auto-recall; ~4 chars/token estimate). Each memory serializes as:

   ```
   [memory:semantic | status:verified | project:api | recalled 3× | 2026-09-14]
   User prefers pnpm over npm; use `pnpm dlx` not `npx`.
   (provenance: session 8f3a turn 12 id:mem_01J8Z...)
   ```

`filters.py` parses and evaluates the filter without touching SQL. A filter is `None` (matches everything), a JSON string, a list (implicit AND), a logical combination (`and`/`or`/`not`, with the `$and`/`$or`/`$not` and `all`/`any`/`none` aliases), an implicit-AND map of field conditions, or a single `{"field", "op", "value"}` condition. Field conditions accept equality shorthand (`{"type": "semantic"}`), operator dicts (`eq`, `ne`, `in`, `nin`, `contains`, `gt`, `gte`, `lt`, `lte`, `exists`, `startswith`, `endswith`, `regex`, each also `$`-prefixed), dotted paths (`metadata.env`) and metadata shorthand (`{"metadata": {"env": "prod"}}`); a bare `key=value` string is a convenience form. Evaluation is pure and deterministic: an unknown operator falls back to equality, an invalid regex matches nothing, and a missing field never matches an operator that needs a value. The CLI repeats `--filter` and ANDs the parsed values.

**Session-start injection** is stratified, not pure top-K: `core.md` (≤ 20 lines), ≤ 3 open loops from the latest working state, ≤ 4 project facts matched to recently touched files, ≤ 2 global preferences, ≤ 2 task-matched skills. A novelty check suppresses non-core memories injected in the previous 2 sessions that were labeled `ignored`.

## Consolidation & lifecycle

`agent_memory.consolidate` keeps the public API and coordinates imports, transcript drill-down, and the async worker. Implementation is split by stage: `_consolidation_capture.py` records and normalizes L0 turns; `_consolidation_extract.py` produces L1 atoms; `_consolidation_ingest.py` handles ingestion, L2 merges, staging and telemetry; `_consolidation_lifecycle.py` handles L3 review and promotion, disputes and garbage collection.

### 5.1 L0 → L1 extraction (3 tiers, no dedicated memory LLM required)

1. **Tier 1 — Agent-driven over MCP (default):** `memory_consolidate` (or `memory consolidate --schema-only`) returns the extraction instructions + JSON schema (`atoms` ≤ 10 with `type`/`summary`/`body`/`confidence`/`entities`, `open_loops`, `telemetry` with `used | ignored | harmful`). The host agent distills its own warm context window and submits structured atoms back. Zero extra API keys or subprocesses.
2. **Tier 2 — Headless agent CLI fallback (`Stop` hook):** invokes the user's already-authenticated agent CLI headlessly (e.g. `claude -p --model haiku`, `droid exec`) or leaves the transcript queued for the next session's agent. Zero API keys.
3. **Tier 3 — Optional lite API / Ollama endpoint** (`~/.agent-memory/config.yaml` → `extractor.api_base_url`): for silent background watcher mode or bulk cold-start imports.

Extractor selection is an operator trust boundary. Only the global/operator configuration may set `extractor.cli_command`, `extractor.api_base_url`, the key environment variable, or the API model. Project configuration is ignored for the entire `extractor` block, so a cloned repository cannot execute a local command or send transcripts and credentials to an attacker-controlled service. An explicitly supplied in-process `ExtractorConfig` must also set `trusted=True` before CLI/API extraction runs; otherwise consolidation uses the deterministic offline heuristic. API URLs require HTTPS except explicit loopback HTTP (`localhost`, `127.0.0.1`, `::1`), reject embedded URL credentials, and never follow redirects.

A deterministic heuristic extractor (user preference statements, resolved errors, decisions, open TODOs) always runs as the final fallback, so consolidation works fully offline.

### 5.2 L1 → L2 deterministic lazy merge (zero LLM)

For each atom, the store looks for an active same-type duplicate:

- **cosine similarity ≥ 0.88** (`retrieval.l2_merge_cosine_threshold`) over content embeddings, or
- **entity + token Jaccard ≥ 0.75** (`retrieval.l2_merge_jaccard_threshold`),

and the atom is not a contradiction. On merge: the target becomes `level="L2"`, `recall_count += 1`, `version += 1`, entities union, the atom summary is appended to the body, and a `merged_session_id` provenance entry is recorded. If `recall_count` reaches `l3_promotion_recall_threshold` (3), an L3 promotion candidate is staged (Section 5.4).

### 5.3 Contradiction handling

If `atom.contradicts_id` is set, or an opposite preference is detected on an identical entity/topic (one side negated with `never`/`don't`/`avoid`/`stop`, the other not):

- Target is **`provisional`** → the new record is written with `supersedes = target.id` and the target is archived (`superseded_by = new.id`, file moved to `memories/archive/`). Clean versioning.
- Target is **`verified`** → the new record is written to `memories/staging/` (`status="staged"`) so `memory review` decides. A `harmful` recall event is logged either way.

### 5.4 L3 promotion gate (`staging/` review)

A memory qualifies for promotion when it reaches `recall_count ≥ 3`, when it is `user-stated` and foundational (contains `always`/`never`/`convention`/`prefer`/`standard`), when a procedural skill is captured, or when a new fact contradicts a `verified` memory. Qualifying items land in `memories/staging/`:

- `memory review list` — show pending items, their findings, `review_required` reason, script identity/presence hashes, and any current payload-bound approval.
- `memory review approve <id> [--core]` — promote to `verified` (file moves out of `staging/`); `--core` also appends a concise owned bullet to `core.md` (capped at ≤ 20 non-comment lines). Approval re-scans the current payload and sibling `check.sh` and records a content-free fingerprint, so a later meaningful edit (including removing the flagged phrase or script) restages the record while telemetry, provenance, rebuilds and scope moves keep the approval. Failed Markdown/script/core persistence is reported as a failure, not success.
- `memory review reject <id>` — delete the record and its file (and its staged script).

Generated core bullets carry a hidden `<!-- memory:<id> -->` owner marker. When the owner becomes ineligible or is deleted, only that marked line is retracted; manual text is preserved. Legacy unmarked bullets are always left alone because their ownership is ambiguous.

Nothing modifies `core.md` or overwrites a `verified` memory without this human gate.

### 5.5 Recall telemetry (closed loop)

Every injected or searched memory ID is logged per session. At session end, `used | ignored | harmful` labels update each record:

- `used` → `recall_count++`, `last_recalled_at = now`, L3 staging candidate once `recall_count ≥ 3`.
- `ignored` → `ignored_count++` (retrieval weight decays via the `0.85^ignored_count` factor).
- `harmful` (or `memory dispute`) → immediate demotion to `staging/` for review.

### 5.6 Status gates on write

- `type == "procedural"` → `staged` (skills await review; `create_skill` writes verified skills directly to `memories/skills/`).
- `confidence == "user-stated"` → `verified`; foundational semantic facts also append a `core.md` bullet (≤ 20 lines).
- Otherwise (`agent-inferred`, episodic, semantic) → `provisional`, indexed immediately.

### 5.7 Garbage collection (`memory gc`)

Archives unrecalled L1 episodic/provisional memories older than `episodic_archive_days` (90), merges near-duplicate active records, and rotates transcripts older than the cutoff. Returns `{"archived", "merged", "transcripts_rotated", "removed"}`.

Expiry is applied first and separately from decay. A record is expired when its `expires_at` timestamp has elapsed, or when its `ttl_policy` has: `session` counts one day from `created_at`, `90d`/`Nd` count the named number of days, and `permanent` (the default for records without the field) never expires. An expired record is ineligible for every consumer that shares `eligibility.is_eligible` — retrieval, session bundles, skill matching and the graph endpoints — so it stops steering injection immediately, and `memory gc` then archives it. Staged records and records a successor already retired are never archived by expiry, and a pending amendment never inherits an expiry the base record did not have.

### 5.8 Async consolidation queue (Stop hook)

`memory hook --async-consolidation` changes only the `stop` event. Instead of running extraction inline and returning a `pending_consolidation` marker, the hook writes one durable job under `<scope>/queue/` (`enqueue_consolidation`) and then spawns a detached worker, `python -m agent_memory.consolidate`, so the hook process exits immediately with `status: "queued"`. The queue entry is the source of truth and the subprocess is only the fast path that drains it: if the worker cannot be spawned, the hook still reports `queued` and the next session drains the job, so a queued session survives the hook process, a failed spawn and a machine restart. `process_consolidation_queue` drains every pending job in order and is the worker's body, importable so it can also run in-process; `run_queued_consolidation` runs one job and clears its entry on success. The worker is a subprocess rather than a thread because the hook process must be free to exit. Queued jobs run the same engine ingestion gates as the inline path, including the scanner and staged quarantine, so an async write is never a weaker write. `session-start`, `pre-prompt` and `post-response` are unaffected and keep their synchronous contract.

### 5.9 Category namespace, subtree-scoped search, and literal grep

A `/` inside a category makes it a *path*: `auth/oauth` is a record filed at `auth/oauth`, and therefore also inside `auth`. Ancestors are **derived, never authored** — canonical frontmatter keeps exactly what was typed, including casing — so the tree can be reorganized without rewriting history, and the same canonical input always derives the same rows. `categories.py` owns the pure rules (segment normalization collapses surrounding whitespace, casing is preserved for display and folded for comparison); `category_index.py` owns the disposable table.

`memory_categories` holds one row per *(record, path)* for every ancestor, plus a `leaf` flag set only on the record's own full path. Materializing ancestors at write time is what makes a subtree lookup a single exact-match indexed query (`WHERE path = ?`) instead of a scan over every record's category list, and what lets a namespace listing report direct and subtree counts from one statement. The rows are maintained inside the same transaction that writes the record row, so a single write can never leave the index describing a record that no longer exists; deletes and `sync(rebuild=True)` clear them, and `rebuild_derived_state` (`memory doctor --fix`) rebuilds them from canonical Markdown.

Scoping is a **resolution order**, not a filter on results. `hybrid_search(..., category=...)` collects candidates from every channel first, then drops out-of-scope IDs *before* ranking and *before* link-expansion seeds are chosen. Placing the prune there rather than after fusion means an out-of-scope record can neither earn an RRF rank nor drag its neighbours along on a one-hop edge — a record inside `billing` never arrives because something in `auth` pointed at it. Three edge cases are deliberate: an **unknown** path narrows to nothing (a typo must not silently match everything), an **empty** path means "no scope", and `--as-of` reads are unscoped because a historical read asks for a retired revision. Case is folded on both sides, so `--category AUTH` matches `auth/oauth`.

`memory grep` answers the opposite question from search: "where does this exact string appear?" Hybrid retrieval ranks fuzzy evidence; a grep reports literal line matches, and is better answered by the canonical files than by an index — the Markdown *is* the source of truth, so a grep cannot be stale, cannot miss a hand-edited file, and needs no rebuild. It therefore never opens, creates or trusts `memory.db`: a scope that has never been indexed still answers, and a file the index has never seen is still searched. There is no ranking, no embedding and no eligibility filtering — a `staged` record is still greppable, because the caller asked a literal question. Every matched line is redacted again before it is returned (idempotent in practice, applied because a grep result is quoted verbatim into an agent's context and must not become the one path that echoes a secret that slipped through). Malformed files are skipped with a stable reason rather than parsed permissively into an invented identity, and `truncated` reports when the match cap was hit so a bounded answer is never mistaken for a complete one. `MAX_RESULTS = 200` and `MAX_CONTEXT_LINES = 5` bound the response.

## Skills

A skill is a versioned procedure with explicit trigger conditions — not a prompt snippet:

```
memories/skills/fix-docker-port-conflict/
├── SKILL.md     # frontmatter: name, version, trigger, confidence, success_rate
└── check.sh     # optional executable validation script
```

```yaml
---
name: fix-docker-port-conflict
version: 1
trigger: {tool: docker, error_class: port-conflict, os: linux}
confidence: verified        # verified | agent-inferred
success_rate: 1.0           # updated from telemetry
---
# steps…
```

- **Matching** (`match_skills`): structured trigger fingerprint first (`tool`, `error_class`, `os`, `path_glob` confirmed by the current context), then keyword fallback over summary/body. Project skills live in the project scope; global skills in `~/.agent-memory/memories/skills/`.
- **Telemetry** (`record_skill_outcome`): each application updates `success_rate` with an exponential moving average (α = 0.3) and bumps `recall_count`.
- **Capture** (`create_skill`): verified or user-stated skills land in `memories/skills/<slug>/SKILL.md`; agent-inferred skills land in `memories/staging/skills/<slug>/SKILL.md` for review.

## Security & secret redaction

All storage is strictly local. In agent-driven MCP mode the memory server makes zero external network calls; optional headless CLI/API consolidation uses only operator-selected extractors and the agent's existing credentials and can be disabled at any time. Project configuration cannot select an extractor. Transcript-derived contradictions and telemetry can mutate only memory IDs authorized by the session's injected set. Filesystem boundaries reject path traversal, symlink escapes, and redirect-based credential forwarding. Python's regex engine has no portable timeout, so grep rejects nested variable-length repetitions, bounds pattern and line lengths, and caps caller-requested results; this is a conservative mitigation rather than a proof that every pathological regex is safe.

**Redaction pipeline** (`redact_secrets`, regex-only, idempotent) runs before *any* content is persisted — transcript capture (L0) and memory writes (`upsert_record`) alike. Matched values are replaced with the literal `[REDACTED]`, keeping surrounding context (key name, quotes) readable:

1. **PEM private-key blocks** (`-----BEGIN … PRIVATE KEY----- … -----END … PRIVATE KEY-----`).
2. **Bearer tokens** (`Bearer <token>`; only the token value is nulled).
3. **Provider keys**, most-specific prefix first so generic patterns cannot consume longer prefixes: Anthropic `sk-ant-…`, GitHub fine-grained `github_pat_…`, GitHub legacy `ghp_…`, GitHub OAuth `gho_…`, Slack `xox[baprs]-…`, AWS `AKIA[0-9A-Z]{16}`, then generic OpenAI `sk-…`.
4. **High-entropy assignments for secret-named keys**: `(api_key|secret|password|token|client_secret)\s*[:=]\s*['"]?[A-Za-z0-9_\-/+=]{16,}['"]?`.

`contains_secret(text)` reports whether `redact_secrets` would change a string. Because redaction is a pure regex pass, it is cheap enough to run inline on every transcript line and memory write.

**Recursive redaction.** Content is not only free text: skills carry `trigger` dicts and `extra_provenance` entries, working state carries plans, todos, and open loops. `redact_structure` walks those nested dict/list values so secret-shaped strings are scrubbed wherever they appear before canonical files or the SQLite mirror are written.

**Provenance trust is a claim, not authentication.** Every record records `source.trust` (`user`, `verified_agent`, `transcript`, `untrusted`). Direct CLI/MCP writes default to `user`; imported docs default to `untrusted`; transcript extraction and watcher/auto-skill recovery default to `transcript`; agent-authored skills default to `verified_agent`. A caller can assert `--trust verified_agent`, so the field is honest provenance metadata, not a cryptographic guarantee: it never gates access, only informs review. Records written before the field existed read back as `untrusted` and are rewritten canonically on the next upsert.

**Poisoning scanner and staged quarantine.** `security.py` is dependency-free and heuristic. It scans summary, body, entities, triggers, skill scripts, provenance, and working-state values for instruction override, system-prompt or credential exfiltration, role hijack, deception, safety bypass, destructive/remote-code commands, privilege escalation, hidden Unicode, and base64-encoded instruction payloads (blobs of 80+ characters that decode to mostly-printable text). Findings are stable codes plus a field name, with **no matched text echoed**, so quarantine metadata cannot re-leak the payload. Any scanner-positive payload is written as `status="staged"` (reusing the existing human-review quarantine) instead of being indexed as active memory, and named ingress routes check *before* side effects:

- `memory add` (including procedural add → `create_skill`) and promotion across scopes;
- consolidation atoms before they merge into an active predecessor, contradiction replacement, and GC near-duplicate merges (a suspicious merge refuses and stages the incoming atom instead of touching the good record);
- docs/transcript imports and the transcript watcher;
- markdown dropped into `memories/` and then `sync`/`rebuild` (external files are quarantined and moved out of the active tree); rebuilds do not re-flag an unchanged payload a human already approved, but a meaningful edit or a new finding restages it;
- skill creation/evolution, including auto-approved evolutions (a suspicious preview never rewrites the active skill asset) and recovery from turns;
- hook working state (suspicious loops are withheld from the live state, clean loops are kept).

**Skill sidecars and shared eligibility.** `skill_sidecars.py` owns the exact sibling `check.sh` of an indexed skill. After the Markdown sync pass (and on rebuild, including a Git remote pull), it compares the persisted script identity/presence/hash in `security_scan.scripts` with disk even when `SKILL.md` is untouched. A suspicious bundle is quarantined together: `SKILL.md` and the redacted script move to `memories/staging/skills/` with findings, leaving no active owned artifact; staged replacement scripts are preserved for review. Escaping symlinks, non-regular scripts and destination collisions are refused and reported. Creating a skill at a slug whose `SKILL.md` is gone (for example after archive or delete) inspects any leftover sibling `check.sh` as part of the new payload: a suspicious script stages the whole bundle, a clean script is bound to the new record, and a supplied script replaces it. Approval also refuses to activate a destination script that was not part of the reviewed staged bundle. One shared `eligibility.is_eligible` policy (not archived/staged/superseded) governs retrieval, session bundles, open-loop fallback, skill matching, entity-graph contributions and the newly captured/replacement skill paths, so quarantined records cannot steer injection or graph expansion.

The scanner is a false-positive/false-negative-prone heuristic, not a security boundary: novel phrasing, other languages, other encodings, or multi-turn assembly can evade it, and benign docs quoting attack text will be quarantined for review. Only scanner-positive payloads create a new quarantine; clean content keeps its pre-existing confidence/status behavior.

**Physical scope isolation:** project A (`<repo-A>/.agent-memory/memory.db`) and project B (`<repo-B>/.agent-memory/memory.db`) are separate databases. Queries open only the current repo's DB and the global `~/.agent-memory/memory.db`, so cross-project leakage is impossible by construction. In project scopes, git is the audit log: `memories/` and `config.yaml` are committable while `memory.db*`, `working/`, and `transcripts/` are gitignored.

## Configuration

Per-scope `config.yaml` (global `~/.agent-memory/config.yaml`, project `<repo>/.agent-memory/config.yaml`). Project values override global for embedding, retrieval, and flags, but never for `extractor`:

```yaml
embedding:
  enabled: true
  provider: fastembed           # fastembed | none
  model_name: BAAI/bge-small-en-v1.5
  dimension: 384
extractor:
  mode: auto                    # mcp | cli | api | auto
  cli_command: null             # e.g. "claude -p --model haiku"
  api_base_url: null            # e.g. "http://localhost:11434/v1"
  api_key_env: OPENAI_API_KEY
  api_model: gpt-4o-mini
retrieval:
  proactive_budget_tokens: 1500
  auto_recall_budget_tokens: 800
  rrf_k: 60
  l2_merge_cosine_threshold: 0.88
  l2_merge_jaccard_threshold: 0.75
  l3_promotion_recall_threshold: 3
  episodic_archive_days: 90
  core_token_budget: 400
```

Environment overrides, highest precedence first:

| Variable | Effect |
|---|---|
| `AGENT_MEMORY_CWD` | Working directory used to resolve the project scope (repo-root discovery). Read by the MCP server, which is launched by the agent and therefore cannot take a `--cwd` flag — the CLI's `--cwd` flag is its direct equivalent. Unset → the process working directory. |
| `AGENT_MEMORY_PROJECT_DIR` | Overrides the project scope directory directly (normally `<repo>/.agent-memory`). The adapter config sets this. |
| `AGENT_MEMORY_GLOBAL_DIR` | Overrides the global scope directory (normally `~/.agent-memory`). |

Scope resolution order: explicit `project_dir` / `global_dir` arguments → `AGENT_MEMORY_PROJECT_DIR` / `AGENT_MEMORY_GLOBAL_DIR` → (project scope only) repo-root discovery from `AGENT_MEMORY_CWD` or the process working directory → `~/.agent-memory`.
