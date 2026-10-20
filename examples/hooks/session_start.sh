#!/usr/bin/env bash
# agent-memory SessionStart hook: build and inject the session-start bundle.
# Your agent calls this with the session context as JSON on stdin (or as $1).
set -euo pipefail
payload="${1:-$(cat)}"
exec memory hook session-start --payload-json "$payload"
