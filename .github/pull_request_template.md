## Summary
<!-- Describe the problem and what this PR changes -->

## Invariant & Quality Verification
- [ ] `.venv/bin/ruff check` and `.venv/bin/ruff format --check` pass
- [ ] `.venv/bin/mypy --strict src/agent_memory` passes
- [ ] `.venv/bin/vulture src/agent_memory` and `.venv/bin/deptry src` pass
- [ ] `.venv/bin/python scripts/validate_docs.py` and `scripts/generate_docs.py --check` pass
- [ ] `.venv/bin/python -m pytest` passes with coverage >= 65% and all 5 universal invariants (`tests/invariants.py`) intact

## Testing Done
<!-- Describe unit, stateful invariant, and CLI/MCP wire tests executed -->

## Security & Redaction Checklist
- [ ] No real secrets, tokens, or `.env` files committed
- [ ] Any new persistence path passes through `redact_secrets()`
