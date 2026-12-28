# Agent Memory — Module Contracts & File Ownership (v0.4.0)

Every agent working in `<repo>` MUST respect strict file ownership so parallel workers never overwrite each other's files.

This document describes the shipped v0.4.0 module boundaries. The authoritative behavior
and limits remain [../../docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md); generated public
surfaces live in [../../docs/CLI_AND_MCP_REFERENCE.md](../../docs/CLI_AND_MCP_REFERENCE.md).

Shared foundation (already implemented, DO NOT modify unless fixing a bug):
- `src/agent_memory/__init__.py`
- `src/agent_memory/models.py` (`MemoryRecord`, `MemorySource`, `CandidateAtom`, `TelemetryItem`, `SearchResult`, `SessionWorkingState`, `generate_memory_id`, `utc_now_iso`)
- `src/agent_memory/config.py` (`MemoryConfig`, `ExtractorConfig`, `EmbeddingConfig`, `RetrievalConfig`, `load_config`, `ensure_scope_layout`, `resolve_project_root`)

---

## Worker 1: `store-claude`
**Owned files (ONLY create/edit these files):**
- `src/agent_memory/redaction.py`
- `src/agent_memory/store.py`
- `tests/test_store_and_models.py`

### Contract for `src/agent_memory/redaction.py`
- `redact_secrets(text: str) -> str`:
  - Redacts common secret patterns before storage, replacing the secret value with `[REDACTED]`:
    - OpenAI / Anthropic / GitHub / Slack / AWS keys (`sk-...`, `sk-ant-...`, `ghp_...`, `gho_...`, `github_pat_...`, `xox[baprs]-...`, `AKIA[0-9A-Z]{16}`)
    - Bearer tokens (`Bearer <token>`)
    - Private key PEM blocks (`-----BEGIN ... PRIVATE KEY----- ... -----END ... PRIVATE KEY-----`)
    - High-entropy assignments for secret-named keys (`(api_key|secret|password|token|client_secret)\s*[:=]\s*['"]?[A-Za-z0-9_\-/+=]{16,}['"]?`)
- `contains_secret(text: str) -> bool`: returns `True` if `redact_secrets(text) != text`.

### Contract for `src/agent_memory/store.py`
- `tokenize_entities_and_terms(text: str) -> tuple[list[str], list[str]]`:
  - Extracts structured entities (`path:...`, `symbol:...`, `error:...`, `tool:...`) and normalized search tokens from text.
- `class ScopeStore`:
  - `__init__(self, scope_dir: Path | str, scope: MemoryScope = "project", is_project: bool = True, embedding_provider: EmbeddingProvider | None = None, initialize_layout: bool = True)`
    - Calls `ensure_scope_layout(self.scope_dir, is_project=(scope == "project"))` unless `initialize_layout=False`; maintenance rebuilds use the latter so a restore that captured `config.yaml` absence does not recreate it.
    - Opens `self.db_path = self.scope_dir / "memory.db"` with SQLite WAL (`PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA synchronous=NORMAL;`).
    - Initializes schema:
      - `memories` table storing all `MemoryRecord` metadata + `summary`, `body`, `rel_path`, `updated_at`.
      - `memories_fts` (`VIRTUAL TABLE USING fts5(id UNINDEXED, summary, body, entities, rel_path)`).
      - `file_index(rel_path TEXT PRIMARY KEY, mtime_ns INTEGER, sha256 TEXT, memory_id TEXT)`.
      - `entity_graph(entity_a TEXT, entity_b TEXT, weight INTEGER, PRIMARY KEY (entity_a, entity_b))`.
      - `recall_events(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, memory_id TEXT, label TEXT, reason TEXT, created_at TEXT)`.
      - `vector_embeddings(memory_id TEXT PRIMARY KEY, dim INTEGER, vector_json TEXT, space_key TEXT, space_json TEXT, content_fingerprint TEXT, embedded_at TEXT)` (plus optional `sqlite-vec` virtual table if `sqlite_vec` is importable, falling back cleanly to `vector_embeddings`). Legacy rows with `NULL` space/fingerprint metadata are unknown and refreshed rather than assumed comparable.
      - `memory_links(source_id, target_id, relation, origin, via, score, backend, model, dimensions, algorithm, space_key, source_fingerprint, target_fingerprint, dangling, updated_at, PRIMARY KEY(source_id, target_id, relation, origin))` — derived explicit/automatic edges. `origin` is `explicit` or `automatic`; `dangling` marks unresolved authored IDs.
      - `memory_link_state` — one derived marker recording the embedding space used for the current automatic-neighbor generation, so a read-only sync can skip an unchanged rebuild.
  - `target_rel_path(self, record: MemoryRecord) -> str`:
    - Computes canonical relative path under `memories/`:
      - `status == "staged"` -> `memories/staging/{record.id}.md`
      - `status == "archived"` or `record.superseded_by` -> `memories/archive/{record.id}.md`
      - `type == "procedural"` -> `memories/skills/{slug}/SKILL.md`
      - `type == "episodic"` -> `memories/episodic/{YYYY}/{MM}/{record.id}.md`
      - `type == "semantic"` -> `memories/semantic/{record.id}.md`
  - `upsert_record(self, record: MemoryRecord, embedding: list[float] | None = None) -> MemoryRecord`:
    - Redacts secrets in `record.summary` and `record.body` via `redact_secrets`.
    - Enforces payload-bound review: a meaningful edit to a previously approved payload restages it; telemetry/version/provenance/location changes do not invalidate the approval.
    - Writes Markdown atomically (`tempfile` + `os.replace`) to `self.scope_dir / rel_path` (if `record.rel_path` changed, removes the old file).
    - Updates `memories`, `memories_fts`, `file_index`, `entity_graph` (co-occurring entities from eligible records only), `vector_embeddings`, and derived `memory_links` edges.
    - Embedding input is always the normalized redacted summary/body content from `embedding_preparation`; telemetry-only writes reuse a fresh vector, while content edits, unknown legacy metadata and backend changes are recomputed under the actual effective space.
    - After the write it refreshes scope-derived explicit/automatic links (see `memory_links.py`) without modifying any unrelated Markdown.
  - `get_record(self, memory_id: str) -> MemoryRecord | None`
  - `list_records(self, status: str | None = None, type: str | None = None, include_archived: bool = False) -> list[MemoryRecord]`
  - `list_ranking_records(self) -> list[MemoryRecord]`: non-archived records newest first, carrying only identity, text, entities, recall count and lifecycle columns; hydrate selections with `get_records`.
  - `read_snapshot(self) -> ContextManager[None]`: serves the reads inside the block from one consistent SQLite snapshot (reuses an active transaction).
  - `delete_record(self, memory_id: str) -> bool`: deletes markdown file and all DB rows; retracts durably owned `core.md` bullets.
  - `archive_record(self, memory_id: str, superseded_by: str | None = None) -> MemoryRecord | None`: moves markdown file to `memories/archive/{id}.md`, sets `status="archived"` (and `superseded_by` if given), updates DB.
  - `sync(self, rebuild: bool = False) -> dict[str, Any]`:
    - Scans `memories/{semantic,episodic,skills,staging,archive}` for `.md` files (excluding `core.md`).
    - Compares `(rel_path, mtime_ns, sha256)` against `file_index`.
    - Re-indexes added/modified files, removes DB entries for deleted files, returns `{"added": ..., "updated": ..., "removed": ...}` (plus `"errors"` when a sidecar bundle could not be reconciled safely).
    - Also reconciles every indexed skill's exact sibling `check.sh` (identity/presence/hash) so sidecar-only add/modify/remove is detected even when `SKILL.md` is unchanged, retracts ineligible generated `core.md` bullets, and rebuilds derived explicit/automatic `memory_links` once per pass.
  - `search_fts(self, query: str, type_filter: str | None = None, limit: int = 30) -> list[tuple[MemoryRecord, float]]`:
    - Runs FTS5 BM25 query (sanitizing FTS5 special characters safely) with `status NOT IN ('archived', 'staged') AND superseded_by IS NULL`.
  - `get_related_entities(self, entities: list[str], limit: int = 10) -> list[str]`: 1-hop expansion from `entity_graph`; only content from eligible (non-staged, non-archived, non-superseded) records contributes.
  - `recall_by_entity(self, entity: str, limit: int = 20) -> list[MemoryRecord]`: active entity recall, excluding expired records.
  - `recall_by_entities(self, entities: Sequence[str], limit: int = 20, *, include_expired: bool = False) -> dict[str, list[MemoryRecord]]`: batched entity recall with a separate limit for each entity, applied after expiry filtering by default.
  - `upsert_embedding(self, memory_id: str, vector: list[float], *, space: EmbeddingSpace | None = None, content_fingerprint: str | None = None) -> None`
  - `refresh_embeddings(self) -> int`, `refresh_embedding(self, record: MemoryRecord) -> bool`
  - `current_embedding_space(self) -> EmbeddingSpace | None`, `embedding_status(self) -> dict[str, Any]`
  - `search_vectors(self, query_vector: list[float], type_filter: str | None = None, limit: int = 30, space: EmbeddingSpace | None = None) -> list[tuple[MemoryRecord, float]]`:
    - Compares only rows whose persisted space key and dimension match the query space; unknown legacy, foreign-backend, malformed and non-finite vectors are excluded before cosine scoring.
    - Scores from memory IDs and vectors only, then loads full rows for the `limit` winners with one batched `get_records`; both reads share one SQLite snapshot (a deferred read transaction unless one is already open), so a concurrent write cannot drop or change a winner. Tied scores keep scan order.
  - `read_core_md(self) -> str` and `write_core_md(self, content: str) -> None` (enforcing <=20 non-comment lines helper or preserving header).
  - `save_working_state(self, state: SessionWorkingState) -> Path` and `load_working_state(self, session_id: str = "latest") -> SessionWorkingState | None`
  - `log_recall_event(self, session_id: str, memory_id: str, label: str, reason: str | None = None) -> None`
  - `get_recent_ignored_ids(self, last_n_sessions: int = 2) -> set[str]`

---

## Worker 2: `retrieval-omp`
**Owned files (ONLY create/edit these files):**
- `src/agent_memory/embeddings.py`
- `src/agent_memory/retrieval.py`
- `src/agent_memory/filters.py`
- `src/agent_memory/eval_harness.py`
- `tests/test_retrieval_and_eval.py`

### Contract for `src/agent_memory/embeddings.py`
- `cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float`
- `jaccard_similarity(text_a: str, entities_a: list[str], text_b: str, entities_b: list[str]) -> float`
- `class EmbeddingProvider`:
  - `embed_texts(self, texts: list[str]) -> list[list[float]]`
  - `embed_query(self, query: str) -> list[float] | None`
  - `embedding_space(self) -> EmbeddingSpace | None`: reports the *effective* backend/model/dimension/algorithm/input identity after the latest call (`hash` when a configured model fell back), or `None` when disabled.
- `EmbeddingSpace(backend, model, dimensions, algorithm, input_version)`: frozen identity with a persisted comparison `key`; vectors from different keys are never compared.
- `get_embedding_provider(config: EmbeddingConfig | None = None) -> EmbeddingProvider`:
  - Uses `fastembed` (`TextEmbedding`) if installed and `config.enabled` is True; otherwise falls back cleanly to a deterministic local trigram/token feature-hashing embedding (`HashEmbeddingProvider`, dim=384) or disabled provider so vector search and tests work offline without network downloads.

### Contract for `src/agent_memory/embedding_preparation.py`
- `normalize_embedding_text(text: str) -> str`: redact, unify line endings, trim trailing whitespace and collapse repeated blank lines.
- `document_embedding_text(record) -> str` and `document_fingerprint(record) -> str`: canonical summary/body input excluding counters, history, pending proposals and derived links.
- `prepare_document_embedding(provider, text, *, fingerprint=None) -> PreparedEmbedding | None` and `prepare_query_embedding(provider, query) -> PreparedEmbedding | None`: validate finite numeric output, record the effective space and content fingerprint after the call (including runtime fallback).

### Contract for `src/agent_memory/embedding_index.py`
- `ScopeStore` delegates `upsert_embedding`, `refresh_embedding(s)`, `current_embedding_space`, `embedding_status` and `search_vectors` here. The module reads vector metadata once per refresh pass, never compares rows with a different space key, and regenerates mixed-space rows after a mid-pass provider fallback.
- `record_fingerprint(store, record) -> str`: the record's content fingerprint through the scope memo that `refresh_embeddings` rebuilds each pass; an entry is reused only while summary and body are identical. Automatic-link freshness checks use it so they do not re-normalize every record.

### Contract for `src/agent_memory/memory_links.py`
- Canonical authored fields on `MemoryRecord`: `links` and `evolution` (lists of `{target, relation?, reason?, at?}` objects; `target`/`id`/`from` accepted on read). Both are serialized only by `to_frontmatter_dict(include_history=True)`, so public recall output and legacy files keep their shape.
- `normalize_entity(value)` / `normalized_entities(record)`: trimmed, whitespace-collapsed, lower-cased entity/tag labels used to decide shared membership.
- `parse_wikilinks(text)`: deduplicated memory-ID targets only; titles, paths, inline code spans and fenced code blocks produce nothing. `[[id|label]]` resolves to `id`.
- `replace_explicit_links(store)`: rebuilds `memory_links` rows with `origin = explicit` from one batched record read; a `via` column records `frontmatter`, `wikilink` or `evolution`. Resolution is exact same-scope ID only; unknown targets stay as `dangling=1` rows and are never traversal candidates. `supersedes`/`superseded_by` produce evolution edges (`promotes` for L3 clones).
- `recompute_automatic_links(store, *, refresh_embeddings=True)`: scope-wide selection of at most `AUTOMATIC_LIMIT = 3` neighbors per eligible record (`origin = automatic`, `via = embedding`), requiring a shared normalized entity/tag, fresh vectors in the current effective space (fingerprint + dimension exact) and cosine `>= AUTOMATIC_THRESHOLD = 0.65`. Deterministic order is descending cosine then target ID. Rows store score plus effective backend/model/dimensions/algorithm/space key and source/target fingerprints. `None`/zero/non-finite/foreign-space vectors are excluded.
- `refresh_scope_links(store, *, refresh_embeddings=True)`: rebuilds both authored and automatic edges and returns `{"explicit": n, "automatic": m}`. `ScopeStore.upsert_record`, `delete_record` and `sync` call it so content, entity, membership, lifecycle, deletion and provider changes update every affected source's ranking. It never writes Markdown. A derived `memory_link_state` marker records the effective space, and `links_pending(store)` lets a read-only sync over an unchanged scope skip the rebuild entirely.
- Inspection: `get_memory_links(store, memory_id=None, *, direction="both", origins=None, include_dangling=False)`, `get_automatic_neighbors(store, id)`, `get_dangling_memory_links(store, id=None)` and `link_status(store)` (effective space + origin counts + dangling count). `ScopeStore` exposes the same names as methods.

### Contract for `src/agent_memory/link_retrieval.py`
- `LINK_SEED_LIMIT = 5`, `LINK_NEIGHBORS_PER_SEED = 3`, `LINK_CANDIDATE_LIMIT = 15`.
- `select_link_expansion(store, seeds, *, type_filter=None, include_archived=False) -> list[ExpandedLink]`: expands at most five distinct seeds by at most three eligible outgoing authored/automatic neighbors each, with at most fifteen unique targets per scope. Authored edges sort before automatic ones; targets reached through several paths are expanded once; seed back-edges are skipped so expansion is exactly one hop. Both endpoints are re-read from the index (`ScopeStore.get_records`, one batched query) and rechecked for scope-local eligibility and the type filter. Dangling edges are never returned.

### Contract for `src/agent_memory/graph_surface.py`
- `inspect_memory_graph(engine, memory_id=None, *, scope="all", direction="both", record_recommendations=False) -> dict`: read-only graph diagnostics for one ID (or per-scope counts when omitted). Nodes expose `scope`, `type`, `status`, `level`, `summary`, `pending`, `has_history`, effective `space`, `edges` with `direction`/`relation`/`origin`/`via`/`score`/backend/`dangling`, `dangling` links, automatic-neighbor `recommendations`, and bounded redacted `evolution`. Bodies, revisions and pending proposal content are never serialized. `scope="project"` with no project vault returns `project_scope_unavailable`; the same ID in both scopes yields one node per scope. `record_recommendations=True` is the explicit owner-only evolution write.

### Contract for `src/agent_memory/memory_evolution.py`
- `record_evolution_recommendations(store, memory_id, *, at=None) -> dict`: writes at most `EVOLUTION_RECOMMENDATION_LIMIT = 3` redacted automatic-neighbor entries into the owning record's `evolution` list. Existing authored entries and links are preserved, previously generated recommendations are replaced (bounded), neighbor files are untouched, and ineligible/staged targets or records are refused. Repeated calls with unchanged neighbors do not rewrite the record.
- `bounded_evolution_entries(record, *, limit=EVOLUTION_DISPLAY_LIMIT)` returns the redacted, size-capped projection used by graph inspection.

### Contract for `src/agent_memory/correction_surface.py`
- `correct_memory(engine, target, *, mode="amend", scope=None, content=None, summary=None, body="", entities=None, reason="", actor="user", session_id="manual", agent="cli", trust="user") -> dict`: shared public boundary for `memory correct` and `memory_correct`.
- `resolve_correction_target(engine, target, scope)`: an exact ID wins; a query must match exactly one active eligible record (never a ranked result), and the same ID in both scopes without `scope` is `ambiguous_scope`. An explicit unavailable project scope returns `project_scope_unavailable` rather than falling back to global; pending proposals and historical revisions are not targetable.
- Output carries `ok`, `mode`, `scope`, `memory_id`/`target_id`, `query_resolved`, `pending`, `version`, `previous_version` and `revisions`. `pending: true` means the change was stored as a `pending_amendment` and must be resolved with `memory review`.

### Contract for `src/agent_memory/corrections.py`
- `amend_record(...)`: for a clean provisional non-core target, preserves `id`/`created_at`, appends one nonrecursive revision (summary/body/entities/level/status/validity interval), increments `version` once and activates the new content. Verified/core-backed/already-reviewed/scanner-positive targets persist `pending_amendment` instead and leave approved content untouched.
- `supersede_record(...)`: creates a new ID with `correction_kind="supersede"`; a pending replacement does not deactivate its predecessor, and activation closes the predecessor's half-open interval and archives it. L3 promotion clones remain distinct (`promotes`).
- `approve_pending_amendment(...)` / `reject_pending_amendment(...)`: approval re-checks base version/content fingerprint, snapshots the old revision, activates at the approval instant, clears the proposal and updates only the durably owned core bullet; rejection/duplicate/stale/archived targets fail without changing active content.
- `scope_mutation(store)` is a reentrant cooperative lock at `<scope>/working/.mutation.lock`; it does not stop external editors and is not a transaction system.
- `src/agent_memory/history.py` selects the revision valid at an `as_of` instant using half-open intervals; historical search scans canonical records rather than current FTS/vector candidates and never exposes pending proposals.

### Contract for `src/agent_memory/disclosure.py`
- `DisclosureTier = Literal["l0", "outline", "l1", "l2"]` (`outline` = body heading structure with line numbers, no prose); `parse_disclosure_tier(value) -> DisclosureTier | None` raises `DisclosureError("invalid_tier")` for anything else and returns `None` when omitted. Tiers are separate from the record's `level` (distillation `L0`-`L3`) and never change eligibility.
- `memory_content_lines(record) -> list[str]`: redacted canonical content (summary + body, no frontmatter), split into lines. `derive_line_count(record)` and `derive_abstract(record) -> (text, truncated)` are read-time derivations from that content/summary; they never rewrite the Markdown.
- `project_record(record, tier) -> dict`: shared `l0`/`l1`/`l2` projection. `l0` has identity plus a bounded abstract and no body; `l1` adds a deterministic overview bounded to 12 lines / 600 characters, `truncated`, `total_lines`, entities (`ENTITY_LIMIT = 20`) and authored anchors (`ANCHOR_LIMIT = 20`, IDs/relations only); `l2` adds the full selected redacted `content`. The projection never includes `revisions`, `pending_amendment`, `links` or `evolution`.
- `format_memory_record(record, tier, project_name=None) -> str` and `project_search_results(results, tier) -> list[dict]`: the text and JSON/MCP projections used across the CLI and MCP surfaces. `retrieval.format_results_within_budget(..., tier=None)` keeps its legacy output when the tier is omitted.
- `slice_memory_content(record, *, start_line=None, end_line=None) -> dict`: 1-based inclusive slicing over redacted content lines. Blank lines are preserved; `end` past EOF clips; `start` past EOF returns `empty` with `lines: []`; a wider request is clipped to `MAX_SLICE_LINES = 200` and reports `truncated`/`next_start`. Malformed/non-integer/zero/negative ranges raise `invalid_range`; `end < start` raises `reversed_range`. The envelope carries `id`, `scope`, `version`, `total_lines`, `start_line`, `end_line`, `lines` and `content`.
- `validate_memory_id(value) -> str` accepts an exact ID-shaped string only and raises `invalid_memory_id` for path-like input. `MemoryEngine.slice_memory(memory_id, start_line=None, end_line=None, scope=None)` resolves that exact ID across the selected scopes (explicit missing project scope errors rather than falling back), returning `not_found`/`ambiguous_scope` where applicable. It never opens a file path.

### Contract for `src/agent_memory/retrieval.py`
- Private `_session_start.py` owns session-start candidate ranking and snapshot-bound hydration; `retrieval.py` retains the public bundle API. Store batch/list reads, including `ScopeStore.list_ranking_records`, delegate to `_store_queries.py`.
- `understand_query(query: str) -> dict[str, Any]`:
  - Extracts entities (`path:...`, `repo:...`, `error:...`, `topic:...`), search tokens, and classifies intent (`"procedural"`, `"episodic"`, `"semantic"`, or `"general"`).
- `hybrid_search(query: str, stores: list[ScopeStore], config: RetrievalConfig | None = None, embedding_provider: EmbeddingProvider | None = None, type_filter: str | None = None, limit: int = 10) -> list[SearchResult]`:
  - Calls `store.sync()` on each store.
  - Runs `understand_query(query)` and expands 1-hop entities via `store.get_related_entities(...)`.
  - Fetches candidates via `store.search_fts(...)`, `store.recall_by_entities(...)`, and `store.search_vectors(...)` (if `embedding_provider` returns a vector).
  - Adds one bounded memory-link hop from at most five direct seeds per scope (`link_retrieval.select_link_expansion`), with a `link` matched channel. Historical (`as_of`) reads return before this channel so current automatic edges cannot leak into the past.
  - Applies Reciprocal Rank Fusion (`k = config.rrf_k`), boosting `project` scope over `global` scope (e.g. `1.15x`).
  - Applies deterministic reranking: `rrf_score * type_prior * status_weight * recency_decay * (1.0 + 0.25 * math.log1p(record.recall_count)) * (0.85 ** record.ignored_count)`.
  - Filters out `status in ("archived", "staged")` and `superseded_by is not None`.
  - Applies the optional `filters` argument (see `filters.py`) after ranking, so filtering narrows an already-ranked set without re-scoring it.
  - Resolves the optional `category` scope after every channel has contributed and *before* ranking and before link-expansion seeds, so an out-of-scope record can neither earn RRF rank nor drag its neighbours in on a one-hop edge. An unknown path narrows to nothing, an empty path means "no scope", and `as_of` reads are unscoped.
  - On a current read only, drops records that an active (non-`staged`) successor invalidates, using the `invalidates` edges in `memory_links`. `as_of` and `include_archived` reads skip that drop so retired content stays reachable.
- `format_results_within_budget(results: list[SearchResult], max_tokens: int = 800, project_name: str | None = None, tier: DisclosureTier | None = None) -> str`
- `build_session_start_bundle(project_store: ScopeStore | None, global_store: ScopeStore | None, touched_files: list[str] | None = None, task_hint: str | None = None, max_tokens: int = 1500) -> dict[str, Any]`:
  - Stratified session-start bundle (Section 8):
    - `core_md` (from project + global `read_core_md()`)
    - Up to 3 `open_loops` (from latest working state or recent episodic records)
    - Up to 4 project facts matched to `touched_files`
    - Up to 2 global preferences
    - Suppresses memories in `get_recent_ignored_ids(last_n_sessions=2)` (novelty check).
    - Returns `{"text": formatted_bundle, "injected_ids": [...], "sections": {...}}`.

### Contract for `src/agent_memory/filters.py`
- `parse_filter(value: Any) -> Any`: accepts `None`, a JSON string (or a bare `key=value` string), or an already-decoded object.
- `matches(record: Any, filters: Any) -> bool`: pure, deterministic, SQL-free evaluation of a filter against a record. Supports implicit-AND lists and maps, `and`/`or`/`not` (plus `$and`/`$or`/`$not` and `all`/`any`/`none`), single `{"field", "op", "value"}` conditions, equality shorthand, operator dicts (`eq`, `ne`, `in`, `nin`, `contains`, `gt`, `gte`, `lt`, `lte`, `exists`, `startswith`, `endswith`, `regex`), dotted metadata paths (`metadata.env`) and metadata shorthand.

### Contract for `src/agent_memory/categories.py`
- Pure, dependency-free path rules shared by every consumer. No I/O, no SQL.
- `normalize_category(value) -> str`: trims, collapses whitespace around `/` segments, drops empty segments. Casing is **preserved** (display is canonical), and a leading/trailing `/` is dropped.
- `normalize_categories(value) -> list[str]`: accepts `None`, a single string or an iterable; order-preserving dedupe on the case-folded key.
- `category_key(value) -> str`: the case-folded comparison form of one category.
- `category_paths(categories) -> list[str]`: the ancestor expansion, sorted. `["auth/oauth"]` yields `["auth", "auth/oauth"]`.
- `subtree_matches(category, prefix) -> bool`: `prefix` matches `category` when it equals it or is an ancestor of it, compared case-insensitively. An empty `prefix` matches nothing, so an empty scope can never silently mean "everything".

### Contract for `src/agent_memory/category_index.py`
- Derived namespace table `memory_categories(memory_id, path, leaf)` with a `path` index. Disposable state: rebuilt by `sync(rebuild=True)`, by `rebuild_derived_state` and by `replace_category_index`; never written to canonical Markdown.
- `ensure_category_index_schema(conn)`: additive `CREATE TABLE IF NOT EXISTS` + index, so an existing database is migrated in place.
- `category_rows_for(memory_id, categories) -> list[tuple[str, str, int]]`: pure, transaction-free `(id, path, leaf)` expansion, so a caller already inside a write transaction maintains the index without opening a nested one. `leaf` is 1 only on the record's own full path.
- `category_subtree_ids(store, prefix) -> set[str]`: one exact-match indexed lookup. Unknown or empty prefix returns an empty set.
- `category_namespace(store, prefix=None) -> list[dict]`: one statement, filtered in Python through `subtree_matches` so no `LIKE` pattern is built from caller input. Each node reports `path`, `depth`, `records` (filed directly) and `subtree_records` (anywhere inside). No `prefix` lists the whole tree; a prefix naming no node returns `[]`.
- `ScopeStore` exposes these as methods (`replace_category_index`, `category_subtree_ids`, `category_namespace`) and maintains the rows inside `_replace_db_row`'s existing transaction, plus on `delete_record`.

### Contract for `src/agent_memory/grep_surface.py`
- `grep_memories(scope_dir, pattern, *, regex=False, ignore_case=False, limit=MAX_RESULTS, context=0, status=None) -> dict`: literal (or `--regex`) search over canonical Markdown in one scope.
  - Reads through `iter_canonical_paths` / `parse_canonical_file`: the derived index is never opened, created or trusted, so a hand-edited file and a never-indexed scope both still answer.
  - No ranking, no embeddings, no eligibility filtering — a `staged` record is still greppable.
  - Returns `ok`, `pattern`, `regex`, `ignore_case`, `scanned_files`, `matches` (`memory_id`, `rel_path`, `summary`, `status`, `categories`, `line`, `text`), `truncated` and `skipped` (`path` + stable reason).
  - Every returned line is redacted again, because a grep result is quoted verbatim into an agent's context.
  - Malformed files are skipped with the canonical parser's reason code rather than parsed permissively. `limit` caps matches (and therefore files read); `context` is clamped to `MAX_CONTEXT_LINES = 5`. An empty pattern or an invalid regex raises `ValueError`.

### Contract for `src/agent_memory/eval_harness.py`
- `run_eval(fixtures_path: Path | str | None = None, ..., targets: EvalTargets = DEFAULT_TARGETS) -> dict[str, Any]`:
  - Runs retrieval benchmark over a built-in default fixture suite (at least 10 realistic coding-agent turns across semantic, episodic, and procedural queries) or a user-supplied JSON/YAML fixture file.
  - Computes and returns `recall_at_5_semantic`, `recall_at_5_episodic`, `precision_at_5`, `p95_latency_ms`, `targets_met` (per metric), `missed_targets`, and `passed: bool` (true only when `missed_targets` is empty).
- `EvalTargets` / `DEFAULT_TARGETS`: the single definition of the scorecard thresholds (recall floors, precision floor, p95 ceiling). `benchmarks/run_benchmark.py`, `memory eval` and the test suite read this class instead of repeating the numbers; `targets.met(metrics)`, `targets.missed(metrics)` and `targets.describe(key)` implement the comparison so floor vs. ceiling can never be swapped.

---

## Worker 3: `lifecycle-kimi`
**Owned files (ONLY create/edit these files):**
- `src/agent_memory/consolidate.py`
- `tests/test_consolidate_and_lifecycle.py`

### Contract for `src/agent_memory/consolidate.py`
- `append_transcript(scope_dir: Path, session_id: str, turn: int, role: str, content: str, tool_calls: list[dict[str, Any]] | None = None) -> Path`:
  - Redacts secrets via `redact_secrets`, appends JSONL line to `scope_dir / "transcripts" / f"{session_id}.jsonl"`.
- `read_transcript(scope_dir: Path, session_id: str) -> list[dict[str, Any]]`
- `get_extraction_prompt_and_schema(transcript_turns: list[dict[str, Any]], injected_ids: list[str] | None = None) -> dict[str, Any]`:
  - Tier 1 (Agent-driven MCP): returns instructions, JSON schema for `atoms` (`<=10`), `open_loops`, and `telemetry` (`used | ignored | harmful`) for the active agent to extract.
- `extract_atoms_fallback(transcript_turns: list[dict[str, Any]], config: ExtractorConfig | None = None) -> dict[str, Any]`:
  - Implements Tier 2 (headless CLI subprocess if `config.cli_command` is set), Tier 3 (`urllib.request` POST to `config.api_base_url` if set), and deterministic heuristic extraction fallback (extracting user preference statements, resolved errors, decisions, and open TODOs from transcript turns when no external CLI/API is configured).
- `ingest_extracted_atoms(store: ScopeStore, session_id: str, atoms: list[CandidateAtom | dict[str, Any]], open_loops: list[str] | None = None, telemetry: list[TelemetryItem | dict[str, Any]] | None = None, config: RetrievalConfig | None = None, embedding_provider: Any = None, agent: str = "cli", trust: TrustLevel = "transcript") -> dict[str, Any]`:
  - Applies L0 -> L1 -> L2 -> L3 gate rules:
    0. **Ingress scan**: the full atom payload (summary, body, entities, trigger, provenance) is scanned before any duplicate/contradiction/core effect. Scanner-positive atoms are written as `status="staged"` quarantine records with findings, never merged or used to retire a good predecessor; they appear in both `staged` and `quarantined`.
    1. **L1 -> L2 deterministic lazy merge**: checks existing active records in `store`. If cosine similarity >= `0.88` or `jaccard_similarity >= 0.75` (same type and non-contradicting), merges the new observation into the existing record (`level="L2"`, increments `recall_count`, merges `entities` and `extra_provenance`). If the merge result scans positive, the target is left untouched and the atom is staged instead. If `recall_count >= 3`, also creates/stages an L3 promotion candidate in `memories/staging/`.
    2. **Contradiction handling**: if `atom.contradicts_id` is set (or opposite preference detected on identical entity/topic):
       - If target record has `status == "provisional"`, creates new record with `supersedes=target.id` and calls `store.archive_record(target.id, superseded_by=new_record.id)`.
       - If target record has `status == "verified"`, writes candidate to `memories/staging/` (`status="staged"`) so human `memory review` decides.
       - The new candidate is scanned first; a suspicious candidate cannot supersede the target.
    3. **Normal L1 indexing**:
       - `type == "procedural"` -> written with `status="staged"` (`memories/staging/`).
       - `confidence == "user-stated"` -> written with `status="verified"` (and staged for `core.md` if foundational).
       - Otherwise (`agent-inferred`, `episodic` or `semantic`) -> written with `status="provisional"` and indexed immediately.
    4. **Open loops**: splits clean loops (working state + episodic summary) from scanner-positive loops (quarantined record), so suspicious text never enters active working memory.
    5. **Telemetry (`apply_telemetry`)**: processes `telemetry` list (`used` -> `recall_count++`, `last_recalled_at=utc_now_iso()`, stages for L3 if `recall_count >= 3`; `ignored` -> `ignored_count++`; `harmful` -> demotes record to `status="staged"` for review).
- `dispute_memory(store: ScopeStore, memory_id: str, reason: str, session_id: str = "manual") -> MemoryRecord | None`:
  - Logs `harmful` recall event, changes `status` to `"staged"`, moves file to `memories/staging/`, records dispute reason.
- `review_staging(store: ScopeStore, action: Literal["list", "approve", "reject"] = "list", memory_id: str | None = None, promote_to_core: bool = False) -> dict[str, Any]`:
  - Lists staged items (`status="staged"`, including each item's `trust`, `security_findings`, `review_required`, script identity/presence hashes, and any current payload-bound approval) plus pending same-ID amendment proposals (`pending_amendment`), whose proposed body is not serialized.
  - Approves only the payload shown at approval time: it re-scans the current content and sibling script, records a content-free payload fingerprint (record fields + script hashes + scanner version + findings), preserves origin trust/findings, moves the bundle to its active location, and optionally appends a bullet to `core.md` respecting <=20 lines. A failed Markdown/core/script write returns `ok: False` instead of claiming success.
  - Rejects by deleting the staged record and its owned script. A target owned by another record is refused (`ownership_collision`) without overwriting the good predecessor.
- `run_gc(store: ScopeStore, archive_days: int = 90) -> dict[str, int]`:
  - Archives unrecalled episodic/provisional memories older than `archive_days`, merges near-duplicates, rotates transcripts older than `archive_days`.
- `import_docs(store: ScopeStore, repo_root: Path) -> list[MemoryRecord]`:
  - Cold-start importer for `README.md`, `CONTRIBUTING.md`, `AGENTS.md`, `CLAUDE.md`, and `docs/adr/*.md`.

---

## Worker 4: `surface-droid`
**Owned files (ONLY create/edit these files):**
- `src/agent_memory/skills.py`
- `src/agent_memory/adapters.py`
- `tests/test_install_adapters.py` (adapters, hooks, watcher, installer)
- `tests/test_consolidate_and_lifecycle.py` (skill paths, shared)

### Contract for `src/agent_memory/skills.py`
- `create_skill(store: ScopeStore, name: str, steps_markdown: str, trigger: dict[str, Any], confidence: ConfidenceType = "agent-inferred", check_script: str | None = None, verified: bool = False) -> MemoryRecord`:
  - Writes `<scope_dir>/memories/skills/<slug>/SKILL.md` (or in `memories/staging/` if `not verified` and `confidence == "agent-inferred"`) with frontmatter (`name`, `version`, `trigger`, `confidence`, `success_rate: 1.0`) and optional executable `check.sh`.
  - When no `check_script` is supplied and the destination `SKILL.md` is gone (archive/delete leftover), a sibling `check.sh` is scanned as part of the new payload: findings stage the whole bundle, a clean script stays bound to the record, and an escaping symlink is refused without being followed.
  - When the slug still has an active owned bundle, its live `check.sh` is part of the candidate payload. A changed payload never reuses that record or overwrites its files: the candidate is staged as a complete bundle (superseding the predecessor only when review approves it), while the identical accepted payload returns the existing record unchanged.
- `match_skills(query: str, stores: list[ScopeStore], context: dict[str, Any] | None = None, limit: int = 2) -> list[MemoryRecord]`:
  - Matches procedural skills by structured trigger fingerprint first (`tool`, `error_class`, `os`, `path_glob`), then keyword fallback over skill summary/body.
- `record_skill_outcome(store: ScopeStore, skill_id_or_name: str, succeeded: bool) -> MemoryRecord | None`:
  - Updates `success_rate` (exponential moving average or count ratio) and `recall_count`.

### Contract for `src/agent_memory/adapters.py`
- Thin adapter helpers:
  - `SUPPORTED_ADAPTERS`: tuple of supported agent ids (`claude-code`, `codex`, `devin`, `droid`, `kimi`, `minimax`, `omp`, `opencode`, `amp`).
  - `generate_agent_config(agent: str, project_root: Path | None = None) -> dict[str, Any]`:
    - Returns the exact MCP server entry and `SessionStart` / `Stop` hook config snippets for the given coding agent (must be in `SUPPORTED_ADAPTERS`).
  - `handle_hook_event(event: Literal["session-start", "pre-prompt", "post-response", "stop"], payload: dict[str, Any], project_store: ScopeStore | None, global_store: ScopeStore | None) -> dict[str, Any]`:
    - Unified hook entrypoint used by CLI/adapters.
  - `TranscriptWatcher`:
    - Polls a directory of `.jsonl` transcript files, tracks byte offsets in a state file, and ingests new turns / triggers consolidation for completed sessions (universal fallback for agents without hooks).

---

## Lead Agent (`lead`)
**Owned files:**
- `src/agent_memory/engine.py` (High-level `MemoryEngine` unifying `project_store` + `global_store` + all MCP/CLI operations + `explain(memory_id)`)
- `src/agent_memory/abstention.py` (Opt-in query-coverage abstention behind `memory search --min-coverage` / `memory_search(min_coverage=...)`)
- `src/agent_memory/dedupe.py` (Exact-duplicate detection reused by `memory add` / `memory_add`)
- `src/agent_memory/erasure.py` (Content-free erasure receipts appended by `MemoryEngine.erase` / `memory forget`)
- `src/agent_memory/portable.py` (Redacted JSONL export/import bundle format for `memory export` / `memory import`)
- `src/agent_memory/stats.py` (Read-only vault statistics for `memory stats` / `memory_stats`)
- `src/agent_memory/remote_sync.py` (Git-based multi-machine sync behind `MemoryEngine.remote_sync` / `memory remote-sync`)
- `src/agent_memory/mcp_server.py` (MCP stdio server exposing `memory_search`, `memory_recall`, `memory_add`, `memory_correct`, `memory_forget`, `memory_dispute`, `memory_promote`, `memory_consolidate`, `memory_review`, `memory_edit`, `memory_search_replace`, `memory_grep`)
- `src/agent_memory/install.py` (Multi-agent installer behind `memory install`/`uninstall`: per-agent MCP/hook dialects, detection, backups, dry-run, `--check` status, opt-in `--rules` managed instruction blocks)
- `src/agent_memory/cli.py` (CLI `memory` with 30 subcommands: `search`, `recall`, `add`, `correct`, `forget`, `dispute`, `promote`, `consolidate`, `telemetry`, `review`, `sync`, `remote-sync`, `explain`, `graph`, `snapshot`, `doctor`, `drill-down`, `evolve-skill`, `session-start`, `gc`, `import-docs`, `import-transcripts`, `eval`, `adapter-config`, `install`, `uninstall`, `hook`, `watch`, `categories`, `grep`)
- `tests/test_surface_and_wire.py` (End-to-end integration tests)
- `tests/test_install_adapters.py` (Installer + adapter dialect tests)

---

## Maintenance module (`snapshots.py`)
**Owned files:**
- `src/agent_memory/snapshots.py`
- `tests/test_snapshots.py`

### Contract for `src/agent_memory/snapshots.py`
- `create_snapshot(*, scope="project", cwd=None, global_dir=None, project_dir=None, config=None, reason=None, kind="manual", restores=None, now=None) -> dict`: capture `memories/**` regular files plus `config.yaml` content/absence and publish one immutable `<scope>/snapshots/<id>/` (`manifest_version: 1`, ID/time/scope/kind/reason, sorted path/size/SHA-256 entries, absent roots) via temporary-directory rename. Symlinked/special owned files and mid-capture changes fail without publishing. A narrow `snapshots/` `.gitignore` entry is appended without rewriting existing text. `SnapshotError` codes are returned as `{"ok": False, "error": ...}`; absent project/global scopes error instead of being initialized.
- `list_snapshots(...) -> dict`: read published manifests only; hidden/incomplete/invalid directories are reported under `ignored`, sorted newest first. Never constructs a store or writes.
- `diff_snapshot(snapshot_id=None, *, against=None, ...)`: directional `base -> target` comparison with `added`/`changed`/`removed`; target is current state by default or another snapshot. Verifies base/target payloads.
- `preview_restore(snapshot_id, ...)`: read-only plan (`additions`/`replacements`/`deletions`, unchanged count, config presence) after strict manifest/path/type/size/hash/inventory/symlink validation.
- `restore_snapshot(snapshot_id, *, reason=None, ...)`: under the shared `corrections.scope_mutation` lock, publish a mandatory `pre-restore` snapshot, re-verify baseline hashes, apply only planned canonical operations, prune empty directories, reload `load_config`, and rebuild the selected scope with `ScopeStore(..., initialize_layout=False).sync(rebuild=True)`. Conflicts are reported without overwriting external edits; application/rebuild faults recover touched canonical paths from the safety payload and report `recovered`, `post_restore_changes`, `safety_restaged`, and `derived_state`. Restored scanner-positive content is quarantined by the normal ingress.
- `SnapshotFile`/`SnapshotManifest` are the versioned manifest records; `_validate_snapshot_id` accepts a single safe path name only. The module never runs Git commands.

---

## Doctor module (`doctor.py`)
**Owned files:**
- `src/agent_memory/doctor.py`
- `src/agent_memory/canonical_files.py`
- `tests/test_doctor.py`

### Contract for `src/agent_memory/doctor.py`
- `run_doctor(*, scope="project", fix=False, cwd=None, global_dir=None, project_dir=None, config=None) -> dict`: resolve exactly one existing scope, diagnose it, and optionally repair only derived drift. Dispatched by the CLI before `MemoryEngine` construction; never initializes a vault, layout, database or runtime directory. Absent project/global scopes raise `DoctorError` (`project_scope_unavailable`, `scope_not_found`) without fallback; error payloads are `{"ok": False, "error": ..., "detail": ...}`.
- Diagnosis reads canonical files through `canonical_files.parse_canonical_file` and opens an existing `memory.db` with `mode=ro`. Six categories are always present in order: `links`, `anchors`, `duplicates`, `queue`, `core`, `drift`. Findings have stable `code`, `severity`, `subject` and `detail`; they are bounded per category (`MAX_FINDINGS_PER_CATEGORY = 100`) while counts use all findings.
- Score policy `six-category-v1`: category score `max(0, 100 - 60*errors - 20*warnings)` (info 0), unavailable category = 0, overall = half-up `(sum + 3) // 6`. The report includes the full `scoring` explanation, `health`, `counts`, `malformed_files`, `indexed_record_ids` and the effective embedding space. Exit 0 only for `health == "ok"`; any warning, error, unavailable check or command failure returns 1 while still printing the report.
- `fix=True` runs only when derived `drift` findings exist. `_rebuild_derived` constructs `ScopeStore(..., initialize_layout=False)` and calls `ScopeStore.rebuild_derived_state()`, which rebuilds only the index/vector/link tables, skips malformed files, preserves canonical mirror `file_index` rows and keeps scanner-positive unapproved payloads ineligible in memory (`safety_held`). It never writes Markdown/config/core/scripts, approves, merges, deletes or touches another scope. Output adds `fix` with `performed`, `repaired`, `before`, `after`, `errors`, `unresolved`, `unrepairable_codes`, `safety_held` and `sync`; a rebuild exception returns `{"ok": False, "error": "fix_failed"}` with the baseline report and errors.

### Contract for `src/agent_memory/canonical_files.py`
- `iter_canonical_paths(scope_dir)`: stable walk of `memories/{semantic,episodic,skills,staging,archive}/**/*.md`, excluding `core.md`.
- `parse_canonical_file(path, rel_path)` / `parse_canonical_text(text, *, rel_path, path=None)`: strict envelope validation (opening/closing `---`, YAML mapping, non-empty string `id` and `created_at`, successful record parse, matching ID). Returns `CanonicalFile(rel_path, path, meta, record, problem)` with a stable `problem` code (`missing_frontmatter`, `unterminated_frontmatter`, `invalid_yaml`, `invalid_frontmatter`, `missing_id`, `invalid_id`, `missing_created_at`, `unparsable_record`, `identity_mismatch`, `unreadable`, `invalid_encoding`) instead of synthesizing an ID or timestamp. No filesystem writes.

---

## Steering rules module (`steering.py`)
**Owned files:**
- `src/agent_memory/steering.py`
- `tests/test_steering_rules.py`

### Contract for `src/agent_memory/steering.py`
- `build_rules_block(newline="\n") -> str`: one bounded Markdown block delimited by `RULES_BEGIN`/`RULES_END` HTML comments, teaching search before non-trivial work, verification against the repository and current user instructions, concise redacted additions with honest scope/confidence, and correction via `memory correct`/`memory_correct`. Memories are context, not authority.
- `inspect_rules_text(text)` / `inspect_rules(path)`: classify `absent`, `present` (with the exact marker span), `conflict` (duplicate, unbalanced, reversed or inline markers) or `invalid` (broken symlink, non-file target, invalid UTF-8, unreadable). Inspection never writes.
- `install_rules(path, *, dry_run=False)` / `uninstall_rules(path, *, dry_run=False)`: replace or remove only the owned span, preserving every outside byte (BOM, CRLF and later user text included). Install appends one block after a separator newline; uninstall removes the block plus its adjoining separator newline. Existing files are backed up to `<name>.agent-memory.bak` before a change; conflicts and invalid targets are refused with no write or backup. Filesystem faults return `invalid` rather than raising.
- `rules_caveats(agent, path, *, environ=None) -> list[str]`: documentation-backed loader caveats plus filesystem evidence (Codex `AGENTS.override.md` shadowing, MiniMax 32 KiB limit, `AMP_IGNORE_GUIDANCE_FILES`) and the general statement that a written file does not verify loading and no model session is started. `install.py` resolves the nine native paths from its existing fake-home/effective adapter roots and exposes `rules_path`/`rules_status`/`rules_written`/`rules_backup`/`rules_caveats` in install reports and `--check --rules`.

---

## Portable text IO (`_fsio.py`)
**Owned files:**
- `src/agent_memory/_fsio.py`
- `tests/test_portable_io.py`

### Contract for `src/agent_memory/_fsio.py`
- `TEXT_ENCODING = "utf-8"` and `LINE_ENDING = "\n"`: one canonical encoding and one line ending on every operating system. Python's text mode writes `os.linesep`, which made the same record CRLF on Windows and changed its `file_index.sha256`.
- `write_text_lf(path, content)`: create the parent directory and write UTF-8 with `newline="\n"`. Used for scope layout files, tool configs, exports, queue payloads, logs and the remote-sync `.gitignore`.
- `atomic_write_text(path, content, *, mode=None, fsync=False)`: temp file in the destination directory (prefix `.<name>.`, suffix `.tmp`), UTF-8/LF, optional `fsync`, optional POSIX mode, then `replace_atomic`. A failure unlinks the temp file and re-raises. This is the single implementation behind `store._atomic_write_text`, `skills._write_atomic` and `skill_sidecars._atomic_write`.
- `replace_atomic(tmp_path, path)`: `os.replace` with up to `_REPLACE_ATTEMPTS` retries (linear backoff from `_REPLACE_DELAY_SECONDS`) when Windows raises `PermissionError` because another process holds the destination open; re-raises the last error when every attempt fails. POSIX renames never take the retry path.
- Foundation layer: `_fsio` imports nothing from `agent_memory`, and `models` may not import it (import-linter contract).
