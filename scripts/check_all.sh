#!/usr/bin/env bash
# Local quality gate — the full pipeline run without GitHub Actions minutes.
# Mirrors .pre-commit-config.yaml plus the eval regression gate and tracks per-step timing.
# Usage: ./scripts/check_all.sh
set -euo pipefail
cd "$(dirname "$0")/.."

# POSIX venvs put the interpreters in .venv/bin, Windows ones in .venv/Scripts;
# accept either so the gate runs from Git Bash / WSL as well as Linux CI.
if [ -x .venv/bin/python ]; then
    BIN=.venv/bin
elif [ -x .venv/Scripts/python.exe ]; then
    BIN=.venv/Scripts
else
    echo "error: .venv not found. Run: uv pip install -e '.[dev]'" >&2
    exit 1
fi
MAX_TOTAL_SECONDS=600
# The eval step constructs a MemoryEngine; pin it to disposable scopes so the
# gate never opens or creates the developer's live project/global memory.
EVAL_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/agent-memory-eval-XXXXXX")
trap 'rm -rf "$EVAL_ROOT"' EXIT
PIPELINE_START_MS=$("$BIN/python" -c 'import time; print(int(time.time() * 1000))')

run_step() {
    local title="$1"
    shift
    printf '\n==> %s\n' "$title"
    local start_ms end_ms elapsed_ms
    start_ms=$("$BIN/python" -c 'import time; print(int(time.time() * 1000))')
    "$@"
    end_ms=$("$BIN/python" -c 'import time; print(int(time.time() * 1000))')
    elapsed_ms=$((end_ms - start_ms))
    printf '    [timing] %s: %dms\n' "$title" "$elapsed_ms"
}

run_step "ruff lint" "$BIN/ruff" check src tests benchmarks examples scripts conformance
run_step "ruff format check" "$BIN/ruff" format --check src tests benchmarks examples scripts conformance
run_step "mypy --strict" "$BIN/mypy" --strict src/agent_memory
run_step "import-linter architecture contracts (lint-imports)" "$BIN/lint-imports"
run_step "vulture dead code" "$BIN/vulture" src/agent_memory --min-confidence 80
run_step "deptry dependency check" "$BIN/deptry" src
run_step "feature flag census (no dead flags)" "$BIN/python" scripts/check_feature_flags.py
run_step "security review (no HIGH findings)" "$BIN/python" scripts/security_review.py --output "$EVAL_ROOT/security-report.md"
run_step "AGENTS.md freshness / file sizes / tech-debt / DRY" "$BIN/python" scripts/validate_docs.py
run_step "requirements.txt sync check" "$BIN/python" scripts/sync_requirements.py --check
run_step "release notes & version parity check" "$BIN/python" scripts/release.py --check
run_step "generated CLI & MCP docs are current" "$BIN/python" scripts/generate_docs.py --check
run_step "pytest (coverage gate >=65% + invariant oracle)" "$BIN/python" -m pytest
# --quality-only: the recall/precision targets are deterministic, the p95
# latency budget is hardware-dependent and is still measured and reported.
run_step "memory eval regression gate" env \
    AGENT_MEMORY_PROJECT_DIR="$EVAL_ROOT/project/.agent-memory" \
    AGENT_MEMORY_GLOBAL_DIR="$EVAL_ROOT/global" \
    bash -c '"$0" eval --quality-only --json >/dev/null' "$BIN/memory"

PIPELINE_END_MS=$("$BIN/python" -c 'import time; print(int(time.time() * 1000))')
TOTAL_MS=$((PIPELINE_END_MS - PIPELINE_START_MS))
TOTAL_SEC=$((TOTAL_MS / 1000))
printf '\nAll checks passed in %dms (%ds, budget <= %ds).\n' "$TOTAL_MS" "$TOTAL_SEC" "$MAX_TOTAL_SECONDS"
if (( TOTAL_SEC > MAX_TOTAL_SECONDS )); then
    printf 'ERROR: Quality gate exceeded %ds budget (%ds).\n' "$MAX_TOTAL_SECONDS" "$TOTAL_SEC" >&2
    exit 1
fi
