"""MCP Server (stdio) exposing the 8 Agent Memory tools."""

from __future__ import annotations

import json
import os
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer as _MCPServerClass

from agent_memory.engine import MemoryEngine

mcp = _MCPServerClass("agent-memory")


def _engine() -> MemoryEngine:
    cwd = os.environ.get("AGENT_MEMORY_CWD") or None
    return MemoryEngine(cwd=cwd)


def format_search_output(eng: MemoryEngine, results: list[Any]) -> str:
    blocks = [r.record.format_for_injection(eng.config.project_name) for r in results]
    return "\n\n".join(blocks)


@mcp.tool()
def memory_search(
    query: str,
    type: str | None = None,
    scope: Literal["project", "global", "all"] | None = None,
    limit: int = 8,
    as_of: str | None = None,
    include_archived: bool = False,
) -> str:
    """Hybrid search across project and global agent memories (FTS5 + local vectors + entity graph)."""
    eng = _engine()
    results = eng.search(
        query=query,
        type_filter=type,
        scope=scope,
        limit=limit,
        as_of=as_of,
        include_archived=include_archived,
    )
    if not results:
        return "No matching memories found."
    return format_search_output(eng, results)


@mcp.tool()
def memory_recall(
    entity: str,
    limit: int = 20,
    drill_down_id: str | None = None,
    context_turns: int = 2,
) -> str:
    """Retrieve all active memories and 1-hop related entities for an entity (e.g. path:src/auth.py, topic:auth), or drill down into L0 transcript turns when drill_down_id is provided."""
    eng = _engine()
    if drill_down_id:
        dd = eng.drill_down(drill_down_id, context_turns=context_turns)
        if dd is None:
            return json.dumps({"id": drill_down_id, "error": "not_found"})
        return json.dumps(dd, indent=2, default=str)
    res = eng.recall(entity=entity, limit=limit)
    if not res["records"]:
        return f"No active memories found for entity '{entity}'."
    rel = ", ".join(res["related_entities"]) if res["related_entities"] else "none"
    return f"Related entities: {rel}\n\n{res['formatted']}"


@mcp.tool()
def memory_add(
    content: str,
    type: Literal["semantic", "episodic", "procedural"] = "semantic",
    scope: Literal["project", "global"] = "project",
    confidence: Literal["user-stated", "agent-inferred", "verified"] = "user-stated",
    entities: list[str] | None = None,
    session_id: str = "mcp",
    agent: str = "mcp",
    trust: Literal["user", "verified_agent"] = "user",
) -> str:
    """Explicitly store a memory record (user-stated indexes as verified; agent-inferred indexes as provisional or stages skills). ``trust`` (user or verified_agent) is a provenance claim, not authentication, and never bypasses poisoning scanning: scanner-positive payloads are returned with status ``staged``."""
    eng = _engine()
    rec = eng.add(
        content=content,
        type=type,
        scope=scope,
        confidence=confidence,
        entities=entities,
        session_id=session_id,
        agent=agent,
        trust=trust,
    )
    return json.dumps(
        {
            "id": rec.id,
            "type": rec.type,
            "status": rec.status,
            "scope": rec.scope,
            "rel_path": rec.rel_path,
            "trust": rec.source.trust,
            "quarantined": rec.is_quarantined,
            "security_findings": [dict(item) for item in (rec.security_findings or [])],
        },
        indent=2,
    )


@mcp.tool()
def memory_correct(
    target: str,
    content: str | None = None,
    mode: Literal["amend", "supersede"] = "amend",
    scope: Literal["project", "global"] | None = None,
    summary: str | None = None,
    body: str | None = None,
    entities: list[str] | None = None,
    reason: str = "",
    actor: str = "user",
    session_id: str = "mcp",
    agent: str = "mcp",
    trust: Literal["user", "verified_agent"] = "user",
) -> str:
    """Correct an existing memory by exact ID or uniquely resolving query. ``amend`` keeps the ID and appends canonical history; ``supersede`` creates a new ID and retires the predecessor only when the replacement is accepted. Ambiguous queries, cross-scope ID collisions and missing explicit project scopes fail without mutation. Verified/core/suspicious changes become pending proposals for ``memory_review``. ``trust`` never upgrades the target's provenance."""
    eng = _engine()
    result = eng.correct(
        target=target,
        content=content,
        mode=mode,
        scope=scope,
        summary=summary,
        body=body or "",
        entities=entities,
        reason=reason,
        actor=actor,
        session_id=session_id,
        agent=agent,
        trust=trust,
    )
    return json.dumps(result, indent=2, default=str)


@mcp.tool()
def memory_forget(id: str) -> str:
    """Delete a memory record by ID from both the markdown store and SQLite index."""
    eng = _engine()
    deleted = eng.forget(id)
    return json.dumps({"id": id, "deleted": deleted})


@mcp.tool()
def memory_dispute(id: str, reason: str) -> str:
    """Challenge an inaccurate or harmful memory -> demotes it immediately to staging for human review."""
    eng = _engine()
    rec = eng.dispute(id, reason=reason, session_id="mcp")
    if rec is None:
        return json.dumps({"id": id, "disputed": False, "error": "not_found"})
    return json.dumps(
        {
            "id": rec.id,
            "disputed": True,
            "status": rec.status,
            "rel_path": rec.rel_path,
            "reason": reason,
        },
        indent=2,
    )


@mcp.tool()
def memory_promote(
    id: str,
    to_scope: Literal["project", "global"] = "global",
    copy: bool = False,
) -> str:
    """Move or copy a memory record between project and global scopes."""
    eng = _engine()
    res = eng.promote(id, to_scope=to_scope, copy=copy)
    return json.dumps(res, indent=2)


@mcp.tool()
def memory_consolidate(
    session_id: str = "default",
    atoms: list[dict[str, Any]] | dict[str, Any] | None = None,
    atoms_json: str | dict[str, Any] | list[Any] | None = None,
    telemetry: list[dict[str, Any]] | None = None,
    open_loops: list[str] | None = None,
    agent: str = "mcp",
    scope: Literal["project", "global"] = "project",
) -> str:
    """Dual-mode L1 session consolidation. Call with no atoms to receive the extraction schema/prompt, or pass extracted atoms + telemetry to ingest them."""
    eng = _engine()
    parsed_atoms: Any = atoms
    if parsed_atoms is None and atoms_json:
        # MCP clients send JSON-encoded payloads as strings; the SDK pre-parses
        # those into objects before validation, so accept either form.
        parsed_atoms = json.loads(atoms_json) if isinstance(atoms_json, str) else atoms_json
    if isinstance(parsed_atoms, dict):
        if open_loops is None and "open_loops" in parsed_atoms:
            open_loops = parsed_atoms.get("open_loops")
        if telemetry is None and "telemetry" in parsed_atoms:
            telemetry = parsed_atoms.get("telemetry")
        parsed_atoms = parsed_atoms.get("atoms", [])
    result = eng.consolidate(
        session_id=session_id,
        atoms=parsed_atoms,
        telemetry=telemetry,
        open_loops=open_loops,
        scope=scope,
        agent=agent,
    )
    return json.dumps(result, indent=2, default=str)


@mcp.tool()
def memory_review(
    action: Literal["list", "approve", "reject"] = "list",
    id: str | None = None,
    promote_to_core: bool = False,
) -> str:
    """List, approve, or reject pending candidate memories in staging/ or pending same-ID amendment proposals."""
    eng = _engine()
    result = eng.review(action=action, memory_id=id, promote_to_core=promote_to_core)
    return json.dumps(result, indent=2, default=str)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
