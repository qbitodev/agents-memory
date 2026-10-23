"""Thin agent adapters: per-agent config snippets, a unified hook entrypoint, and a transcript watcher."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .models import SessionWorkingState, generate_memory_id, utc_now_iso
from .skills import match_skills

if TYPE_CHECKING:
    from .store import ScopeStore

MCP_SERVER_COMMAND = "agent-memory-mcp"
CLI_COMMAND = "memory"

#: Agents with a first-class adapter snippet. `memory install` wires the same
#: shapes into the real configuration files (see agent_memory.install).
SUPPORTED_ADAPTERS = (
    "claude-code",
    "codex",
    "devin",
    "droid",
    "kimi",
    "minimax",
    "omp",
    "opencode",
    "amp",
)


def generate_agent_config(
    agent: Literal[
        "claude-code", "codex", "devin", "droid", "kimi", "minimax", "omp", "opencode", "amp"
    ],
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Exact MCP server entry plus SessionStart/Stop hook snippets for the given agent."""
    if agent not in SUPPORTED_ADAPTERS:
        raise ValueError(f"unsupported agent: {agent!r}")
    env = (
        {"AGENT_MEMORY_PROJECT_DIR": str(Path(project_root) / ".agent-memory")}
        if project_root
        else {}
    )
    entry: dict[str, Any] = {"command": MCP_SERVER_COMMAND, "args": [], "env": env}
    hooks: dict[str, Any] = {
        "SessionStart": [{"type": "command", "command": f"{CLI_COMMAND} hook session-start"}],
        "Stop": [{"type": "command", "command": f"{CLI_COMMAND} hook stop"}],
    }
    if agent == "claude-code":
        hooks = {k: [{"matcher": "", "hooks": v}] for k, v in hooks.items()}
        files = {
            ".mcp.json": {"mcpServers": {"agent-memory": entry}},
            ".claude/settings.json": {"hooks": hooks},
        }
    elif agent == "codex":
        files = {
            "~/.codex/config.toml": {
                "[mcp_servers.agent-memory]": {
                    "command": MCP_SERVER_COMMAND,
                    "args": [],
                    **({"env": env} if env else {}),
                }
            },
            "~/.codex/hooks.json": {"hooks": hooks},
        }
    elif agent == "droid":
        files = {
            "~/.factory/settings.json": {"mcpServers": {"agent-memory": entry}, "hooks": hooks}
        }
    elif agent == "kimi":
        files = {
            "~/.kimi-code/mcp.json": {"mcpServers": {"agent-memory": entry}},
            "~/.kimi-code/config.toml": {"[[hooks]]": hooks},
        }
    elif agent == "minimax":
        files = {
            "~/.minimax/mcp.json": {
                "mcpServers": {
                    "agent-memory": {
                        "type": "stdio",
                        "enabled": True,
                        "configured": True,
                        "builtin": False,
                        "command": MCP_SERVER_COMMAND,
                        "args": [],
                        **({"env": env} if env else {}),
                    }
                }
            }
        }
    elif agent == "devin":
        files = {
            "~/.config/devin/mcp_config.json": {
                "mcpServers": {
                    "agent-memory": {"command": MCP_SERVER_COMMAND, "transport": "stdio"}
                }
            },
            "~/.config/devin/config.json": {"hooks": hooks},
        }
    elif agent == "omp":
        files = {
            "~/.omp/agent/mcp.json": {
                "mcpServers": {
                    "agent-memory": {
                        "type": "stdio",
                        "command": MCP_SERVER_COMMAND,
                        "args": [],
                        **({"env": env} if env else {}),
                    }
                }
            }
        }
    elif agent == "amp":
        files = {
            "~/.config/amp/settings.json": {
                "amp.mcpServers": {"agent-memory": entry},
                "amp.hooks": hooks,
            }
        }
    else:  # opencode
        entry = {"type": "local", "command": [MCP_SERVER_COMMAND], "enabled": True, "env": env}
        files = {"opencode.json": {"mcp": {"agent-memory": entry}, "hooks": hooks}}
    return {"agent": agent, "mcp_server": entry, "hooks": hooks, "config_files": files}


def handle_hook_event(
    event: Literal["session-start", "pre-prompt", "post-response", "stop"],
    payload: dict[str, Any],
    project_store: ScopeStore | None,
    global_store: ScopeStore | None,
) -> dict[str, Any]:
    """Unified hook entrypoint used by the CLI and the agent adapters."""
    if event not in ("session-start", "pre-prompt", "post-response", "stop"):
        raise ValueError(f"unsupported hook event: {event!r}")
    payload = dict(payload or {})
    session_id = str(payload.get("session_id") or generate_memory_id("ses"))
    bundle = None
    if event == "session-start":
        bundle = _session_start_bundle(project_store, global_store, payload)
        payload["injected_memory_ids"] = bundle.get("injected_ids") or []
    elif event == "pre-prompt":
        prompt = str(payload.get("prompt") or payload.get("query") or "")
        stores = [s for s in (project_store, global_store) if s is not None]
        skills = match_skills(prompt, stores, context=payload.get("context") or {})
        return {
            "ok": True,
            "event": event,
            "session_id": session_id,
            "matched_skill_ids": [s.id for s in skills],
            "injection": "\n\n".join(s.format_for_injection() for s in skills),
        }
    state = _working_state(project_store, session_id, payload)
    if project_store is not None:
        project_store.save_working_state(state)
    if event == "session-start":
        return {"ok": True, "event": event, "session_id": session_id, "bundle": bundle}
    if event == "post-response":
        return {"ok": True, "event": event, "session_id": session_id}
    return {
        "ok": True,
        "event": event,
        "session_id": session_id,
        "consolidation": {"session_id": session_id, "status": "pending_consolidation"},
    }


def _working_state(
    store: ScopeStore | None, session_id: str, payload: dict[str, Any]
) -> SessionWorkingState:
    """Load or create the session working state and apply payload updates."""
    state = store.load_working_state(session_id) if store is not None else None
    if state is None:
        state = SessionWorkingState(session_id=session_id)
    for key in (
        "plan",
        "todos",
        "open_files",
        "recent_decisions",
        "open_loops",
        "injected_memory_ids",
    ):
        if key in payload:
            setattr(state, key, payload[key])
    state.updated_at = utc_now_iso()
    return state


def _session_start_bundle(
    project_store: ScopeStore | None, global_store: ScopeStore | None, payload: dict[str, Any]
) -> dict[str, Any]:
    """Session-start bundle: prefer retrieval.build_session_start_bundle, else compose locally."""
    hint = str(payload.get("task_hint") or payload.get("task") or payload.get("prompt") or "")
    try:
        from .retrieval import build_session_start_bundle

        bundle = build_session_start_bundle(
            project_store,
            global_store,
            touched_files=payload.get("touched_files") or [],
            task_hint=hint or None,
        )
        if isinstance(bundle, dict) and "text" in bundle:
            return bundle
    except Exception:
        pass
    parts = [
        s.read_core_md()
        for s in (project_store, global_store)
        if s is not None and s.read_core_md()
    ]
    stores = [s for s in (project_store, global_store) if s is not None]
    skills = match_skills(hint, stores, context=payload.get("context") or {}, limit=2)
    if skills:
        parts.append("Skills:\n" + "\n\n".join(s.format_for_injection() for s in skills))
    return {"text": "\n\n".join(parts), "injected_ids": [s.id for s in skills], "sections": {}}


class TranscriptWatcher:
    """Poll .jsonl transcripts, track byte offsets, ingest turns, and flag completed sessions."""

    def __init__(
        self,
        transcript_dir: Path | str,
        state_file: Path | str | None = None,
        project_store: ScopeStore | None = None,
        global_store: ScopeStore | None = None,
        session_timeout: float = 30.0,
    ) -> None:
        self.transcript_dir = Path(transcript_dir)
        self.state_file = (
            Path(state_file)
            if state_file is not None
            else self.transcript_dir / ".watcher_state.json"
        )
        self.project_store = project_store
        self.global_store = global_store
        self.session_timeout = float(session_timeout)
        try:
            self._state = json.loads(self.state_file.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            self._state = {}

    def _write_state(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        tmp.write_text(json.dumps(self._state, indent=1), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def poll_once(self) -> dict[str, Any]:
        """Ingest new turns from every transcript; complete sessions idle past the timeout."""
        ingested, completed = 0, []
        for path in sorted(self.transcript_dir.glob("*.jsonl")):
            entry = dict(self._state.get(path.name) or {})
            offset, size = int(entry.get("offset") or 0), path.stat().st_size
            if size < offset:
                offset = 0  # truncated or rotated
            if size > offset:
                with path.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read().decode("utf-8", errors="replace")
                    entry["offset"] = fh.tell()
                turns = []
                for line in chunk.splitlines():
                    try:
                        turns.append(json.loads(line))
                    except ValueError:
                        pass
                if turns:
                    ingested += len(turns)
                    entry["turns"] = int(entry.get("turns") or 0) + len(turns)
                    entry["session_id"] = str(
                        turns[0].get("session_id") or entry.get("session_id") or path.stem
                    )
                    self._ingest_turns(entry["session_id"], turns, int(entry["turns"]) - len(turns))
            session_id = str(entry.get("session_id") or path.stem)
            if (
                entry.get("turns")
                and not entry.get("completed")
                and time.time() - path.stat().st_mtime > self.session_timeout
            ):
                entry["completed"] = True
                completed.append(session_id)
                self._trigger_consolidation(session_id)
            self._state[path.name] = entry
        self._write_state()
        return {"ingested_turns": ingested, "completed_sessions": completed}

    def _ingest_turns(self, session_id: str, turns: list[dict[str, Any]], first_turn: int) -> None:
        """Mirror new turns into the store's transcripts/ (redacted when consolidate exists)."""
        store = self.project_store or self.global_store
        if store is None:
            return
        scope_dir = Path(store.scope_dir)
        try:
            from .consolidate import append_transcript

            for i, turn in enumerate(turns):
                append_transcript(
                    scope_dir,
                    session_id,
                    first_turn + i + 1,
                    str(turn.get("role") or "assistant"),
                    str(turn.get("content") or ""),
                    turn.get("tool_calls"),
                )
            return
        except Exception:
            pass
        with (scope_dir / "transcripts" / f"{session_id}.jsonl").open("a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(turn) + "\n" for turn in turns)

    def _trigger_consolidation(self, session_id: str) -> None:
        """Mark the session pending and consolidate it when the consolidate module exists."""
        pending = self._state.setdefault("pending_consolidation", [])
        if session_id not in pending:
            pending.append(session_id)
        store = self.project_store or self.global_store
        if store is None:
            return
        try:
            from .consolidate import extract_atoms_fallback, ingest_extracted_atoms, read_transcript

            turns = read_transcript(Path(store.scope_dir), session_id)
            if turns:
                atoms = extract_atoms_fallback(turns)
                ingest_extracted_atoms(
                    store, session_id, atoms.get("atoms") or [], atoms.get("open_loops") or []
                )
        except Exception:
            pass
