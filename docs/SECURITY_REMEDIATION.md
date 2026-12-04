# Security remediation: Guildmas repository sweep

This document records the remediation of the December 2026 security findings on
branch `guildmas-holiday-repo-sweep`. It does not change repository visibility or
claim that the repository is ready for public release.

## Remediated findings

| Finding | Remediation | Regression coverage |
| --- | --- | --- |
| Memory ID path traversal | Validate authored memory IDs and resolve all canonical write/delete paths beneath the scope. | `tests/test_security_path_boundaries.py` |
| Transcript session ID traversal | Validate session IDs and resolve transcript paths beneath `transcripts/`; reject symlink destinations. | `tests/test_security_path_boundaries.py` |
| Dictionary tool calls bypass redaction | Recursively redact structured tool calls, sensitive keys, bearer/basic values, and opaque values. | `tests/test_security_path_boundaries.py` |
| Project-controlled extractor | Ignore project `extractor` configuration; require explicit trusted in-process configuration; require HTTPS except loopback; disable redirects. | `tests/test_consolidation_trust_boundaries.py` |
| Unauthorized contradictions/telemetry | Restrict transcript-derived mutation targets to the session working state's injected memory IDs. | `tests/test_consolidation_trust_boundaries.py` |
| Remote sync overwrites tracked work | Return `dirty_worktree` before pulling a dirty tracked worktree; never force-checkout; restore preserved local files if initial fetch or branch switch fails. | `tests/test_remote_sync.py` |
| Regex denial of service | Reject nested quantifiers; bound pattern, line, scan, context, and result sizes. | `tests/test_grep_surface.py` |
| Working-state session ID traversal | Validate IDs and resolve working-state paths beneath `working/`; skip escaping symlinks. | `tests/test_security_path_boundaries.py` |
| Canonical discovery follows symlinks | Skip symlinks and resolved paths outside canonical roots. | `tests/test_store_and_models.py` |
| Correction review omits categories/metadata | Scan proposed categories and metadata during amendment, supersession, and approval. | `tests/test_corrections_and_revisions.py` |
| Correction provenance omits redaction | Redact agent and session provenance before constructing supersession sources. | `tests/test_corrections_and_revisions.py` |
| Release-note Git option injection | Reject leading-dash refs and place the revision range after Git options. | `tests/test_surface_and_wire.py` |
| Watcher consumes partial lines | Advance byte offsets only over newline-terminated records; defer partial UTF-8/JSON lines. | `tests/test_security_path_boundaries.py` |
| Hook installer shell/TOML injection | Use POSIX shell quoting and JSON-compatible TOML basic-string escaping. | `tests/test_install_adapters.py` |
| Unbounded hook stdin | Read at most 1 MiB plus one sentinel byte and reject oversized payloads. | `tests/test_install_adapters.py` |
| Transcript import follows symlinks | Reject symlinked sources and paths outside explicitly selected roots. | `tests/test_security_path_boundaries.py` |
| Retrieval metadata path probing | Resolve `record.rel_path` containment before filesystem metadata probes. | `tests/test_security_path_boundaries.py` |

## Compatibility notes

- Python's `re` module has no portable timeout. The nested-quantifier rejection,
  line limit, and scan budget are conservative bounds, not a proof that every
  possible pathological regular expression is safe. The audited `^(a+)+$` case
  is rejected before matching.
- Extractor CLI/API settings now come only from the operator's global
  configuration. Project `config.yaml` still controls embedding, retrieval, and
  feature flags.
- Omitting authorization from lower-level ingestion/telemetry APIs preserves
  compatibility for trusted direct callers. `MemoryEngine.consolidate()` always
  supplies the session's authorized injected set.
- Raw memory/session IDs must be single safe path components. The redacted
  provenance marker `[REDACTED]` remains accepted where it cannot name a file.

## Remaining public-release blockers

The remediation does not sanitize the repository's historical privacy exposure:

1. `benchmarks/results/memory_comparison.json` and `.md` contain developer
   usernames, local paths, interpreter locations, and a kernel identifier.
2. Tracked `.agent-memory/memories` files contain project history, agent names,
   session IDs, and operational context.

Keep `agents-memory` private until those artifacts are reviewed and sanitized or
removed in a separately authorized change. No visibility change was made during
this remediation.

## Validation

The final repository quality gate passed on Windows. All static checks, architecture
contracts, documentation checks, release checks, generated-doc checks, security review,
and the memory eval regression gate passed. The test suite collected 722 tests:
715 passed and 7 skipped, with 83.62% coverage against the required 65% floor.
All seven skips are symlink tests that cannot create Windows symlinks without the
required privilege (`WinError 1314`); they skip only for that exact error and remain
active on platforms with symlink support.

Earlier development runs encountered five `WinError 1314` failures in those symlink
tests. The skip handling was narrowed to that Windows-only condition before the final
successful gate. The remote-sync failure-path tests also confirm that preserved local
files are restored after injected fetch and branch-switch failures.

Run the repository gate from the repository root:

```powershell
./scripts/check_all.ps1
```

The security regression tests use disposable scopes and synthetic credentials.
They do not contact the network or use live memory.
