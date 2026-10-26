# Security Policy

## Supported Versions

| Version | Supported |
|---|---|
| 0.3.x   | ✅ current development line |
| < 0.3   | ❌ no longer supported |

## Reporting a Vulnerability

Please do **not** open a public issue for security vulnerabilities.

- Open a [GitHub Security Advisory](https://github.com/qbitodev/agents-memory/security/advisories/new) (private disclosure), or
- If advisories are unavailable, contact the maintainer via the GitHub account that owns this repository.

Include: affected version/commit, reproduction steps, impact, and any suggested mitigation.

## Security Model Notes

`agent-memory` is local-first: no daemon, no network calls in MCP mode, per-scope SQLite databases, and a regex redaction pipeline (`src/agent_memory/redaction.py`) that scrubs secrets before any content is persisted, including nested skill triggers, provenance, and working-state values. Reports involving secret leakage past `redact_secrets`, cross-scope data leakage, or unsafe deserialization are especially valuable.

### Trust metadata and poisoning quarantine

Records carry `source.trust` (`user`, `verified_agent`, `transcript`, `untrusted`) as provenance metadata. Treat it as a **claim, not authentication**: callers can assert their own trust level, and the owner of the local filesystem can rewrite canonical Markdown and SQLite directly. The memory system is not a sandbox and does not defend against a hostile local user or a compromised agent process.

A dependency-free heuristic scanner (`src/agent_memory/security.py`) looks for prompt-injection and destructive-command patterns, hidden Unicode, and base64-encoded instructions on memory ingress paths (explicit writes, imports, transcript extraction/watch, markdown sync/rebuild, consolidation merges, skill creation/evolution, hooks). Scanner-positive payloads are staged for human review (`memory review`) rather than indexed as active memory, and findings stored alongside the quarantine contain only stable codes and field names, never the matched text.

### Payload-bound approval and skill-script bundles

An explicit `memory review approve` binds the approval to the payload the reviewer actually saw: canonical summary/body/entities/trigger, the exact sibling `check.sh` identity/presence/content hash, the scanner identity/version, and the finding codes. Ordinary telemetry (recall counters, success rate), durable provenance, index rebuilds, and scope relocation do not invalidate an approval. A meaningful edit to an approved flagged payload, including deleting the matching phrase or adding/modifying/removing the script, restages it with `review_required` until a reviewer approves the new payload. New scanner findings (for example after a scanner-version bump) likewise require renewed review. The approval record is local inspectable metadata, not an authenticated human signature.

Skill scripts are part of the security-relevant bundle. Sync and rebuild (including a Git remote pull) read only the exact owning skill's sibling `check.sh`; sidecar-only additions, modifications and removals are detected even when `SKILL.md` is unchanged. A suspicious bundle is quarantined as a whole: `SKILL.md` and the redacted script move to `memories/staging/skills/`, the findings stay inspectable, and no active owned artifact remains. Staged replacement scripts are preserved until the patch is approved or rejected. Scripts are never executed by the scanner. Paths that resolve outside the scope (including escaping symlinks), non-regular scripts, and staging destinations owned by another record are refused and reported rather than followed or overwritten. Persistence failures are reported as failures, not as successful reviews.

Creating a skill at a slug that still has an active, approved bundle cannot launder a changed payload past review. A live sibling `check.sh` is treated as part of the candidate bundle; when the content or script differs from the approved payload, the candidate is staged with the complete redacted script and the approved `SKILL.md`/`check.sh` stay active until review approves the replacement. Re-creating the identical accepted payload is a no-op, and clean bundles keep their existing behavior.

Generated `core.md` bullets carry a hidden `<!-- memory:<id> -->` owner marker. When the owning record becomes ineligible or is deleted, only that owned line is retracted; human-authored lines are preserved. Legacy unmarked bullets are never retracted automatically because their ownership is ambiguous.

### Maintenance, disclosure and review boundaries

Disclosure tiers (`l0`/`l1`/`l2`) change how much of a selected active revision is shown; they do not change eligibility and never serialize revisions, pending proposals or another scope's records. Memory-content slices redact before slicing and reject path-like IDs.

Snapshots copy canonical `memories/**` and `config.yaml` only. They can therefore contain already-staged or scanner-positive content that existed in the vault. A restore re-applies the same ingress scanner during its rebuild, so restored scanner-positive content is quarantined instead of silently becoming active; the response reports the safety-held changes. Snapshots never include derived databases, runtime state, Git metadata or adapter configuration.

`memory doctor` is read-only. `memory doctor --fix` rebuilds only derived index/vector/link tables from existing canonical files; it never approves, merges, deletes, truncates or rewrites memories, `core.md`, `config.yaml`, skill scripts or another scope. Treat the doctor score as a deterministic diagnostic, not a security certification.

Limitations: detection is regex/heuristic and best-effort only. It does not understand semantics, other languages, novel encodings, or slow multi-turn manipulation; false positives (for example, documentation that quotes attack text) are expected and are resolved through the same staged review. A clean scan is not proof of safety, and quarantine is a review gate, not a security boundary. Prevention depends on the human review step and on limiting which agents can write memory.
