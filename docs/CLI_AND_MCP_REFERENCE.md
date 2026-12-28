# CLI & MCP Reference (Auto-Generated)

> Generated automatically by `scripts/generate_docs.py` from `agent_memory.cli` and `agent_memory.mcp_server`.

## `memory` CLI Subcommands

Options marked in backticks are the public flags of that subcommand; optional positional
arguments are described in the subcommand help (`memory <command> --help`).

| Subcommand | Description | Options |
| --- | --- | --- |
| `memory adapter-config` | Generate MCP and hook config for an agent | — |
| `memory add` | Explicitly add a memory | `--type`, `--scope`, `--confidence`, `--trust`, `--entity`, `--category`, `--metadata`, `--expires-at`, `--ttl`, `--agent`, `--session-id`, `--allow-duplicate` |
| `memory categories` | List the derived category namespace, optionally scoped to a subtree | `--scope` |
| `memory consolidate` | Run L1 extraction on a session transcript | `--session-id`, `--agent`, `--scope`, `--atoms-json`, `--telemetry-json`, `--open-loops-json`, `--open-loop`, `--schema-only` |
| `memory correct` | Amend a memory in place or supersede it with a new ID | `--mode`, `--scope`, `--summary`, `--body`, `--entity`, `--category`, `--metadata`, `--reason`, `--actor`, `--agent`, `--session-id`, `--trust` |
| `memory dispute` | Challenge a memory and move it to staging | `--id`, `--reason` |
| `memory doctor` | Diagnose canonical and derived vault health without synchronizing | `--scope`, `--fix` |
| `memory drill-down` | Drill down from an L1/L2 memory into raw L0 transcript turns | `--id`, `--context-turns`, `--content`, `--start`, `--end`, `--scope` |
| `memory eval` | Run evaluation benchmark suite | `--fixtures`, `--quality-only` |
| `memory evolve-skill` | Stage or apply a self-healing v+1 skill patch with pitfalls | `--pitfall`, `--steps`, `--auto-approve`, `--scope` |
| `memory explain` | Show provenance and supersession chain for a memory | `--id` |
| `memory export` | Write a redacted JSONL bundle of active memories | `--scope`, `--output` |
| `memory forget` | Delete a memory by ID | `--id`, `--reason` |
| `memory gc` | Run decay archival and transcript rotation | `--days` |
| `memory graph` | Inspect scoped memory-link edges, automatic neighbors and dangling links | `--id`, `--scope`, `--direction`, `--record-recommendations` |
| `memory grep` | Search canonical memory Markdown for a literal or regex pattern | `--scope`, `--regex`, `--ignore-case`, `--context`, `--limit` |
| `memory hook` | Handle adapter lifecycle hook event | `--payload-json`, `--text`, `--async-consolidation` |
| `memory import` | Re-add memories from a JSONL bundle (redacted, scanned, deduplicated) | `--scope` |
| `memory import-docs` | Cold-start import repo README/CONTRIBUTING/AGENTS/ADR docs | `--repo` |
| `memory import-transcripts` | Cold-start import historical coding-agent JSONL session transcripts | `--max-sessions`, `--scope` |
| `memory install` | Install the Agent Memory MCP server and hooks into detected agent configs | `--agents`, `--mcp-command`, `--cli-command`, `--project-dir`, `--no-hooks`, `--include-missing`, `--dry-run`, `--check`, `--rules` |
| `memory promote` | Move a memory between project and global scope | `--id`, `--to`, `--copy` |
| `memory recall` | Recall all memories for an entity | `--limit`, `--tier` |
| `memory remote-sync` | Git-based multi-machine sync for canonical Markdown memories + SQLite rebuild | `--scope`, `--remote`, `--branch`, `--remote-url`, `--init`, `-m/--message`, `--no-pull`, `--no-push` |
| `memory review` | List, approve, or reject pending staging items | `--action`, `--id`, `--core/--promote-to-core`, `--scope` |
| `memory search` | Hybrid retrieval across project and global memories | `--type`, `--scope`, `--limit`, `--as-of`, `--filter`, `--category`, `--min-coverage`, `--include-archived`, `--tier` |
| `memory session-start` | Generate stratified session-start memory bundle | `--file`, `--task`, `--budget` |
| `memory snapshot` | Create, list, diff and safely restore scoped canonical snapshots | — |
| `memory snapshot create` | Publish an immutable canonical snapshot | `--scope`, `--reason` |
| `memory snapshot diff` | Compare a snapshot with current state or another snapshot (read-only) | `--against`, `--scope` |
| `memory snapshot list` | List published snapshots (read-only) | `--scope` |
| `memory snapshot restore` | Preview or apply a snapshot restore with a mandatory safety backup | `--scope`, `--preview/--dry-run`, `--reason` |
| `memory stats` | Counts, lifecycle health and recall telemetry | `--scope`, `--stale-days` |
| `memory sync` | Reconcile markdown files with SQLite index | `--rebuild` |
| `memory telemetry` | Record recall outcome telemetry (used, ignored, harmful) | `--session-id`, `--scope`, `--used`, `--ignored`, `--harmful`, `--telemetry-json` |
| `memory uninstall` | Remove Agent Memory MCP server and hooks from agent configs | `--agents`, `--no-hooks`, `--include-missing`, `--dry-run`, `--rules` |
| `memory watch` | Poll agent transcript files into memory (universal fallback for agents without hooks) | `--interval`, `--once`, `--session-timeout`, `--state-file` |

## `agent-memory` MCP Tools

Parameters marked with `*` are required. Both `agent-memory` and `agent-memory-mcp`
start the same stdio server.

| Tool Name | Summary | Parameters |
| --- | --- | --- |
| `memory_add` | Explicitly store a memory record. An active memory with identical content (whitespace/case-insensitive) in the same scope and type is reused and returned with ``duplicate: true`` unless ``allow_duplicate`` is set (user-stated indexes as verified; agent-inferred indexes as provisional or stages skills). ``trust`` (user or verified_agent) is a provenance claim, not authentication, and never bypasses poisoning scanning: scanner-positive payloads are returned with status ``staged``. | `agent`, `allow_duplicate`, `categories`, `confidence`, `content`*, `entities`, `expires_at`, `metadata`, `scope`, `session_id`, `trust`, `ttl_policy`, `type` |
| `memory_categories` | List the category tree (optionally the subtree under ``prefix``) with direct and subtree record counts. Read-only. | `prefix`, `scope` |
| `memory_consolidate` | Dual-mode L1 session consolidation. Call with no atoms to receive the extraction schema/prompt, or pass extracted atoms + telemetry to ingest them. | `agent`, `atoms`, `atoms_json`, `open_loops`, `scope`, `session_id`, `telemetry` |
| `memory_correct` | Correct an existing memory by exact ID or uniquely resolving query. ``amend`` keeps the ID and appends canonical history; ``supersede`` creates a new ID and retires the predecessor only when the replacement is accepted. Ambiguous queries, cross-scope ID collisions and missing explicit project scopes fail without mutation. Verified/core/suspicious changes become pending proposals for ``memory_review``. ``trust`` never upgrades the target's provenance. | `actor`, `agent`, `body`, `categories`, `content`, `entities`, `metadata`, `mode`, `reason`, `scope`, `session_id`, `summary`, `target`*, `trust` |
| `memory_dispute` | Challenge an inaccurate or harmful memory -> demotes it immediately to staging for human review. | `id`*, `reason`* |
| `memory_edit` | Patch an existing memory record: summary, body, entities, categories and/or metadata. | `actor`, `agent`, `body`, `categories`, `entities`, `metadata`, `reason`, `scope`, `session_id`, `summary`, `target`*, `trust` |
| `memory_explain` | Explain one memory: provenance, security findings, supersession chain, recall counts, heat, staleness and the source transcript turn. For a quarantined record the summary and transcript excerpts are withheld so a poisoned payload never reaches the agent context. | `id`* |
| `memory_export` | Return a redacted JSONL bundle (header line + one memory per line) of eligible memories. | `scope` |
| `memory_forget` | Delete a memory record by ID from both the markdown store and SQLite index, appending a content-free erasure receipt to receipts/erasures.jsonl. | `id`*, `reason` |
| `memory_graph` | Inspect derived memory-link edges (read-only): with ``id``, that record's scoped edges in ``direction`` plus automatic neighbors and dangling authored links; without it, a scope-wide summary. | `direction`, `id`, `scope` |
| `memory_grep` | Search canonical memory Markdown for a literal (or regex) pattern. | `context`, `ignore_case`, `limit`, `pattern`*, `regex`, `scope` |
| `memory_import` | Re-add memories from a JSONL bundle produced by ``memory_export``. Every entry goes through the normal add path (redaction, ingress scanning, exact-duplicate collapse) with ``untrusted`` provenance; ``scope`` overrides each entry's scope. | `bundle`*, `scope` |
| `memory_promote` | Move or copy a memory record between project and global scopes. | `copy`, `id`*, `to_scope` |
| `memory_recall` | Retrieve active memories for an entity, or explicitly slice one memory's content, or drill into raw L0 transcript turns. | `context_turns`, `drill_down_id`, `end_line`, `entity`, `limit`, `memory_content`, `scope`, `start_line`, `tier` |
| `memory_review` | List, approve, or reject pending candidate memories in staging/ or pending same-ID amendment proposals. | `action`, `id`, `promote_to_core`, `scope` |
| `memory_search` | Hybrid search across project and global agent memories (FTS5 + local vectors + entity graph). ``category`` scopes the search to one category subtree (``auth`` covers ``auth/oauth``) and is resolved before ranking; an unknown path matches nothing. ``min_coverage`` (0-1) abstains from results covering less than that fraction of the query's terms. | `as_of`, `category`, `filters`, `include_archived`, `limit`, `min_coverage`, `query`*, `scope`, `tier`, `type` |
| `memory_search_replace` | Find and replace a literal pattern inside the body of one memory record. | `actor`, `agent`, `reason`, `replace_text`*, `scope`, `search_pattern`*, `session_id`, `target`*, `trust` |
| `memory_stats` | Read-only vault statistics per scope: counts by type/level/status/top-level category, expired/stale/staged health counts, near_duplicates (active pairs at the L2 merge Jaccard threshold), and recall telemetry (used/ignored/harmful, used_rate). | `scope`, `stale_days` |
