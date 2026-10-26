# CLI & MCP Reference (Auto-Generated)

> Generated automatically by `scripts/generate_docs.py` from `agent_memory.cli` and `agent_memory.mcp_server`.

## `memory` CLI Subcommands

| Subcommand | Description |
| --- | --- |
| `memory adapter-config` | usage: memory adapter-config [-h] |
| `memory add` | usage: memory add [-h] [--type {semantic,episodic,procedural}] |
| `memory consolidate` | usage: memory consolidate [-h] [--session-id SESSION_ID] [--agent AGENT] |
| `memory correct` | usage: memory correct [-h] [--mode {amend,supersede}] |
| `memory dispute` | usage: memory dispute [-h] [--id FLAG_ID] [--reason FLAG_REASON] [id] [reason] |
| `memory doctor` | usage: memory doctor [-h] [--scope {project,global}] [--fix] |
| `memory drill-down` | usage: memory drill-down [-h] [--id FLAG_ID] [--context-turns CONTEXT_TURNS] |
| `memory eval` | usage: memory eval [-h] [--fixtures FIXTURES] |
| `memory evolve-skill` | usage: memory evolve-skill [-h] [--pitfall PITFALL] [--steps STEPS] |
| `memory explain` | usage: memory explain [-h] [--id FLAG_ID] [id] |
| `memory forget` | usage: memory forget [-h] [--id FLAG_ID] [id] |
| `memory gc` | usage: memory gc [-h] [--days DAYS] |
| `memory graph` | usage: memory graph [-h] [--id FLAG_ID] [--scope {project,global,all}] |
| `memory hook` | usage: memory hook [-h] [--payload-json PAYLOAD_JSON] [--text] |
| `memory import-docs` | usage: memory import-docs [-h] [--repo REPO] |
| `memory import-transcripts` | usage: memory import-transcripts [-h] [--max-sessions MAX_SESSIONS] |
| `memory install` | usage: memory install [-h] [--agents AGENTS] [--mcp-command MCP_COMMAND] |
| `memory promote` | usage: memory promote [-h] [--id FLAG_ID] [--to {project,global}] [--copy] |
| `memory recall` | usage: memory recall [-h] [--limit LIMIT] [--tier {l0,l1,l2}] entity |
| `memory remote-sync` | usage: memory remote-sync [-h] [--scope {project,global}] [--remote REMOTE] |
| `memory review` | usage: memory review [-h] [--action {list,approve,reject}] [--id FLAG_ID] |
| `memory search` | usage: memory search [-h] [--type {semantic,episodic,procedural}] |
| `memory session-start` | usage: memory session-start [-h] [--file FILES] [--task TASK] |
| `memory snapshot` | usage: memory snapshot [-h] {create,list,diff,restore} ... |
| `memory sync` | usage: memory sync [-h] [--rebuild] |
| `memory telemetry` | usage: memory telemetry [-h] [--session-id SESSION_ID] |
| `memory uninstall` | usage: memory uninstall [-h] [--agents AGENTS] [--no-hooks] |
| `memory watch` | usage: memory watch [-h] [--interval INTERVAL] [--once] |

## `agent-memory` MCP Tools

| Tool Name | Summary |
| --- | --- |
| `memory_add` | Explicitly store a memory record (user-stated indexes as verified; agent-inferred indexes as provisional or stages skills). ``trust`` (user or verified_agent) is a provenance claim, not authentication, and never bypasses poisoning scanning: scanner-positive payloads are returned with status ``staged``. |
| `memory_consolidate` | Dual-mode L1 session consolidation. Call with no atoms to receive the extraction schema/prompt, or pass extracted atoms + telemetry to ingest them. |
| `memory_correct` | Correct an existing memory by exact ID or uniquely resolving query. ``amend`` keeps the ID and appends canonical history; ``supersede`` creates a new ID and retires the predecessor only when the replacement is accepted. Ambiguous queries, cross-scope ID collisions and missing explicit project scopes fail without mutation. Verified/core/suspicious changes become pending proposals for ``memory_review``. ``trust`` never upgrades the target's provenance. |
| `memory_dispute` | Challenge an inaccurate or harmful memory -> demotes it immediately to staging for human review. |
| `memory_forget` | Delete a memory record by ID from both the markdown store and SQLite index. |
| `memory_promote` | Move or copy a memory record between project and global scopes. |
| `memory_recall` | Retrieve active memories for an entity, or explicitly slice one memory's content, or drill into raw L0 transcript turns. |
| `memory_review` | List, approve, or reject pending candidate memories in staging/ or pending same-ID amendment proposals. |
| `memory_search` | Hybrid search across project and global agent memories (FTS5 + local vectors + entity graph). |
