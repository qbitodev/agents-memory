#!/usr/bin/env bash
# agent-memory Stop hook: fires at session end and schedules consolidation.
#
# This is the session-end hook. The CLI exposes exactly four hook events --
# session-start, pre-prompt, post-response and stop -- so "session end" is the
# `stop` event; there is no separate session-end event.
#
# Your agent passes {"session_id": ...} on stdin (or as $1).
#
# `stop` saves the final working state and marks the session
# pending_consolidation. To finish the session the agent then runs:
#
#   memory telemetry --session-id <sid> --used <mem_id> --ignored <mem_id> --harmful <mem_id>
#   memory consolidate --session-id <sid> --agent <agent> --open-loop "<loop>" --atoms-json '<tier-1 payload>'
#
# The same capabilities are available over MCP: the `agent-memory` and
# `agent-memory-mcp` entrypoints start one stdio server exposing
# memory_search, memory_recall, memory_add, memory_forget, memory_dispute,
# memory_consolidate and memory_review. memory_consolidate takes `agent` and
# `atoms_json`; memory_add takes `agent` and `session_id`.
#
# Set AGENT_MEMORY_CWD to the repository root if this script runs outside it;
# it is the environment-variable equivalent of the CLI's --cwd flag.
set -euo pipefail
payload="${1:-$(cat)}"
exec memory hook stop --payload-json "$payload"
