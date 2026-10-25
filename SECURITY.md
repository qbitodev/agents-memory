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

`agent-memory` is local-first: no daemon, no network calls in MCP mode, per-scope SQLite databases, and a regex redaction pipeline (`src/agent_memory/redaction.py`) that scrubs secrets before any content is persisted. Reports involving secret leakage past `redact_secrets`, cross-scope data leakage, or unsafe deserialization are especially valuable.
