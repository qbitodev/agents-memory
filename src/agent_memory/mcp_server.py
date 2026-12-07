"""MCP Server (stdio) exposing the Agent Memory tools."""

from __future__ import annotations

import atexit
import contextlib
import json
import os
from pathlib import Path
from typing import Any, Final, Literal

from mcp.server.mcpserver import MCPServer as _MCPServerClass

from agent_memory.disclosure import (
    DISCLOSURE_TIERS,
    DisclosureError,
    parse_disclosure_tier,
    project_record,
    project_search_results,
)
from agent_memory.engine import MemoryEngine
from agent_memory.ttl import TTLValidationError

mcp = _MCPServerClass("agent-memory")


_ENGINE_CACHE: tuple[tuple[str, str, str, str], MemoryEngine] | None = None


def _env_key() -> tuple[str, str, str, str]:
    raw_cwd = os.environ.get("AGENT_MEMORY_CWD") or os.getcwd()
    try:
        resolved_cwd = str(Path(raw_cwd).resolve())
    except OSError:
        resolved_cwd = str(raw_cwd)
    return (
        resolved_cwd,
        os.environ.get("AGENT_MEMORY_PROJECT_DIR") or "",
        os.environ.get("AGENT_MEMORY_GLOBAL_DIR") or "",
        os.environ.get("AGENT_MEMORY_FLAGS") or "",
    )


def _stores_usable(eng: MemoryEngine) -> bool:
    for store in eng.active_stores():
        if not store.scope_dir.is_dir() or not store.db_path.is_file():
            return False
        try:
            store.conn.execute("SELECT 1")
        except Exception:
            return False
    return True


def reset_engine_cache() -> None:
    """Close and clear the cached MCP MemoryEngine instance."""
    global _ENGINE_CACHE
    if _ENGINE_CACHE is not None:
        _old_key, old_eng = _ENGINE_CACHE
        _ENGINE_CACHE = None
        for store in old_eng.active_stores():
            with contextlib.suppress(Exception):
                store.close()


atexit.register(reset_engine_cache)


def _engine() -> MemoryEngine:
    global _ENGINE_CACHE
    key = _env_key()
    if _ENGINE_CACHE is not None:
        cached_key, cached_eng = _ENGINE_CACHE
        if cached_key == key and _stores_usable(cached_eng):
            return cached_eng
        reset_engine_cache()
    cwd = os.environ.get("AGENT_MEMORY_CWD") or None
    eng = MemoryEngine(cwd=cwd)
    _ENGINE_CACHE = (key, eng)
    return eng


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
    tier: str | None = None,
    filters: dict[str, Any] | list[Any] | str | None = None,
    category: str | None = None,
    min_coverage: float | None = None,
) -> str:
    """Hybrid search across project and global agent memories (FTS5 + local vectors + entity graph). ``category`` scopes the search to one category subtree (``auth`` covers ``auth/oauth``) and is resolved before ranking; an unknown path matches nothing. ``min_coverage`` (0-1) abstains from results covering less than that fraction of the query's terms."""
    try:
        tier_value = parse_disclosure_tier(tier)
    except DisclosureError as exc:
        return json.dumps(
            {
                "ok": False,
                "error": exc.code,
                "tier": tier,
                "allowed": list(DISCLOSURE_TIERS),
            }
        )
    eng = _engine()
    try:
        results = eng.search(
            query=query,
            type_filter=type,
            scope=scope,
            limit=limit,
            as_of=as_of,
            include_archived=include_archived,
            filters=filters,
            category=category,
            min_coverage=min_coverage,
        )
    except ValueError as exc:
        return json.dumps({"ok": False, "error": "invalid_search_input", "detail": str(exc)})
    if not results:
        if min_coverage is not None:
            return "No relevant memories found (abstained)."
        return "No matching memories found."
    if tier_value is not None:
        return json.dumps(project_search_results(results, tier_value), indent=2, default=str)
    return format_search_output(eng, results)


@mcp.tool()
def memory_recall(
    entity: str = "",
    limit: int = 20,
    drill_down_id: str | None = None,
    context_turns: int = 2,
    tier: str | None = None,
    memory_content: bool = False,
    start_line: int | None = None,
    end_line: int | None = None,
    scope: Literal["project", "global", "all"] | None = None,
) -> str:
    """Retrieve active memories for an entity, or explicitly slice one memory's content, or drill into raw L0 transcript turns."""
    try:
        tier_value = parse_disclosure_tier(tier)
    except DisclosureError as exc:
        return json.dumps(
            {
                "ok": False,
                "error": exc.code,
                "tier": tier,
                "allowed": list(DISCLOSURE_TIERS),
            }
        )
    eng = _engine()
    if memory_content:
        if not drill_down_id:
            return json.dumps({"ok": False, "error": "missing_id"})
        sliced = eng.slice_memory(
            drill_down_id,
            start_line=start_line,
            end_line=end_line,
            scope=scope,
        )
        return json.dumps(sliced, indent=2, default=str)
    if start_line is not None or end_line is not None:
        return json.dumps(
            {
                "ok": False,
                "error": "memory_content_required",
                "detail": "set memory_content=true with drill_down_id to slice memory content",
            }
        )
    if drill_down_id:
        dd = eng.drill_down(drill_down_id, context_turns=context_turns, scope=scope)
        if dd is None:
            return json.dumps({"id": drill_down_id, "error": "not_found"})
        return json.dumps(dd, indent=2, default=str)
    if not entity:
        return json.dumps({"ok": False, "error": "entity_required"})
    res = eng.recall(entity=entity, limit=limit, tier=tier_value, scope=scope)
    if not res["records"]:
        return f"No active memories found for entity '{entity}'."
    if tier_value is not None:
        return json.dumps(
            {
                "entity": res["entity"],
                "related_entities": res["related_entities"],
                "stale_warnings": res.get("stale_warnings", []),
                "records": [project_record(r, tier_value) for r in res["records"]],
            },
            indent=2,
            default=str,
        )
    rel = ", ".join(res["related_entities"]) if res["related_entities"] else "none"
    return f"Related entities: {rel}\n\n{res['formatted']}"


@mcp.tool()
def memory_add(
    content: str,
    type: Literal["semantic", "episodic", "procedural"] = "semantic",
    scope: Literal["project", "global"] = "project",
    confidence: Literal["user-stated", "agent-inferred", "verified"] = "user-stated",
    entities: list[str] | None = None,
    categories: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    expires_at: str | None = None,
    ttl_policy: str | None = None,
    session_id: str = "mcp",
    agent: str = "mcp",
    trust: Literal["user", "verified_agent"] = "user",
    allow_duplicate: bool = False,
) -> str:
    """Explicitly store a memory record. An active memory with identical content (whitespace/case-insensitive) in the same scope and type is reused and returned with ``duplicate: true`` unless ``allow_duplicate`` is set (user-stated indexes as verified; agent-inferred indexes as provisional or stages skills). ``trust`` (user or verified_agent) is a provenance claim, not authentication, and never bypasses poisoning scanning: scanner-positive payloads are returned with status ``staged``."""
    eng = _engine()
    duplicate = (
        None
        if allow_duplicate
        else eng.find_duplicate(
            content, type=type, scope=scope, expires_at=expires_at, ttl_policy=ttl_policy
        )
    )
    try:
        rec = duplicate or eng.add(
            content=content,
            type=type,
            scope=scope,
            confidence=confidence,
            entities=entities,
            categories=categories,
            metadata=metadata,
            expires_at=expires_at,
            ttl_policy=ttl_policy,
            session_id=session_id,
            agent=agent,
            trust=trust,
        )
    except TTLValidationError as exc:
        return json.dumps(exc.as_result())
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
            "duplicate": duplicate is not None,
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
    categories: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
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
        body=body,
        entities=entities,
        categories=categories,
        metadata=metadata,
        reason=reason,
        actor=actor,
        session_id=session_id,
        agent=agent,
        trust=trust,
    )
    return json.dumps(result, indent=2, default=str)


@mcp.tool()
def memory_forget(id: str, reason: str | None = None) -> str:
    """Delete a memory record by ID from both the markdown store and SQLite index, appending a content-free erasure receipt to receipts/erasures.jsonl."""
    eng = _engine()
    return json.dumps(eng.erase(id, reason=reason, agent="mcp"))


@mcp.tool()
def memory_stats(scope: Literal["project", "global", "all"] = "all", stale_days: int = 90) -> str:
    """Read-only vault statistics per scope: counts by type/level/status/top-level category, expired/stale/staged health counts, near_duplicates (active pairs at the L2 merge Jaccard threshold), and recall telemetry (used/ignored/harmful, used_rate)."""
    try:
        return json.dumps(_engine().stats(scope, stale_days=stale_days), indent=2)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": "invalid_input", "detail": str(exc)})


@mcp.tool()
def memory_export(scope: Literal["project", "global", "all"] = "all") -> str:
    """Return a redacted JSONL bundle (header line + one memory per line) of eligible memories."""
    try:
        return _engine().export_bundle(scope)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": "invalid_input", "detail": str(exc)})


@mcp.tool()
def memory_import(bundle: str, scope: Literal["project", "global"] | None = None) -> str:
    """Re-add memories from a JSONL bundle produced by ``memory_export``. Every entry goes through the normal add path (redaction, ingress scanning, exact-duplicate collapse) with ``untrusted`` provenance; ``scope`` overrides each entry's scope."""
    try:
        result = _engine().import_bundle(bundle, scope=scope)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": "invalid_bundle", "detail": str(exc)})
    return json.dumps(result, indent=2)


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
def memory_edit(
    target: str,
    summary: str | None = None,
    body: str | None = None,
    entities: list[str] | None = None,
    categories: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    scope: Literal["project", "global"] | None = None,
    reason: str = "",
    actor: str = "user",
    session_id: str = "mcp",
    agent: str = "mcp",
    trust: Literal["user", "verified_agent"] = "user",
) -> str:
    """Patch an existing memory record: summary, body, entities, categories and/or metadata.

    Omitted fields keep their current value. The target is resolved exactly like
    ``memory_correct`` (exact ID, or a query matching exactly one eligible
    record); ambiguous queries and cross-scope ID collisions fail without
    mutation. Verified/core/suspicious targets become pending proposals for
    ``memory_review`` instead of changing approved content. ``trust`` never
    upgrades the target's provenance.
    """
    eng = _engine()
    result = eng.correct(
        target=target,
        mode="amend",
        scope=scope,
        summary=summary,
        body=body,
        entities=entities,
        categories=categories,
        metadata=metadata,
        reason=reason,
        actor=actor,
        session_id=session_id,
        agent=agent,
        trust=trust,
    )
    return json.dumps(result, indent=2, default=str)


@mcp.tool()
def memory_search_replace(
    target: str,
    search_pattern: str,
    replace_text: str,
    scope: Literal["project", "global"] | None = None,
    reason: str = "",
    actor: str = "user",
    session_id: str = "mcp",
    agent: str = "mcp",
    trust: Literal["user", "verified_agent"] = "user",
) -> str:
    """Find and replace a literal pattern inside the body of one memory record.

    Every occurrence of ``search_pattern`` in the body is replaced by
    ``replace_text``; the record keeps its ID and gains one canonical
    revision. The target is resolved exactly like ``memory_correct``. A
    pattern that does not occur in the body changes nothing and is reported
    as ``pattern_not_found``.
    """
    if not str(search_pattern):
        return json.dumps({"ok": False, "error": "empty_pattern", "target": target})
    eng = _engine()
    result = eng.search_replace(
        target=target,
        search_pattern=search_pattern,
        replace_text=replace_text,
        scope=scope,
        reason=reason,
        actor=actor,
        session_id=session_id,
        agent=agent,
        trust=trust,
    )
    return json.dumps(result, indent=2, default=str)


@mcp.tool()
def memory_grep(
    pattern: str,
    scope: Literal["project", "global", "all"] | None = None,
    regex: bool = False,
    ignore_case: bool = False,
    context: int = 0,
    limit: int = 200,
) -> str:
    """Search canonical memory Markdown for a literal (or regex) pattern.

    Unlike ``memory_search`` this reads the Markdown files on disk instead of
    the derived index: no ranking, no embeddings, no eligibility filtering, and
    a scope that was never synced is still searched. Matched lines are redacted
    before they are returned, and ``truncated`` reports whether the ``limit``
    cap was reached.
    """
    eng = _engine()
    result = eng.grep(
        pattern,
        scope=scope or "all",
        regex=regex,
        ignore_case=ignore_case,
        limit=limit,
        context=context,
    )
    return json.dumps(result, indent=2, default=str)


_QUARANTINE_WITHHELD: Final = ("summary", "transcript_turn", "drill_down")


@mcp.tool()
def memory_explain(id: str) -> str:
    """Explain one memory: provenance, security findings, supersession chain, recall counts, heat, staleness and the source transcript turn. For a quarantined record the summary and transcript excerpts are withheld so a poisoned payload never reaches the agent context."""
    info = _engine().explain(id)
    if info is None:
        return json.dumps({"id": id, "error": "not_found"})
    if info.get("quarantined"):
        info = {k: v for k, v in info.items() if k not in _QUARANTINE_WITHHELD}
        info["withheld"] = list(_QUARANTINE_WITHHELD)
    return json.dumps(info, indent=2, default=str)


@mcp.tool()
def memory_graph(
    id: str | None = None,
    scope: Literal["project", "global", "all"] = "all",
    direction: Literal["in", "out", "both"] = "both",
) -> str:
    """Inspect derived memory-link edges (read-only): with ``id``, that record's scoped edges in ``direction`` plus automatic neighbors and dangling authored links; without it, a scope-wide summary."""
    eng = _engine()
    result = eng.graph(id, scope=scope, direction=direction)
    for node in result.get("nodes", []):
        # Staged nodes are unapproved; their text must not reach the agent context.
        if node.get("status") == "staged":
            node.pop("summary", None)
            node["withheld"] = ["summary"]
    return json.dumps(result, indent=2, default=str)


@mcp.tool()
def memory_categories(
    prefix: str | None = None, scope: Literal["project", "global", "all"] = "all"
) -> str:
    """List the category tree (optionally the subtree under ``prefix``) with direct and subtree record counts. Read-only."""
    result = _engine().categories(prefix, scope=scope)
    return json.dumps(result, indent=2, default=str)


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
        if isinstance(atoms_json, str):
            try:
                parsed_atoms = json.loads(atoms_json)
            except ValueError as exc:
                return json.dumps({"ok": False, "error": "invalid_atoms_json", "detail": str(exc)})
        else:
            parsed_atoms = atoms_json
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
    scope: Literal["project", "global"] | None = None,
) -> str:
    """List, approve, or reject pending candidate memories in staging/ or pending same-ID amendment proposals."""
    eng = _engine()
    result = eng.review(action=action, memory_id=id, promote_to_core=promote_to_core, scope=scope)
    return json.dumps(result, indent=2, default=str)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
