# Security Policy

## Supported Versions

| Version | Supported |
|---|---|
| 0.1.x   | ✅ current development line |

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

Limitations: detection is regex/heuristic and best-effort only. It does not understand semantics, other languages, novel encodings, or slow multi-turn manipulation; false positives (for example, documentation that quotes attack text) are expected and are resolved through the same staged review. A clean scan is not proof of safety, and quarantine is a review gate, not a security boundary. Prevention depends on the human review step and on limiting which agents can write memory.
