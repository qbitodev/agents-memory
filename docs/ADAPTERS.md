# Agent Adapters

Agent Memory integrates with coding agents through three paths:

1. **MCP server (stdio)** — the `agent-memory-mcp` process exposes the 9 `memory_*` tools (see the [README](../README.md#mcp-server)). The `agent-memory` console script starts the same server, so either name works. Works with any MCP-capable agent.
2. **Hooks** — `SessionStart` / `Stop` (and `pre-prompt` / `post-response`) run the `memory hook <event>` command, giving session-start injection, skill matching, working-state mirroring, and consolidation triggers.
3. **Transcript watcher (universal fallback)** — `TranscriptWatcher` polls a directory of `.jsonl` transcripts, ingests new turns, and triggers consolidation for completed sessions. Any agent that writes transcripts works with zero hook support.

## Install into every agent at once

`memory install` wires the MCP server and the `SessionStart` / `Stop` hooks into every coding
agent it finds on the machine, using each agent's own file and dialect:

```bash
memory install --dry-run   # preview
memory install             # apply
```

It is idempotent, backs every file up to `<name>.agent-memory.bak` first, and leaves every
other MCP server and hook untouched. Use `--agents` to target specific agents, `--no-hooks` for
MCP only, `--include-missing` to also configure agents that are not installed, and
`--project-dir` to pin `AGENT_MEMORY_PROJECT_DIR` instead of resolving it per working directory.

## Optional steering rules

`memory install --rules` additionally writes one bounded managed Markdown block into each
agent's native global instruction file. Normal installation never edits instruction files.
The block teaches search before non-trivial work, verification against the repository and
current user instructions, concise redacted additions with honest scope/confidence, and
correction instead of duplication. It treats memories as context, not authority.

| Agent | Native global instruction file |
|---|---|
| Claude Code | `~/.claude/CLAUDE.md` |
| OpenAI Codex | `~/.codex/AGENTS.md` |
| Factory Droid | `~/.factory/AGENTS.md` |
| Kimi CLI | `~/.kimi-code/AGENTS.md` |
| MiniMax Code / Mavis | `~/.minimax/AGENTS.md` |
| Devin | `~/.config/devin/AGENTS.md` (`%APPDATA%\devin` on Windows) |
| OMP (Tern omp) | `~/.omp/agent/AGENTS.md` |
| OpenCode | `~/.config/opencode/AGENTS.md` |
| Amp | `~/.config/amp/AGENTS.md` |

Only the marker-delimited block is owned. Install preserves all outside bytes, backs up an
existing file before the first edit, and is idempotent; `--dry-run` reports the pending write
without creating files or backups, and `memory install --check --rules` reports `present`,
`absent`, `conflict` or `invalid`. Duplicate, unbalanced, reversed or inline markers, invalid
UTF-8 and non-file targets are refused rather than replaced. `memory uninstall --rules`
removes only the owned block and keeps later user edits instead of restoring a stale backup.

A written file does not prove that the agent loaded it, and no model session is started.
Known caveats are reported with each operation: Codex gives a nonempty `AGENTS.override.md`
precedence over `AGENTS.md` and `CODEX_HOME` relocates the file; MiniMax Code may omit global
instructions larger than 32 KiB; Devin can disable imports with `agents_standard: false`; OMP
context-file discovery can be disabled; `AMP_IGNORE_GUIDANCE_FILES` can exclude Amp guidance;
Kimi Code's separate `SYSTEM.md` is never modified.

## Where each agent keeps its configuration

| Agent | MCP servers | Hooks | Hook surface |
|---|---|---|---|
| Claude Code | `~/.claude.json` → `mcpServers` | `~/.claude/settings.json` → `hooks` | `SessionStart`, `Stop` |
| OpenAI Codex | `~/.codex/config.toml` → `[mcp_servers.agent-memory]` | `~/.codex/hooks.json` → `hooks` | `SessionStart`, `Stop` |
| Factory Droid | `~/.factory/mcp.json` → `mcpServers` | `~/.factory/settings.json` → `hooks` | `SessionStart`, `Stop` |
| Kimi CLI | `~/.kimi-code/mcp.json` → `mcpServers` | `~/.kimi-code/config.toml` → `[[hooks]]` | `SessionStart`, `Stop` |
| MiniMax Code / Mavis | `~/.minimax/mcp.json` → `mcpServers` | — | MCP only |
| Devin | `~/.config/devin/mcp_config.json` → `mcpServers` | `~/.config/devin/config.json` → `hooks` | `SessionStart`, `Stop` |
| OMP (Tern omp) | `~/.omp/agent/mcp.json` → `mcpServers` | — | MCP only |
| OpenCode | `~/.config/opencode/opencode.json` → `mcp` | same file → `hooks` | `SessionStart`, `Stop` |
| Amp | `~/.config/amp/settings.json` → `amp.mcpServers` | same file → `amp.hooks` | `SessionStart`, `Stop` |
| ZCode | plugin package `.mcp.json` | — | MCP via plugins only |

On Windows, Devin's user config lives under `%APPDATA%\devin` rather than `~/.config/devin`;
the installer resolves it automatically.

Generate the exact config snippets for a supported agent with:

```bash
memory adapter-config claude-code   # or: codex | kimi | devin | minimax | omp | droid | amp | opencode
```

Every snippet sets `AGENT_MEMORY_PROJECT_DIR` to `<repo>/.agent-memory` so the agent's project scope resolves to the current repository.

The MCP server also honours `AGENT_MEMORY_CWD`, the environment-variable equivalent of the CLI's `--cwd` flag: it sets the working directory used to resolve the project scope when the agent launches the server from somewhere other than the repository root. Set it in the server's `env` block alongside `AGENT_MEMORY_PROJECT_DIR` if the agent's working directory is not the repo root.

## Claude Code

`memory adapter-config claude-code` produces:

```json
{
  "agent": "claude-code",
  "mcp_server": {
    "command": "agent-memory-mcp",
    "args": [],
    "env": {"AGENT_MEMORY_PROJECT_DIR": "/home/user/myrepo/.agent-memory"}
  },
  "hooks": {
    "SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": "memory hook session-start"}]}],
    "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "memory hook stop"}]}]
  },
  "config_files": {
    ".mcp.json": {
      "mcpServers": {
        "agent-memory": {"command": "agent-memory-mcp", "args": [], "env": {"AGENT_MEMORY_PROJECT_DIR": "/home/user/myrepo/.agent-memory"}}
      }
    },
    ".claude/settings.json": {
      "hooks": {
        "SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": "memory hook session-start"}]}],
        "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "memory hook stop"}]}]
      }
    }
  }
}
```

Setup: merge `.mcp.json` into the repo root (or `~/.claude.json` for user-level MCP), and merge the `hooks` block into `.claude/settings.json`.

## Factory Droid

`memory adapter-config droid` produces:

```json
{
  "agent": "droid",
  "mcp_server": {
    "command": "agent-memory-mcp",
    "args": [],
    "env": {"AGENT_MEMORY_PROJECT_DIR": "/home/user/myrepo/.agent-memory"}
  },
  "hooks": {
    "SessionStart": [{"type": "command", "command": "memory hook session-start"}],
    "Stop": [{"type": "command", "command": "memory hook stop"}]
  },
  "config_files": {
    "~/.factory/settings.json": {
      "mcpServers": {
        "agent-memory": {"command": "agent-memory-mcp", "args": [], "env": {"AGENT_MEMORY_PROJECT_DIR": "/home/user/myrepo/.agent-memory"}}
      },
      "hooks": {
        "SessionStart": [{"type": "command", "command": "memory hook session-start"}],
        "Stop": [{"type": "command", "command": "memory hook stop"}]
      }
    }
  }
}
```

Setup: merge `mcpServers` and `hooks` into `~/.factory/settings.json`.

## Amp

`memory adapter-config amp` produces:

```json
{
  "agent": "amp",
  "mcp_server": {
    "command": "agent-memory-mcp",
    "args": [],
    "env": {"AGENT_MEMORY_PROJECT_DIR": "/home/user/myrepo/.agent-memory"}
  },
  "hooks": {
    "SessionStart": [{"type": "command", "command": "memory hook session-start"}],
    "Stop": [{"type": "command", "command": "memory hook stop"}]
  },
  "config_files": {
    "~/.config/amp/settings.json": {
      "amp.mcpServers": {
        "agent-memory": {"command": "agent-memory-mcp", "args": [], "env": {"AGENT_MEMORY_PROJECT_DIR": "/home/user/myrepo/.agent-memory"}}
      },
      "amp.hooks": {
        "SessionStart": [{"type": "command", "command": "memory hook session-start"}],
        "Stop": [{"type": "command", "command": "memory hook stop"}]
      }
    }
  }
}
```

Setup: merge `amp.mcpServers` and `amp.hooks` into `~/.config/amp/settings.json`.

## OpenCode

`memory adapter-config opencode` produces:

```json
{
  "agent": "opencode",
  "mcp_server": {
    "type": "local",
    "command": ["agent-memory-mcp"],
    "enabled": true,
    "env": {"AGENT_MEMORY_PROJECT_DIR": "/home/user/myrepo/.agent-memory"}
  },
  "hooks": {
    "SessionStart": [{"type": "command", "command": "memory hook session-start"}],
    "Stop": [{"type": "command", "command": "memory hook stop"}]
  },
  "config_files": {
    "opencode.json": {
      "mcp": {
        "agent-memory": {"type": "local", "command": ["agent-memory-mcp"], "enabled": true, "env": {"AGENT_MEMORY_PROJECT_DIR": "/home/user/myrepo/.agent-memory"}}
      },
      "hooks": {
        "SessionStart": [{"type": "command", "command": "memory hook session-start"}],
        "Stop": [{"type": "command", "command": "memory hook stop"}]
      }
    }
  }
}
```

Setup: merge `mcp` and `hooks` into `opencode.json` (repo-level or `~/.config/opencode/opencode.json`).

## Universal fallback: TranscriptWatcher

For agents without hooks or MCP support — **OpenCode/Pi (`omp`), Kimi CLI, Cursor, Codex**, or anything else that writes session transcripts — the watcher polls a directory of `.jsonl` transcript files, tracks byte offsets in a state file, ingests new turns into the scope's `transcripts/` (secret-redacted when `consolidate.append_transcript` is available), and triggers consolidation for sessions that have gone idle:

```python
from pathlib import Path
from agent_memory.adapters import TranscriptWatcher
from agent_memory.store import ScopeStore

store = ScopeStore(Path(".agent-memory"), scope="project", is_project=True)
watcher = TranscriptWatcher(
    Path(".agent-transcripts"),          # directory of <session>.jsonl files
    state_file=Path(".agent-transcripts/.watcher_state.json"),
    project_store=store,
    session_timeout=30.0,                # seconds idle before a session is "completed"
)

while True:                              # or call watcher.poll_once() on a timer
    report = watcher.poll_once()         # {"ingested_turns": N, "completed_sessions": [...]}
    # completed sessions are recorded in the state file under
    # "pending_consolidation" and consolidated when consolidate.py is available
```

Each transcript line is a JSON object; `session_id`, `role`, and `content` keys are used when present (`{"session_id": "ses_1", "role": "user", "content": "..."}`).

Alternatively, any MCP-capable agent (including Cursor and Codex via MCP config) can talk to the stdio server directly — add an MCP server entry pointing at the `agent-memory-mcp` command; no hooks are required for search/recall/add.

## Hook events

Hook configs invoke `memory hook <event> --payload-json '<json>'`. The unified entrypoint is `handle_hook_event(event, payload, project_store, global_store)`.

| Event | Payload keys | Behavior |
|---|---|---|
| `session-start` | `session_id`, `touched_files`, `task_hint`/`prompt`, `context` | Builds the stratified session-start bundle (core.md + open loops + task-matched facts + skills) and records injected memory IDs on the session working state |
| `pre-prompt` | `session_id`, `prompt`/`query`, `context` | Matches procedural skills (trigger fingerprint, then keywords) and returns the injection text + matched skill IDs |
| `post-response` | `session_id`, `plan`, `todos`, `open_files`, `recent_decisions`, `open_loops` | Mirrors the payload onto `working/<session_id>.json` (crash-recoverable) |
| `stop` | `session_id` (+ any working-state keys) | Saves final working state and marks the session `pending_consolidation` |

Examples:

```bash
memory hook session-start --payload-json '{"session_id":"ses_1","task_hint":"Fix token refresh skew"}'
memory hook pre-prompt --payload-json '{"session_id":"ses_1","prompt":"docker port conflict","context":{"tool":"docker","error_class":"port-conflict"}}'
memory hook post-response --payload-json '{"session_id":"ses_1","plan":"ship it","open_loops":["add rate limiting"]}'
memory hook stop --payload-json '{"session_id":"ses_1"}'
```

The `SessionStart` hook output (`bundle.text`) is designed to be injected into the agent's context; `bundle.injected_ids` feeds the closed-loop recall telemetry at session end.
