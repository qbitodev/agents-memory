"""Open-loop ingestion: working state plus the session's episodic summary.

Split out of ``consolidate`` so the ingestion gate stays a readable size. The
security rule lives here too: suspicious loop text is quarantined (staged with
findings) and never enters active working state or the session summary.
"""

from __future__ import annotations

import json
from typing import Any

from .eligibility import is_eligible
from .models import (
    MemoryRecord,
    MemorySource,
    SessionWorkingState,
    TrustLevel,
    generate_memory_id,
    utc_now_iso,
)
from .security import quarantine_texts, scan_texts


def save_open_loops(
    store: Any,
    session_id: str,
    open_loops: list[str],
    agent: str = "cli",
    trust: TrustLevel = "transcript",
) -> tuple[SessionWorkingState | None, list[str]]:
    """Persist open loops to working state, plus an episodic summary for the session.

    Loop text is scanned first. Suspicious loops never enter the active
    working state or the session summary; they are written as a staged
    quarantine record with findings for explicit review. Returns the saved
    working state (or ``None`` when no clean loops remain) and the quarantine
    record ids.
    """
    loops: list[str] = []
    for raw_loop in open_loops:
        s = str(raw_loop).strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    loops.extend(str(x).strip() for x in parsed if str(x).strip())
                    continue
            except json.JSONDecodeError:
                pass
        if s:
            loops.append(s)
    if not loops:
        return None, []
    clean_loops: list[str] = []
    suspicious_loops: list[str] = []
    for loop in loops:
        if scan_texts({"open_loop": loop}):
            suspicious_loops.append(loop)
        else:
            clean_loops.append(loop)
    quarantined: list[str] = []
    if suspicious_loops:
        staged = quarantine_texts(
            store,
            suspicious_loops,
            field="open_loop",
            trust=trust,
            agent=agent,
            session_id=session_id,
            summary=f"Quarantined open loops for session {session_id}",
        )
        if staged is not None:
            quarantined.append(staged.id)
    if not clean_loops:
        return None, quarantined
    state: SessionWorkingState | None = None
    try:
        existing = store.load_working_state(session_id)
    except Exception:
        existing = None
    base = existing if existing is not None else SessionWorkingState(session_id=session_id)
    base.open_loops = list(dict.fromkeys(list(base.open_loops) + clean_loops))[:10]
    base.updated_at = utc_now_iso()
    try:
        store.save_working_state(base)
        state = base
    except Exception:
        state = None
    try:
        existing_episodic = find_session_summary(store, session_id)
        body = "\n".join(f"- {loop}" for loop in clean_loops)
        if existing_episodic is None:
            store.upsert_record(
                MemoryRecord(
                    id=generate_memory_id(),
                    type="episodic",
                    summary=f"Open loops for session {session_id}",
                    body=body,
                    level="L1",
                    status="provisional",
                    source=MemorySource(agent=agent, session_id=session_id, trust=trust),
                    ttl_policy="30d",
                )
            )
        else:
            existing_episodic.body = body
            existing_episodic.version += 1
            store.upsert_record(existing_episodic)
    except Exception:
        pass
    return state, quarantined


def find_session_summary(store: Any, session_id: str) -> MemoryRecord | None:
    try:
        records = store.list_records(type="episodic", include_archived=False)
    except TypeError:
        records = store.list_records(type="episodic")
    except Exception:
        return None
    for record in records or []:
        if not isinstance(record, MemoryRecord):
            continue
        # Quarantine records are staged for review and must never be reused as
        # the active session summary (their summary also contains the session
        # id, so a loose substring match would overwrite them). Approved
        # records with historical findings remain eligible.
        if not is_eligible(record):
            continue
        if not (record.summary or "").lower().startswith("open loops"):
            continue
        if session_id in (record.summary or ""):
            return record
        if record.source is not None and getattr(record.source, "session_id", "") == session_id:
            return record
    return None
