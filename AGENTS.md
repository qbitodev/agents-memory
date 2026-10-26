# AGENTS.md — Autonomous Agent Instructions for `agents-memory`

## 1. Project Overview
`agent-memory` is a local-first, human-inspectable, SQLite + Markdown memory system for coding agents (`Claude Code`, `OpenAI Codex`, `Factory Droid`, `Kimi CLI`, `Devin`, `OMP`, `MiniMax Code`, `OpenCode`, `Amp`).
- **Source of Truth**: Plain Markdown files with YAML frontmatter under `.agent-memory/memories/` (`semantic/`, `episodic/`, `skills/`, `staging/`, `archive/`, and `core.md`).
- **Derived Index**: Rebuildable SQLite WAL database (`.agent-memory/memory.db`) providing FTS5 BM25 lexical search, 384-dim cosine vector search, and a 1-hop entity co-occurrence graph fused via Reciprocal Rank Fusion (RRF).

## 2. Environment & Setup Commands
Use the repository's virtual environment (`.venv`) or `uv`:
```bash
# Install editable package + dev quality suite
uv pip install -e ".[dev]"

# Generate pinned lockfile
uv lock

# Regenerate CLI & MCP reference documentation
.venv/bin/python scripts/generate_docs.py

# Regenerate requirements.txt from uv.lock (or --check in CI/local gate)
.venv/bin/python scripts/sync_requirements.py

# Validate AGENTS.md freshness, file sizes, TODO linkage, and DRY checks
.venv/bin/python scripts/validate_docs.py
```

## 3. Quality, Linting, Type-Checking & Test Commands
Run all checks before committing:
```bash
# 1. Lint & formatting check
.venv/bin/ruff check src tests benchmarks examples scripts
.venv/bin/ruff format --check src tests benchmarks examples scripts

# 2. Strict static type checking
.venv/bin/mypy --strict src/agent_memory

# 3. Dead code & unused dependency detection
.venv/bin/vulture src/agent_memory --min-confidence 80
.venv/bin/deptry src

# 4. Full test suite with coverage gate (>=65%) and invariant oracle
.venv/bin/python -m pytest
```

## 4. CLI (`memory`) & MCP Server (`agent-memory`) Surface
- `memory add`, `memory correct`, `memory search`, `memory recall`, `memory forget`, `memory dispute`
  - `search`/`recall` accept `--tier l0|l1|l2` (compact abstract, bounded overview, full
    selected revision); omitting it preserves the legacy text and summary-only JSON.
  - `correct` amends the same ID with canonical revisions or supersedes with a new ID;
    verified/core/reviewed targets become pending amendments for `memory review`.
  - `add --trust` records provenance (`user` or `verified_agent`), which is metadata, not
    authentication. Scanner-positive writes are staged/quarantined for review.
- `memory drill-down <id> --content --start/--end` slices canonical memory content (1-based
  inclusive, redacted); the transcript-turn mode remains available.
- `memory consolidate`, `memory telemetry`, `memory review`, `memory session-start`
- `memory sync`, `memory explain`, `memory graph`, `memory drill-down`, `memory gc`, `memory import-docs`, `memory import-transcripts`, `memory eval`
- `memory snapshot create|list|diff|restore` — immutable, scope-local snapshots of canonical
  memories/skill assets/core plus `config.yaml` presence; excludes derived indexes, runtime
  state, Git metadata and previous snapshots. Preview is read-only; restore validates paths
  and hashes, publishes a mandatory pre-restore safety snapshot, replaces exactly the owned
  canonical set (including deletions), reloads configuration and rebuilds the derived index.
- `memory doctor [--fix]` — read-only six-category diagnosis (links, anchors, duplicates,
  queue, core budget, index/vector/link drift) with stable codes and a documented 0-100
  score; dispatched before engine construction and never initializing a missing vault.
  `--fix` rebuilds only derived drift and reports remaining findings and errors.
- `memory hook`, `memory adapter-config`, `memory evolve-skill`
- `memory install` — wire the MCP server and the `SessionStart` / `Stop` hooks into every
  coding agent found on the machine, using each agent's own config file and dialect
  (idempotent, backs files up first; `--dry-run` previews, `--check` reports status).
  `--rules` optionally adds one managed search/add/correct guidance block to each agent's
  native global instruction file
- `memory uninstall` — remove the MCP server and hooks from agent configs, preserving
  everything else (`--agents`, `--no-hooks`, `--dry-run`, `--rules` for the owned
  instruction block)
- `memory promote <id>` — move a memory between project and global scopes (`--to`, `--copy`)
- `memory remote-sync` — Git-backed multi-machine synchronization for canonical Markdown memories (`--scope`, `--remote`, `--branch`, `--remote-url`, `--init`, `--no-pull`, `--no-push`)
- `memory watch <dir>` — poll agent `.jsonl` transcripts into memory; the universal fallback
  for agents without hook/MCP support (`--once` for cron-style single passes)
- MCP stdio server: `.venv/bin/agent-memory` (or `.venv/bin/agent-memory-mcp`)
- Auto-generated reference: `docs/CLI_AND_MCP_REFERENCE.md`
- Operational runbooks: `docs/RUNBOOKS.md`
- Feature status & next steps: `docs/ROADMAP.md`

## 5. Coding & Naming Conventions
- **Python Version**: Python `>=3.11` with `from __future__ import annotations` in every module.
- **Naming Conventions**:
  - `snake_case` for functions, methods, variables, and module filenames (`src/agent_memory/*.py`).
  - `PascalCase` for classes and dataclasses (`MemoryRecord`, `ScopeStore`, `MemoryEngine`, `FeatureFlags`).
  - `UPPER_SNAKE_CASE` for module-level constants (`SCHEMA_SQL`, `DEFAULT_FIXTURES`).
- **Test Suite Architecture**:
  - Tests in `tests/test_*.py` must remain **flat** (`def test_*` functions only, zero `class Test*` wrappers) and verify state transitions through `tests/invariants.py` (`assert_memory_invariants`).
  - Use `store.count_queries(max_queries=..., max_n_plus_one=...)` to guard against N+1 SQLite query regressions.
- **Technical Debt Markers**: Any `TODO` or `FIXME` comment must link an issue identifier, e.g. `TODO(#12): description`.
- **Dependency Policy**: New third-party releases must satisfy a minimum release age of **3 days** (`minimumReleaseAge: "3 days"` in `renovate.json`) before adoption.
