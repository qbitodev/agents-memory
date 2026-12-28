"""Thin agent adapters: per-agent config snippets, a unified hook entrypoint, and a transcript watcher."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ._fsio import write_text_lf
from .models import SessionWorkingState, generate_memory_id, utc_now_iso
from .security import SecurityFinding, merge_findings, quarantine_texts, scan_texts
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
        "Stop": [{"type": "command", "command": f"{CLI_COMMAND} hook stop --async-consolidation"}],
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
    *,
    async_consolidation: bool = False,
) -> dict[str, Any]:
    """Unified hook entrypoint used by the CLI and the agent adapters.

    ``async_consolidation`` only affects the ``stop`` event: instead of
    returning the plain ``pending_consolidation`` marker, the session is
    written to the durable consolidation queue and a detached worker is
    spawned, so the hook returns ``queued`` immediately. The queue file is the
    durable record; the subprocess is only the fast path that drains it.
    """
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
    clean_payload, suspicious, findings = _filter_working_payload(payload)
    state = _working_state(project_store, session_id, clean_payload)
    if project_store is not None:
        project_store.save_working_state(state)
    quarantine_id: str | None = None
    if suspicious and project_store is not None:
        staged = quarantine_texts(
            project_store,
            suspicious,
            field="working_state",
            trust="transcript",
            agent=str(payload.get("agent") or "hook"),
            session_id=session_id,
            summary=f"Quarantined hook working state for session {session_id}",
        )
        quarantine_id = staged.id if staged is not None else None
    security_payload = {
        "quarantine_id": quarantine_id,
        "security_findings": [finding.to_dict() for finding in findings],
    }
    if event == "session-start":
        return {
            "ok": True,
            "event": event,
            "session_id": session_id,
            "bundle": bundle,
            **security_payload,
        }
    if event == "post-response":
        return {"ok": True, "event": event, "session_id": session_id, **security_payload}
    if async_consolidation:
        queued = _queue_stop_consolidation(session_id, payload, project_store, global_store)
        return {
            "ok": True,
            "event": event,
            "session_id": session_id,
            "consolidation": {
                "session_id": session_id,
                "status": "queued",
                **queued,
            },
            **security_payload,
        }
    return {
        "ok": True,
        "event": event,
        "session_id": session_id,
        "consolidation": {"session_id": session_id, "status": "pending_consolidation"},
        **security_payload,
    }


def _queue_stop_consolidation(
    session_id: str,
    payload: dict[str, Any],
    project_store: ScopeStore | None,
    global_store: ScopeStore | None,
) -> dict[str, Any]:
    """Queue the session for consolidation and spawn the detached worker.

    The durable queue entry is written first, so the request survives even if
    the worker cannot be spawned (the next session drains the queue). The
    worker is a detached subprocess, never a thread: the hook process exits
    immediately and the worker owns its own interpreter.
    """
    store = project_store or global_store
    if store is None:
        return {"status": "pending_consolidation", "worker": "not_spawned", "reason": "no_scope"}
    scope = "global" if store.scope == "global" else "project"
    try:
        from .consolidate import enqueue_consolidation
    except Exception:
        return {"status": "pending_consolidation", "worker": "not_spawned", "reason": "unavailable"}

    job: dict[str, Any]
    try:
        job = enqueue_consolidation(
            store.scope_dir,
            session_id,
            agent=str(payload.get("agent") or "hook"),
            scope=scope,
            cwd=payload.get("cwd"),
        )
    except Exception:
        return {
            "status": "pending_consolidation",
            "worker": "not_spawned",
            "reason": "queue_failed",
        }

    spawned = _spawn_consolidation_worker(store.scope_dir, session_id, scope)
    return {
        "status": "queued",
        "queued_at": job.get("queued_at"),
        "job_path": job.get("job_path"),
        "worker": "spawned" if spawned else "not_spawned",
    }


def _spawn_consolidation_worker(scope_dir: Path, session_id: str, scope: str) -> bool:
    """Spawn the detached consolidation worker for one queued session.

    Returns True when the process was started. The worker writes its own
    report; failures are swallowed because the durable queue entry remains
    the source of truth.
    """
    try:
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        env = dict(os.environ)
        # The worker runs as ``python -m agent_memory.consolidate``; make the
        # package importable even when it is only on the source tree path
        # (a source checkout without an editable install).
        package_root = str(Path(__file__).resolve().parent.parent)
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = f"{package_root}{os.pathsep}{existing}" if existing else package_root
        subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-m",
                "agent_memory.consolidate",
                "--scope-dir",
                str(scope_dir),
                "--session-id",
                str(session_id),
                "--scope",
                str(scope),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=(os.name != "nt"),
            creationflags=creationflags,
        )
        return True
    except Exception:
        return False


_WORKING_STRING_KEYS = ("plan", "todos", "open_files", "recent_decisions", "open_loops")


def _filter_working_payload(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[str], list[SecurityFinding]]:
    """Drop scanner-positive working-state values before they reach disk.

    Hook payloads carry free-form session text (plans, todos, open loops) that
    is injected at the next session start. Suspicious values are withheld from
    the working state and staged as a quarantine record instead. Returns the
    filtered payload, the withheld strings, and the findings.
    """
    clean = dict(payload)
    suspicious: list[str] = []
    findings: list[SecurityFinding] = []
    for key in _WORKING_STRING_KEYS:
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, list):
            kept: list[Any] = []
            for item in value:
                text = str(item)
                item_findings = scan_texts({key: text})
                if item_findings:
                    suspicious.append(text)
                    findings = merge_findings(findings, item_findings)
                else:
                    kept.append(item)
            clean[key] = kept
            continue
        text = str(value)
        value_findings = scan_texts({key: text})
        if value_findings:
            suspicious.append(text)
            findings = merge_findings(findings, value_findings)
            clean[key] = [] if isinstance(value, list) else ""
    return clean, suspicious, findings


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
        write_text_lf(tmp, json.dumps(self._state, indent=1))
        os.replace(tmp, self.state_file)

    def poll_once(self) -> dict[str, Any]:
        """Ingest new turns from every transcript; complete sessions idle past the timeout."""
        ingested, completed = 0, []
        for path in sorted(self.transcript_dir.glob("*.jsonl")):
            if path.is_symlink():
                continue
            try:
                path.resolve(strict=True).relative_to(self.transcript_dir.resolve())
            except (OSError, ValueError):
                continue
            entry = dict(self._state.get(path.name) or {})
            offset, size = int(entry.get("offset") or 0), path.stat().st_size
            if size < offset:
                offset = 0  # truncated or rotated
            if size > offset:
                with path.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                complete_bytes = []
                for line in chunk.splitlines(keepends=True):
                    if line.endswith((b"\n", b"\r")):
                        complete_bytes.append(line)
                entry["offset"] = offset + len(b"".join(complete_bytes))
                turns = []
                for raw_line in complete_bytes:
                    try:
                        turns.append(json.loads(raw_line.decode("utf-8")))
                    except (ValueError, UnicodeError):
                        pass
                if turns:
                    candidate_session_id = str(
                        turns[0].get("session_id") or entry.get("session_id") or path.stem
                    )
                    try:
                        from .validation import validate_session_id

                        validated_session_id = validate_session_id(candidate_session_id)
                    except ValueError:
                        # Do not ingest hostile identities under the filename
                        # fallback. Keep the offset unchanged for review/repair.
                        entry["offset"] = offset
                        self._state[path.name] = entry
                        continue
                    ingested += len(turns)
                    entry["turns"] = int(entry.get("turns") or 0) + len(turns)
                    entry["session_id"] = validated_session_id
                    self._ingest_turns(
                        validated_session_id, turns, int(entry["turns"]) - len(turns)
                    )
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
            from .validation import validate_session_id

            session_id = validate_session_id(session_id)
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
        return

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
                    store,
                    session_id,
                    atoms.get("atoms") or [],
                    atoms.get("open_loops") or [],
                    agent="transcript-watch",
                    trust="transcript",
                )
        except Exception:
            pass
