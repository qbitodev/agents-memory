#!/usr/bin/env bash
# agent-memory PostResponse hook: fires after each agent response.
# Your agent passes {"session_id": ...} on stdin (or as $1).
set -euo pipefail
payload="${1:-$(cat)}"
exec memory hook post-response --payload-json "$payload"
