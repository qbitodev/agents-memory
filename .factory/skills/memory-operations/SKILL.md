---
name: memory-operations
description: Store, search, correct, review, snapshot and evaluate agent memories in this repo with the memory CLI and MCP tools. Use when reading or writing project/global memory, consolidating sessions, handling human review gates, or checking vault health.
---

# Memory Operations

Canonical memory lives as Markdown with YAML frontmatter under
`.agent-memory/memories/` (project scope) and `~/.agent-memory/` (global scope).
The SQLite index (`memory.db`) is derived and rebuildable — never edit it by
hand; run `memory sync --rebuild` if it drifts. Every operation below exists as
a `memory` CLI subcommand and as an equivalent `memory_*` MCP tool.

## Scopes

- `project` → `<repo>/.agent-memory/` (committable via git; default write target).
- `global` → `~/.agent-memory/` (personal, cross-project).
- Write commands take `--scope {project,global}`; read commands default to
  `all` and cover both. A missing project vault reports
  `project_scope_unavailable` — it is never silently substituted with global.

## Storing memories

```bash
memory add "Always run .venv/bin/pytest" --type semantic --scope project
memory add "Fixed EADDRINUSE by freeing port 8080" --type episodic --entity path:src/server.py
memory add "Deploys need a change ticket" --category deploy/policy --metadata '{"team":"core"}' --ttl 90d
```

- `--type {semantic,episodic,procedural}`; `--confidence {user-stated,agent-inferred,verified}`
  (user-stated indexes as `verified`, agent-inferred as `provisional`);
  `--trust {user,verified_agent}` is provenance metadata, not authentication.
- `--entity` and `--category` are repeatable; a `/` in a category makes it a
  path (`auth/oauth` also registers the `auth` ancestor). `--metadata` must be
  a JSON object.
- Expiry: `--expires-at <ISO>` or `--ttl {session,30d,90d,permanent,Nd}`; an
  elapsed expiry makes the record ineligible and `memory gc` archives it.
- `--agent` and `--session-id` are recorded in the record's provenance.
- MCP equivalent: `memory_add(content, type, scope, confidence, trust, entities,
  categories, metadata, expires_at, ttl_policy, session_id, agent)`.

## Searching

```bash
memory search "database migrations" --limit 8
memory search "auth" --type semantic --scope project --tier l2
memory search "auth" --category auth --filter '{"status":"verified"}'
memory recall "path:src/auth/jwt.py" --limit 20    # entity + 1-hop neighbours
memory grep "pnpm dlx" --ignore-case --context 2   # literal scan of the .md files
```

- `--filter` accepts a JSON object or a bare `key=value` string, is repeatable
  (flags are AND-ed) and narrows after ranking. Combinators: `and`/`or`/`not`;
  operators: `eq`, `ne`, `in`, `contains`, `gte`, `regex`, `startswith`, ...
  Dotted paths reach metadata (`{"metadata.env":"prod"}`).
- `--category` is a namespace scope, not a filter: `auth` covers `auth/oauth`;
  an unknown path scopes to nothing (a typo narrows, never widens).
- `--tier {l0,l1,l2}` controls disclosure size only, never eligibility.
- `--as-of <ISO>` reads historical state; pair with `--include-archived`.
- The global `--json` flag goes before the subcommand: `memory --json search "auth"`.

## Consolidating a session

```bash
memory consolidate --schema-only                 # fetch the extraction prompt/schema
memory consolidate --session-id ses_8f3a --agent droid \
  --atoms-json '[{"type":"semantic","summary":"...","confidence":"agent-inferred"}]' \
  --telemetry-json '[{"memory_id":"mem_...","label":"used"}]' \
  --open-loop "Add rate limiting to auth API"
```

Tier 1 is agent-driven: the calling agent distills at most 10 atoms plus
telemetry from its warm context and submits them. Record recall outcomes with
`memory telemetry --session-id ses_8f3a --used mem_... --ignored mem_...`.
The `stop` hook variant `memory hook stop --async-consolidation` queues the
session durably and returns immediately.

## Correcting memories

```bash
memory correct mem_01J8Z... "Use canary deploys" --reason "new rollout policy"
memory correct "pytest guidance" --mode supersede "Run pytest from the venv"
memory dispute mem_01J8Z... "Migrated from pnpm to bun"
memory explain mem_01J8Z...    # provenance + supersession chain
memory forget mem_01J8Z...     # delete from Markdown and the index
```

- `--mode amend` (default) keeps the ID and appends canonical revision history;
  `--mode supersede` creates a new ID and retires the predecessor only when the
  replacement is accepted.
- The target is an exact ID or a query matching exactly one active memory —
  never a ranked guess. Ambiguity fails without mutation.
- Clean provisional targets amend immediately; `verified`, core-backed or
  scanner-positive changes become pending proposals for `memory review`.
- MCP: `memory_correct`, `memory_edit` and `memory_search_replace` share the
  same gates.

## Review and human-gated promotion

```bash
memory review list
memory review approve mem_01J8Z... --core   # approve AND append a bullet to core.md
memory review reject mem_01J8Z...
```

Staging holds L3 promotions, new skills, disputes, contradictions and pending
amendments. Nothing overwrites `core.md` or a `verified` memory without this
approval step. `core.md` is capped at 20 lines per scope — promote only
durable, constitutional facts there.

## Health, snapshots and maintenance

```bash
memory doctor                 # read-only six-category diagnosis
memory doctor --fix           # rebuilds derived index only; never edits canonical content
memory snapshot create --reason "before refactor"
memory snapshot diff <snapshot-id>
memory snapshot restore <snapshot-id> --preview   # always preview first
memory sync --rebuild         # force full index rebuild from Markdown
memory gc --days 90           # decay archival + transcript rotation
```

`memory doctor` reports `links`, `anchors`, `duplicates`, `queue`, `core` and
`drift`; `--fix` repairs derived drift only — it never deletes, approves,
merges or rewrites memories. Snapshot restore publishes a mandatory safety
backup before applying; `--preview`/`--dry-run` is read-only.

## Redaction cautions

- Never store secrets (API keys, bearer tokens, PEM blocks, passwords) in
  memory content, entities, categories or metadata — not even "temporarily".
- `redact_secrets` runs automatically on transcripts, memory content, nested
  skill triggers, provenance and working state; matches become `[REDACTED]`.
  Redaction is a safety net, not permission to store secrets.
- The dependency-free ingress scanner quarantines prompt-injection,
  exfiltration or destructive-command payloads to `staging/` instead of
  indexing them; `memory add` then reports `quarantined` with finding codes.
  A clean scan is not proof of safety.
- Project scopes are physically separate SQLite databases. Move a memory to
  global only when it is genuinely general (`memory promote <id> --to global`).

## Evaluation

`memory eval` runs the retrieval benchmark suite. Targets: recall@5 semantic
≥ 0.85, recall@5 episodic ≥ 0.70, precision@5 ≥ 0.70, warm p95 < 150 ms. The
quality gate runs it against disposable scopes via the
`AGENT_MEMORY_PROJECT_DIR` / `AGENT_MEMORY_GLOBAL_DIR` environment variables,
so it never touches the live vault.
