#!/usr/bin/env bash
# agent-memory PrePrompt hook: surface matching procedural skills per turn.
# Your agent passes {"session_id": ..., "prompt": ..., "context": {...}}.
set -euo pipefail
payload="${1:-$(cat)}"
exec memory hook pre-prompt --payload-json "$payload"
