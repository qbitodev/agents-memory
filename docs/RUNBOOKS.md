# Operational Runbooks & Observability Guide (`agent-memory`)

This document provides incident response playbooks, health-check procedures, and deployment/runtime observability guidance for `agent-memory`.

---

## 1. Observability, Tracing & Alerting Overview

- **Structured Logging**: Set `AGENT_MEMORY_LOG_JSON=1` and `AGENT_MEMORY_LOG_LEVEL=INFO` to emit JSON logs with correlated `trace_id` and `span_id` fields (`src/agent_memory/logging.py`). All log messages and exception breadcrumbs pass through `redact_secrets()`.
- **Error Tracking & Breadcrumbs**: Set `SENTRY_DSN`, `SENTRY_ORG`, and `SENTRY_PROJECT` (see `.env.example`) to attach organization/project metadata to structured error payloads produced by `capture_exception()`.
- **Alert Thresholds (`DEFAULT_ALERT_RULES`)**:
  - `high_search_latency_p95`: Fires `critical` if warm search p95 latency exceeds `150.0 ms`.
  - `low_retrieval_recall`: Fires `warning` if `overall_recall_at_5` drops below `0.80`.
  - `excessive_staged_backlog`: Fires `warning` if unreviewed `staging/` records exceed `25`.
- **Deployment & Release Impact Verification**:
  - After every release or merge to `master`, run `.venv/bin/pre-commit run --all-files` and `.venv/bin/memory eval` locally to compare Recall@5 and p95 latency against baseline. The `quality gate` workflow runs the same gate on every push and pull request.

---

## 2. Incident Playbooks

### High Search Latency
**Symptom**: `high_search_latency_p95` alert triggers (`p95_latency_ms > 150ms` in `memory eval`).
1. Check SQLite WAL size: `ls -lh .agent-memory/memory.db*`.
2. Run garbage collection to archive expired episodic memories (>90 days):
   ```bash
   .venv/bin/memory gc --days 90
   ```
3. Rebuild and compact the SQLite index from canonical Markdown:
   ```bash
   .venv/bin/memory sync --rebuild
   ```
4. Re-verify latency with `.venv/bin/memory eval`.

### FTS5 or Vector Index Drift
**Symptom**: `low_retrieval_recall` alert triggers or `memory search` misses records present on disk under `.agent-memory/memories/`.
1. Markdown files are the canonical source of truth; `.agent-memory/memory.db` is strictly a derived cache.
2. Diagnose raw canonical files and the existing index without initializing or synchronizing anything:
   ```bash
   .venv/bin/memory doctor
   ```
   The JSON report lists the six categories, stable finding codes and the documented 0-100 score. A nonzero exit means at least one warning/error/unavailable check.
3. Repair only derived index/vector/link drift, then re-read the remaining findings:
   ```bash
   .venv/bin/memory doctor --fix
   ```
   `--fix` never edits memories, `core.md`, `config.yaml` or another scope. If it reports `unrepairable_codes` or `fix.errors`, follow that finding (for example review a quarantined payload) rather than forcing a canonical rewrite.
4. For a deliberate full rebuild outside diagnosis (for example after bulk external edits):
   ```bash
   .venv/bin/memory sync --rebuild
   ```
5. Inspect a specific record's provenance and channel scores:
   ```bash
   .venv/bin/memory explain <memory_id>
   ```

### Staging Backlog Overflow
**Symptom**: `excessive_staged_backlog` alert triggers (`staged_count > 25`), or disputed/procedural memories accumulate in `.agent-memory/memories/staging/`.
1. List all pending staged candidates:
   ```bash
   .venv/bin/memory review list
   ```
2. Approve validated memories (optionally promoting foundational rules to `core.md`) or reject noisy candidates:
   ```bash
   .venv/bin/memory review approve <memory_id>
   .venv/bin/memory review reject <memory_id>
   ```

### Pending Amendment Review
**Symptom**: `memory correct` reports `pending: true`, or `memory doctor` reports
`queue.pending_amendment` for a verified/core-backed record.
1. Inspect the queue. It lists the proposal ID, base version and reason but never the
   proposed body:
   ```bash
   .venv/bin/memory review list
   ```
2. Approve the proposal to activate it at the approval timestamp, or reject it to keep the
   currently approved content:
   ```bash
   .venv/bin/memory review approve <memory_id>
   .venv/bin/memory review reject <memory_id>
   ```
   Approval is bound to the reviewed payload. If the base version/fingerprint changed, or
   the record was rescanned with new findings, re-read the queue and review again instead of
   forcing the change. Rejection never changes the active content, status or version.

### Steering Rules Installation
**Symptom**: you want agents to search/add/correct memory without hand-editing native
instruction files.
1. Preview the managed block for every detected adapter:
   ```bash
   .venv/bin/memory install --dry-run --rules
   ```
2. Apply it and check ownership status:
   ```bash
   .venv/bin/memory install --rules
   .venv/bin/memory install --check --rules
   ```
   Only the marker-delimited block is owned; other bytes are preserved and files are backed
   up first. The output distinguishes `present` from `absent`, `conflict` and `invalid`, and
   reports known shadowing/disabled-loading caveats. A successful write does not prove the
   agent loaded the file, and no model session is started by Agent Memory.
3. Remove only the owned block when no longer wanted:
   ```bash
   .venv/bin/memory uninstall --rules
   ```

### Secret Leakage Remediation
**Symptom**: A secret pattern is reported in a memory file or transcript.
1. Delete the offending memory from both Markdown and SQLite immediately:
   ```bash
   .venv/bin/memory forget <memory_id>
   ```
2. Rotate the credential immediately and verify redaction rules in `src/agent_memory/redaction.py`.

### Canonical Snapshot and Restore
**Symptom**: You need a point-in-time copy of canonical memories before a risky edit, or you need to recover from an accidental deletion.
1. Publish an immutable snapshot and confirm its inventory:
   ```bash
   .venv/bin/memory snapshot create --reason "before risky refactor"
   .venv/bin/memory snapshot list
   .venv/bin/memory snapshot diff <snapshot_id>
   ```
2. Preview a restore (read-only; no backup, database or runtime directory is created):
   ```bash
   .venv/bin/memory snapshot restore <snapshot_id> --preview
   ```
3. Apply the restore. It first publishes a `pre-restore` safety snapshot, replaces only
   `memories/**` and `config.yaml`, reloads configuration and rebuilds the selected index:
   ```bash
   .venv/bin/memory snapshot restore <snapshot_id>
   ```
4. If the response reports `conflicting_write`, inspect the named path: an external edit
   was detected and left in place. Re-run the preview after deciding which state to keep.
5. If `derived_state` is `incomplete`, the canonical files were recovered from the safety
   snapshot but the index may be partial. Run `.venv/bin/memory sync --rebuild` and inspect
   the reported `backup_id` if needed. Snapshots deliberately do not touch Git metadata or
   other scopes.
