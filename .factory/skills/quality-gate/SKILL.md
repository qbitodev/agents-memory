---
name: quality-gate
description: Run and interpret the local quality gate (scripts/check_all.sh) and its individual checks — ruff, mypy --strict, vulture, deptry, validate_docs, sync_requirements, generate_docs, pytest with the 65% coverage gate and memory eval — plus how to fix common failures.
---

# Quality Gate

There is no CI by design; the full pipeline runs locally with one command:

```bash
./scripts/check_all.sh              # POSIX (Linux/macOS/WSL)
pwsh ./scripts/check_all.ps1        # Windows
```

The gate runs these steps in order and fails fast on the first error:
`ruff check` → `ruff format --check` → `mypy --strict` → `vulture` → `deptry`
→ `validate_docs.py` → `sync_requirements.py --check` → `release.py --check`
→ `generate_docs.py --check` → `pytest` (coverage ≥ 65%) → `memory eval`.
It also enforces a 600-second total budget and prints per-step timings.

## Individual checks

Run any step alone with the project venv:

```bash
.venv/bin/ruff check src tests benchmarks examples scripts conformance
.venv/bin/ruff format --check src tests benchmarks examples scripts conformance
.venv/bin/mypy --strict src/agent_memory
.venv/bin/vulture src/agent_memory --min-confidence 80
.venv/bin/deptry src
.venv/bin/python scripts/validate_docs.py
.venv/bin/python scripts/sync_requirements.py --check
.venv/bin/python scripts/release.py --check
.venv/bin/python scripts/generate_docs.py --check
.venv/bin/python -m pytest
.venv/bin/memory eval
```

## Interpreting and fixing failures

**ruff check / format.** Line length is 100, target py311; `E501`, `C901`,
`N802`, `N803` and `N806` are ignored; import order (`I`), pyupgrade (`UP`),
bugbear (`B`), naming (`N`) and TODO/FIXME linkage (`FIX`/`TD`) are enforced.
Fix with `.venv/bin/ruff check --fix <paths>` and
`.venv/bin/ruff format <paths>`. `FIX` failures mean a bare TODO/FIXME
comment; link an issue instead (`TODO(#12): ...`).

**mypy --strict.** Only `src/agent_memory` is checked, strictly. Annotate
public functions fully; use `from __future__ import annotations` (required in
every module). Optional extras (`sqlite_vec`, `fastembed`) have
`ignore_missing_imports` overrides — do not add inline ignores for them.

**vulture (min-confidence 80).** Dead-code detector over `src/agent_memory`.
If a flagged name is genuinely required by an external contract (console
script, MCP tool, plugin hook), suppress narrowly with a `# noqa` style
allowlist comment or rename it; do not weaken the whole check.

**deptry.** Scans `src` only. `DEP002` "missing dependency" findings for dev
tools and optional extras (`pytest`, `ruff`, `mypy`, `sqlite-vec`,
`fastembed`, ...) are pre-ignored in `pyproject.toml`. A new third-party
import in `src` needs a matching entry in `[project.dependencies]`, and the
import must be optional-guarded if it belongs to an extra.

**validate_docs.py.** Four checks: (1) every `memory <subcommand>` in the CLI
parser appears in AGENTS.md or README.md; (2) repo paths referenced in
AGENTS.md exist; (3) no `.py` file exceeds 2500 lines / 250 KB and no
unlinked `TODO`/`FIXME`; (4) no duplicate 12-line code block across
`src/agent_memory/*.py`; plus `requirements.txt` pins must exist in
`uv.lock`. After adding a subcommand, update AGENTS.md or README.md; after
changing dependencies, run `.venv/bin/python scripts/sync_requirements.py`.

**sync_requirements.py --check.** Fails when `requirements.txt` (the frozen
export for pip users) drifted from `uv.lock`. Regenerate with
`.venv/bin/python scripts/sync_requirements.py` — never hand-edit pins.

**release.py --check.** Fails when the version in `pyproject.toml`,
`src/agent_memory/__init__.py`, `cli.py --version`, `uv.lock`, the installed
distribution metadata or the `CHANGELOG.md` section disagree. Fix by bumping
all of them together (see the release-checklist skill) or reinstalling the
editable package (`uv pip install --no-deps -e .`).

**generate_docs.py --check.** Fails when `docs/CLI_AND_MCP_REFERENCE.md` is
stale relative to the CLI/MCP parser. Regenerate with
`.venv/bin/python scripts/generate_docs.py` and commit the diff.

**pytest (coverage gate).** `pyproject.toml` sets
`--cov=agent_memory --cov-fail-under=65 --durations=10` and `branch=false`.
Tests must be flat `def test_*` functions — no `class Test*` wrappers — and
assert state through `tests/invariants.py`
(`assert_memory_invariants` / `collect_violations`, the 7-law oracle).
Guard N+1 regressions with `store.count_queries(max_queries=...,
max_n_plus_one=...)`. Failures under 65% coverage mean new untested code;
add tests rather than lowering the gate.

**memory eval.** The retrieval regression gate. The gate step pins
`AGENT_MEMORY_PROJECT_DIR` and `AGENT_MEMORY_GLOBAL_DIR` to a disposable
`mktemp -d` root so it never touches a live vault — reproduce that when
running it manually against real data. Failure means a recall/precision or
p95 latency target regressed: targets are recall@5 semantic ≥ 0.85,
episodic ≥ 0.70, precision@5 ≥ 0.70, warm p95 < 150 ms. Check the failing
case in the fixture pack and fix the retrieval or fixture, not the target.

## Workflow notes

- Environment overrides: `AGENT_MEMORY_CWD`, `AGENT_MEMORY_PROJECT_DIR`,
  `AGENT_MEMORY_GLOBAL_DIR`, `AGENT_MEMORY_FLAGS`, `AGENT_MEMORY_LOG_LEVEL`.
- The venv is managed with `uv`; recreate it with `uv pip install -e ".[dev]"`
  (add `.[vectors]` for sqlite-vec + fastembed). New third-party releases must
  be at least 3 days old (`renovate.json` `minimumReleaseAge`).
- Every change must pass `./scripts/check_all.sh` before merge; the same gates
  are installable as git hooks via `.venv/bin/pre-commit install`.
