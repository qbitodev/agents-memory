# Repository Guidelines

## Project Overview

`agent-memory` is a local-first, human-inspectable memory system for coding agents (Claude Code, Codex, OMP, etc.). Markdown files are the canonical source of truth; a rebuildable SQLite (FTS5 + sqlite-vec + entity graph) index provides hybrid search. Cross-session recall, consolidation, correction, skill evolution, and multi-agent install/uninstall are exposed via CLI (`memory`) and MCP stdio server.

## Architecture & Data Flow

- **Source of truth**: Markdown with YAML frontmatter under `.agent-memory/memories/` (`semantic/`, `episodic/`, `skills/`, `staging/`, `archive/`, `core.md`).
- **Derived index**: `.agent-memory/memory.db` (SQLite WAL) — `memories`, `memories_fts` (FTS5), `file_index`, `entity_graph`, `vector_embeddings`, `memory_links`, `memory_categories`, `recall_events`.
- **Sync**: `ScopeStore.sync()` compares `(rel_path, mtime_ns, sha256)` against `file_index`, re-indexes changed/added, removes deleted, reconciles skill sidecars, retracts ineligible core bullets, rebuilds derived links.
- **Embeddings**: `EmbeddingProvider` (fastembed if installed, else deterministic hash embedding, dim=384). Vectors persist with a frozen `EmbeddingSpace` identity; mismatched spaces are never compared.
- **Retrieval**: `hybrid_search` runs FTS + entity recall + vector + one link-hop expansion, then RRF fusion with project-scope boost, then deterministic rerank, then optional composable filters (`filters.py`). Filters archived/staged/superseded/expired, plus records an active successor invalidated on current reads. A `category` scope resolves before ranking and before link seeds, from the derived `memory_categories` table (`categories.py`, `category_index.py`).
- **Literal grep**: `grep_surface.py` searches canonical Markdown directly (no index, no ranking) for `memory grep` / `memory_grep`.
- **Consolidation**: L0 transcript capture → L1 MCP extraction → L2/L3 ingestion gates; ingress scan quarantines suspicious atoms; lazy merge at cosine≥0.88 / jaccard≥0.75. The Stop hook can queue a session to a durable `queue/` directory and return immediately (`--async-consolidation`), drained by a detached worker.
- **Corrections**: same-ID amendments with pending proposals, supersession with predecessor closure, managed content changes, reentrant `scope_mutation` lock. Self-edit MCP tools (`memory_edit`, `memory_search_replace`) reuse the same gates.
- **Engine facade**: `MemoryEngine` (engine.py) coordinates global + optional project `ScopeStore` instances and the shared embedding provider.

## Key Directories

- `src/agent_memory/` — package source (Python 3.11+).
- `tests/` — flat pytest functions + `invariants.py` oracle (7 laws).
- `scripts/` — quality gate, docs gen, release, requirements sync, validation.
- `docs/` — ARCHITECTURE.md, ROADMAP.md, ADAPTERS.md, CLI_AND_MCP_REFERENCE.md, RUNBOOKS.md, MEMORY_PROJECT_COMPARISON.md, PLATFORMS.md (OS matrix, per-platform code paths, known limits).
- `examples/` — demo workflow + hook scripts.
- `benchmarks/` — eval harness + fixtures + `results/` (measured comparison reports).
- `conformance/` — development-only cross-project suite (behavioural contract, retrieval benchmark, peer adapters). Not shipped in the wheel; never changes engine behaviour.
- `.github/` — CODEOWNERS, PR/issue templates, and `workflows/quality-gate.yml` (CI mirrors the local gate; the local gate stays the source of truth). CI runs on the self-hosted AgentSmith runner fleet on rivendell — use `runs-on: [self-hosted, Linux, X64, ci]`, never `ubuntu-latest`, and pin `uv sync --python 3.x` because the host's system interpreter is newer than the supported range.

## Development Commands

```bash
# Install editable + dev deps
uv pip install -e ".[dev]"

# Quality gate (all)
./scripts/check_all.sh   # or pwsh ./scripts/check_all.ps1 on Windows

# Individual checks
.venv/bin/ruff check src tests benchmarks examples scripts
.venv/bin/ruff format --check src tests benchmarks examples scripts
.venv/bin/mypy --strict src/agent_memory
.venv/bin/lint-imports                                   # architecture contracts
.venv/bin/vulture src/agent_memory --min-confidence 80
.venv/bin/deptry src
.venv/bin/python scripts/check_feature_flags.py          # no dead feature flags
.venv/bin/python scripts/security_review.py              # no HIGH security findings
.venv/bin/python scripts/validate_docs.py
.venv/bin/python scripts/sync_requirements.py --check
.venv/bin/python scripts/generate_docs.py --check

# Tests
.venv/bin/python -m pytest

# Docs/regenerate
.venv/bin/python scripts/generate_docs.py
.venv/bin/python scripts/sync_requirements.py

# Publish the public release mirror (dry run unless --push is given)
scripts/publish_public.sh            # clone, rewrite, scan, doc checks; nothing pushed
scripts/publish_public.sh --push     # same, then force-push master and tags to PUBLIC_REMOTE
```

`scripts/publish_public.sh` is the only place that knows how the private
checkout differs from the public mirror: it rewrites author identities and
personal paths, drops `.agent-memory/`, `plan.md`, itself and the self-hosted
`quality-gate.yml`, scans the result for the removed identifiers, and refuses
to run on a dirty checkout. The public copy's CI is GitHub-hosted only
(`platforms.yml`); the self-hosted gate stays on the private repo.

The import-linter contracts, feature-flag census and security review run in both
quality-gate scripts and on every commit via pre-commit, even without matching
staged files. They reject broken architecture contracts, dead flags and HIGH
security findings respectively.

## Code Conventions & Common Patterns

- Python ≥3.11; `from __future__ import annotations` in every module.
- Portability: every text write goes through `src/agent_memory/_fsio.py` (UTF-8, LF, atomic
  replace with a Windows retry) — never bare `Path.write_text`, which writes `os.linesep` and
  makes the canonical bytes differ per OS. Indexed paths stay POSIX-relative. New file names
  must be legal on Windows (no reserved device names, no `<>:"|?*`).
- `snake_case` functions/vars/modules; `PascalCase` classes/dataclasses; `UPPER_SNAKE_CASE` constants.
- Dataclasses for models (`MemoryRecord`, `SearchResult`, `SessionWorkingState`) with `from_markdown`/`to_markdown` round-trips; Literal type aliases for enums.
- Markdown is source of truth, SQLite is derived; atomic writes via `tempfile` + `os.replace`.
- Secret redaction (`redact_secrets`) before storage; ingress scanning quarantines suspicious atoms.
- Scope mutation lock: reentrant cooperative lock at `<scope>/working/.mutation.lock`.
- Dependency injection: shared embedding provider across stores; `active_stores()` / `target_store()` scope abstraction.
- TYPE_CHECKING imports to avoid cycles; strict mypy on `src/agent_memory`.
- Disclosure tiers (`l0`/`l1`/`l2`) are separate from distillation levels (`L0`–`L3`).
- TODO/FIXME must link an issue id, e.g. `TODO(#12): ...`.

## Important Files

- `src/agent_memory/__init__.py` — version only (`__version__ = "0.4.0"`).
- `src/agent_memory/engine.py` — `MemoryEngine` facade.
- `src/agent_memory/store.py` — `ScopeStore` persistence/sync/search.
- `src/agent_memory/models.py` — core dataclasses.
- `src/agent_memory/config.py` — config resolution, scope layout.
- `src/agent_memory/cli.py` — `memory` CLI (`main`).
- `src/agent_memory/mcp_server.py` — MCP stdio server.
- `src/agent_memory/retrieval.py`, `embedding_index.py`, `embeddings.py` — search.
- `src/agent_memory/_session_start.py` — session-start candidate ranking and snapshot-bound hydration.
- `src/agent_memory/categories.py`, `category_index.py` — category namespace (pure path rules + derived table).
- `src/agent_memory/grep_surface.py` — literal search over canonical Markdown.
- `src/agent_memory/consolidate.py`, `corrections.py`, `correction_surface.py` — lifecycle.
- `src/agent_memory/INTERFACES.md` — module interface contract.
- `docs/ARCHITECTURE.md` — authoritative behavior spec.
- `scripts/quality_metrics.py` — code-quality metrics reporter (writes `benchmarks/results/quality-metrics.md` + JSONL history).
- `scripts/security_review.py` — automated security review report generator (Markdown/JSON, fails on HIGH findings).
- `scripts/check_feature_flags.py` — dead feature-flag census (fails on flags referenced nowhere).
- `scripts/error_insights.py` — groups the JSONL error log into runbook-linked, issue-ready insights.
- `.factory/skills/` — Claude-standard skill packages (memory-operations, quality-gate, release-checklist).

## Runtime/Tooling Preferences

- Runtime: Python 3.11–3.13 (devcontainer uses 3.12).
- Package manager: `uv` (lockfile `uv.lock`); requirements synced via `scripts/sync_requirements.py`.
- Optional extras: `vectors` (sqlite-vec, fastembed); `dev` (pytest, ruff, mypy, vulture, deptry, pre-commit).
- Entry points: `memory` → `agent_memory.cli:main`; `agent-memory` / `agent-memory-mcp` → `agent_memory.mcp_server:main`.
- Env overrides: `AGENT_MEMORY_CWD`, `AGENT_MEMORY_PROJECT_DIR`, `AGENT_MEMORY_GLOBAL_DIR`, `AGENT_MEMORY_FLAGS`, `AGENT_MEMORY_LOG_LEVEL`.
- No Git commands in snapshots/doctor paths.

## Testing & QA

- Framework: pytest ≥8, `pythonpath = ["src", "."]`, `testpaths = ["tests"]`.
- Tests MUST be flat `def test_*` functions only — no `class Test*` wrappers.
- Invariant oracle: `tests/invariants.py` (`assert_memory_invariants`, `collect_violations`) — 7 laws covering Markdown↔SQLite bijection, index parity, zero secret leakage, provenance/L3 uniqueness, retrieval/budget, nonrecursive revision history, derived-link integrity.
- Coverage gate: `--cov=agent_memory --cov-fail-under=65` (branch=false).
- Stateful property-style invariant checks across many modules; use `store.count_queries(max_queries=..., max_n_plus_one=...)` to guard N+1 regressions.
- Benchmarks: `benchmarks/run_benchmark.py` runs eval harness vs Section 15 scorecard targets (recall@5, precision@5, p95 latency 75ms); requires FTS5.
- Cross-project comparison: `.venv/bin/python -m conformance --adapter agent-memory` runs the shared behavioural contract and the shared retrieval benchmark against this engine; `--all` additionally runs the peer adapters that have an interpreter (`--peer-python NAME=PATH`) or a binary (`--xerj-binary PATH`). Exit codes: 0 = executed and clean, 1 = executed failures, 2 = invalid request / nothing executable.
- Examples: `examples/demo_workflow.py` (`run_demo(tmp_root=...)`) exercises 6 staged operations in an isolated temp workspace with no network.
