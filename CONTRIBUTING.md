# Contributing

Thanks for your interest in `agent-memory`. This document covers the development workflow. For architecture and module ownership, see [AGENTS.md](AGENTS.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Development setup

```bash
# Editable install + dev quality suite (uv preferred)
uv pip install -e ".[dev]"

# or with pip
pip install -r requirements.txt
pip install -e ".[dev]"

# Optional vector search extras
uv pip install -e ".[vectors]"
```

## Quality gates

One command runs the whole pipeline locally, and `.github/workflows/quality-gate.yml` runs the same command on push and pull request (the local gate stays the source of truth; every CI step is a step that already runs on a laptop):

```bash
# POSIX (Linux / macOS / WSL)
./scripts/check_all.sh

# Windows PowerShell
pwsh ./scripts/check_all.ps1
```

It executes, in order: `ruff check`, `ruff format --check`, `mypy --strict`, `lint-imports` (architecture contracts), `vulture`, `deptry`, `check_feature_flags.py` (dead flag census), `security_review.py` (fails on HIGH findings), `validate_docs.py`, `sync_requirements.py --check`, `generate_docs.py --check`, the full `pytest` suite (coverage gate ≥65%), and `memory eval` (exits non-zero if retrieval targets regress).

Install the same gates as git hooks:

```bash
.venv/bin/pre-commit install
```

The hooks include ruff, mypy strict, import-linter contracts, vulture, deptry, the feature-flag census, the security review (HIGH findings fail), AGENTS.md/doc validation and generated-doc checks.

`lint-imports`, `scripts/check_feature_flags.py` and `scripts/security_review.py` run on every commit, even without matching staged files. They also run in both quality-gate scripts. Broken import contracts, dead flags or HIGH security findings stop the gate; fix the reported findings before committing.

Before committing, also regenerate reference docs or `requirements.txt` if the CLI/MCP surface or `uv.lock` changed:

```bash
.venv/bin/python scripts/generate_docs.py
.venv/bin/python scripts/sync_requirements.py
```

## Code conventions

- Python ≥ 3.11, `from __future__ import annotations` in every module, `mypy --strict` clean.
- `snake_case` functions/variables/modules, `PascalCase` classes, `UPPER_SNAKE_CASE` constants.
- Tests in `tests/test_*.py` stay **flat** (`def test_*` only, no `class Test*` wrappers) and assert state through `tests/invariants.py` (`assert_memory_invariants`).
- Guard N+1 SQLite regressions with `store.count_queries(max_queries=..., max_n_plus_one=...)`.
- Any `TODO`/`FIXME` must link an issue: `TODO(#123): description`.
- New third-party releases must be ≥ 3 days old (`renovate.json` `minimumReleaseAge`).

## Commits & PRs

- Conventional commit messages: `feat:`, `fix:`, `refactor:`, `docs:`, `test:`.
- Keep PRs focused; update `docs/` and `docs/CLI_AND_MCP_REFERENCE.md` (generated) when the surface changes.
- Every change must pass `./scripts/check_all.sh` before merge.

## Reporting issues

Use the GitHub issue templates (bug report / feature request). For security reports, see [SECURITY.md](SECURITY.md).
