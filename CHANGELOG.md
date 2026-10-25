# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning follows
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- MIT `LICENSE`, `CONTRIBUTING.md`, `SECURITY.md`, and this changelog.
- `scripts/check_all.sh` — single-command local quality gate (lint, types,
  dead code, deps, docs, tests, eval).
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
- `memory promote <id>` — move a memory between project and global scopes,
  keeping its id and provenance (`--to`, `--copy`).
- `validate_docs.py` now guards `requirements.txt` against lockfile drift:
  every `name==version` pin must exist in `uv.lock`, and every pyproject
  runtime dependency must be pinned.
- Eval fixture pack grew from 27 to 40 cases (paraphrase coverage for
  under-tested records); 51 fixtures run per benchmark, matching the
  plan.md ~50-query target.

### Fixed
- Query intent classification gave episodic temporal markers ("last session")
  a half-point edge over bare action verbs ("deploy"), restoring episodic
  Recall@5 to 1.0 on the default suite (was 0.75, at the gate threshold).
- `requirements.txt` no longer pins an absolute machine-local path.
- `docs/RUNBOOKS.md` `memory gc` invocation corrected to `--days`.
- `docs/ARCHITECTURE.md` and `AGENTS.md` command lists synced with the actual
  23-subcommand CLI.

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
