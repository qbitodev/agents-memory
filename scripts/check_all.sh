#!/usr/bin/env bash
# Local quality gate — the full pipeline run without GitHub Actions minutes.
# Mirrors .pre-commit-config.yaml plus the eval regression gate.
# Usage: ./scripts/check_all.sh
set -euo pipefail
cd "$(dirname "$0")/.."

BIN=.venv/bin
step() { printf '\n==> %s\n' "$1"; }

step "ruff lint"
"$BIN/ruff" check src tests benchmarks examples scripts

step "ruff format check"
"$BIN/ruff" format --check src tests benchmarks examples scripts

step "mypy --strict"
"$BIN/mypy" --strict src/agent_memory

step "vulture dead code"
"$BIN/vulture" src/agent_memory --min-confidence 80

step "deptry dependency check"
"$BIN/deptry" src

step "AGENTS.md freshness / file sizes / tech-debt / DRY"
"$BIN/python" scripts/validate_docs.py

step "generated CLI & MCP docs are current"
"$BIN/python" scripts/generate_docs.py --check

step "pytest (coverage gate >=65% + invariant oracle)"
"$BIN/python" -m pytest

step "memory eval regression gate"
"$BIN/memory" eval --json >/dev/null

printf '\nAll checks passed.\n'
