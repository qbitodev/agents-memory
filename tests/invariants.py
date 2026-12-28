"""Reusable invariant oracle for the agent-memory store.

One call, :func:`assert_memory_invariants`, checks the seven core system laws
that the whole package depends on. It is deliberately *stateful-agnostic*: it
inspects the live SQLite index, the Markdown files on disk, and the retrieval
surface, and it works against an isolated temporary scope as well as the real
project store.

The laws:

**Law 1 - Markdown <-> SQLite bijection.** Every indexed record has an
existing Markdown file and a matching ``file_index`` row, and ``sync()`` is a
no-op (the index and the files agree). The derived category index holds exactly
the ancestor-expanded paths of the record's canonical categories, with the leaf
flag set only on the authored leaves, and no rows for unknown records.

**Law 2 - Index parity.** Every non-archived record is present in
``memories_fts`` (and in ``vector_embeddings`` when ``check_vector_parity`` is
on), and ``entity_graph`` carries no negative weights and no self-loops.

**Law 3 - Zero secret leakage.** Nothing that reaches disk or the index
contains an unredacted secret: ``core.md``, every ``.md`` under
``memories/`` and ``working/``, and every ``summary`` / ``body`` /
``entities`` value in ``memories`` and ``entity_graph``.

**Law 4 - Provenance and L3 staging uniqueness.** Every record carries a
non-empty ``source.agent`` and ``source.session_id``, and at most one
staged ``L3`` promotion candidate exists per ``supersedes`` source id.

**Law 5 - Retrieval and budget.** ``session_start(max_tokens=...)`` respects
its token budget, and ``search()`` never returns archived records nor a
staged L3 clone next to its own source record.

**Law 6 - Nonrecursive canonical revision history.** Stored revision
snapshots and pending amendment proposals never embed further history or
proposal state, and their validity intervals are well formed. This keeps a
rebuild linear and prevents historical bodies from nesting indefinitely.

**Law 7 - Derived link integrity.** Authored edges either resolve to an
existing same-scope record (``dangling = 0``) or are explicitly marked
dangling; automatic edges only connect eligible, distinct records with a
finite score at or above the threshold, carry effective backend metadata, are
limited to three per source, and never use a foreign embedding space.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_memory.categories import category_key, category_paths, normalize_categories
from agent_memory.engine import MemoryEngine
from agent_memory.memory_links import AUTOMATIC_LIMIT, AUTOMATIC_THRESHOLD, ORIGINS
from agent_memory.redaction import redact_secrets
from agent_memory.retrieval import estimate_tokens

__all__ = ["assert_memory_invariants", "collect_violations"]

_SYNC_ATTEMPTS = 3


def _row_source(source_raw: Any) -> dict[str, Any]:
    if isinstance(source_raw, dict):
        return source_raw
    if not source_raw:
        return {}
    try:
        parsed = json.loads(source_raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO timestamp for interval ordering (mixed precision safe)."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _json_dict(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _scope_violations(
    store: Any,
    check_vector_parity: bool,
) -> list[str]:
    """Return every law violation for a single scope (empty list == clean)."""
    out: list[str] = []
    conn = store.conn
    root = Path(store.scope_dir)

    def q(sql: str, params: tuple = ()) -> list[Any]:
        return conn.execute(sql, params).fetchall()

    # --- Law 1: Markdown <-> SQLite bijection ----------------------------
    indexed = q("SELECT id, rel_path, status FROM memories")
    file_index = {
        row[0]: row[3] for row in q("SELECT rel_path, mtime_ns, sha256, memory_id FROM file_index")
    }
    for memory_id, rel_path, _status in indexed:
        if not rel_path:
            out.append(f"L1: {memory_id} has no rel_path")
            continue
        if not (root / rel_path).is_file():
            out.append(f"L1: {memory_id} -> missing Markdown file {rel_path}")
        if rel_path not in file_index:
            out.append(f"L1: {memory_id} -> no file_index row for {rel_path}")
        elif file_index[rel_path] != memory_id:
            out.append(f"L1: {memory_id} -> file_index maps {rel_path} to {file_index[rel_path]}")

    # The derived category namespace is part of the bijection: it must hold the
    # ancestor expansion of canonical frontmatter and nothing else.
    known_ids = {row[0] for row in indexed}
    category_rows: dict[str, dict[str, int]] = {}
    for memory_id, path, leaf in q("SELECT memory_id, path, leaf FROM memory_categories"):
        if memory_id not in known_ids:
            out.append(f"L1: memory_categories row for unknown record {memory_id}")
            continue
        category_rows.setdefault(memory_id, {})[path] = int(leaf)
    for memory_id, categories_raw in q("SELECT id, categories FROM memories"):
        categories = _json_list(categories_raw)
        if not all(isinstance(item, str) for item in categories):
            out.append(f"L1: {memory_id} has a non-string category entry")
            continue
        expected = {path: 0 for path in category_paths(normalize_categories(categories))}
        for category in normalize_categories(categories):
            expected[category_key(category)] = 1
        actual = category_rows.get(memory_id, {})
        if actual != expected:
            missing = sorted(set(expected) - set(actual))
            stale = sorted(set(actual) - set(expected))
            detail = f"missing={missing} stale={stale}"
            if missing or stale:
                out.append(f"L1: {memory_id} category index drift ({detail})")
            else:
                flags = sorted(path for path, leaf in expected.items() if actual[path] != leaf)
                out.append(f"L1: {memory_id} category leaf flags differ on {flags}")

    # --- Law 2: index parity ---------------------------------------------
    non_archived = [row[0] for row in q("SELECT id FROM memories WHERE status != 'archived'")]
    fts_ids = {row[0] for row in q("SELECT id FROM memories_fts")}
    missing_fts = [mid for mid in non_archived if mid not in fts_ids]
    if missing_fts:
        out.append(f"L2: not in memories_fts: {missing_fts}")
    if check_vector_parity:
        vec_ids = {row[0] for row in q("SELECT memory_id FROM vector_embeddings")}
        missing_vec = [mid for mid in non_archived if mid not in vec_ids]
        if missing_vec:
            out.append(f"L2: not in vector_embeddings: {missing_vec}")
    for row in q("SELECT entity_a, entity_b, weight FROM entity_graph WHERE weight < 0"):
        out.append(f"L2: negative entity_graph weight {row[0]} <-> {row[1]} = {row[2]}")
    for row in q("SELECT entity_a, entity_b, weight FROM entity_graph WHERE entity_a = entity_b"):
        out.append(f"L2: entity_graph self-loop on {row[0]}")

    # --- Law 3: zero secret leakage --------------------------------------
    for path in sorted(root.rglob("*.md")):
        if "memories" not in path.parts and "working" not in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if redact_secrets(text) != text:
            out.append(f"L3: unredacted secret in {path.relative_to(root)}")
    for memory_id, summary, body, entities in q("SELECT id, summary, body, entities FROM memories"):
        for field, value in (("summary", summary), ("body", body), ("entities", entities)):
            if value and redact_secrets(value) != value:
                out.append(f"L3: unredacted secret in memories.{field} of {memory_id}")
    for row in q("SELECT entity_a, entity_b FROM entity_graph"):
        for value in row:
            if value and redact_secrets(value) != value:
                out.append(f"L3: unredacted secret in entity_graph value {value!r}")

    # --- Law 4: provenance and L3 staging uniqueness ----------------------
    for memory_id, source_raw in q("SELECT id, source FROM memories"):
        source = _row_source(source_raw)
        if not str(source.get("agent") or "").strip():
            out.append(f"L4: {memory_id} has empty source.agent")
        if not str(source.get("session_id") or "").strip():
            out.append(f"L4: {memory_id} has empty source.session_id")
    for row in q(
        "SELECT supersedes, COUNT(*) FROM memories "
        "WHERE level = 'L3' AND status = 'staged' AND supersedes IS NOT NULL "
        "GROUP BY supersedes HAVING COUNT(*) > 1"
    ):
        out.append(f"L4: {row[1]} staged L3 candidates supersede {row[0]}")

    # --- Law 6: nonrecursive revision/proposal history --------------------
    for memory_id, revisions_raw, pending_raw, created_at, eff_from, eff_to in q(
        "SELECT id, revisions, pending_amendment, created_at, effective_from, "
        "effective_to FROM memories"
    ):
        revisions = _json_list(revisions_raw)
        for index, revision in enumerate(revisions):
            if not isinstance(revision, dict):
                out.append(f"L6: {memory_id} revision {index} is not an object")
                continue
            if "revisions" in revision or "pending_amendment" in revision:
                out.append(f"L6: {memory_id} revision {index} embeds recursive history")
            start = _parse_timestamp(revision.get("effective_from") or created_at)
            end = _parse_timestamp(revision.get("effective_to"))
            if start is not None and end is not None and end < start:
                out.append(f"L6: {memory_id} revision {index} interval ends before it starts")
        # As-of selection relies on a well-formed current interval, and on the
        # newest snapshot closing exactly where the current revision starts.
        current_start = _parse_timestamp(eff_from or created_at)
        current_end = _parse_timestamp(eff_to)
        if current_start is not None and current_end is not None and current_end < current_start:
            out.append(f"L6: {memory_id} current interval ends before it starts")
        if revisions and current_start is not None:
            newest = revisions[-1]
            if isinstance(newest, dict):
                newest_end = _parse_timestamp(newest.get("effective_to"))
                if newest_end is not None and newest_end != current_start:
                    out.append(f"L6: {memory_id} newest revision does not meet current activation")
        pending = _json_dict(pending_raw)
        if pending is not None and ("revisions" in pending or "pending_amendment" in pending):
            out.append(f"L6: {memory_id} pending proposal embeds recursive history")

    return out


def _link_violations(store: Any) -> list[str]:
    """Law 7: derived explicit/automatic edges stay coherent and scoped."""
    out: list[str] = []
    rows = store.conn.execute("SELECT id, status, superseded_by FROM memories").fetchall()
    status = {row[0]: row[1] for row in rows}
    eligible = {row[0] for row in rows if row[1] not in ("archived", "staged") and not row[2]}
    space = store.current_embedding_space()
    current_key = space.key if space is not None else None
    automatic_counts: dict[str, int] = {}
    for row in store.conn.execute(
        "SELECT source_id, target_id, relation, origin, score, backend, space_key, dangling "
        "FROM memory_links"
    ):
        source, target, relation, origin, score, backend, space_key, dangling = row
        if origin not in ORIGINS:
            out.append(f"L7: unknown link origin {origin!r}")
            continue
        if not relation:
            out.append(f"L7: {source} -> {target} ({origin}) has an empty relation")
        if source not in status:
            out.append(f"L7: derived edge has missing source {source}")
            continue
        if origin == "automatic":
            automatic_counts[source] = automatic_counts.get(source, 0) + 1
            if dangling:
                out.append(f"L7: automatic edge {source} -> {target} is marked dangling")
            if target == source:
                out.append(f"L7: automatic self-loop on {source}")
            if target not in status:
                out.append(f"L7: automatic edge targets missing record {target}")
            elif source not in eligible or target not in eligible:
                out.append(f"L7: automatic edge connects ineligible {source} -> {target}")
            if score is None or not math.isfinite(float(score)):
                out.append(f"L7: automatic edge {source} -> {target} has an unusable score")
            elif not (AUTOMATIC_THRESHOLD <= float(score) <= 1.0 + 1e-9):
                out.append(f"L7: automatic edge {source} -> {target} score {score} out of range")
            if not backend:
                out.append(f"L7: automatic edge {source} -> {target} has no backend metadata")
            if current_key is None:
                out.append(f"L7: automatic edge {source} -> {target} without an embedding space")
            elif space_key != current_key:
                out.append(
                    f"L7: automatic edge {source} -> {target} uses a foreign embedding space"
                )
        else:
            if dangling and target in status:
                out.append(f"L7: authored edge {source} -> {target} is dangling but resolvable")
            if not dangling and target not in status:
                out.append(f"L7: authored edge {source} -> {target} does not resolve")
    for source, count in automatic_counts.items():
        if count > AUTOMATIC_LIMIT:
            out.append(f"L7: {source} has {count} automatic neighbors (limit {AUTOMATIC_LIMIT})")
    return out


def _sync_violations(store: Any) -> list[str]:
    """``sync()`` must converge to a no-op.

    A concurrent writer can be caught between writing a Markdown file and
    committing its index row, so a single non-converging pass is retried
    before it is reported. A genuinely broken sync never converges and is
    still reported.
    """
    for _ in range(_SYNC_ATTEMPTS):
        result = store.sync()
        added = int(result.get("added", 0))
        updated = int(result.get("updated", 0))
        removed = int(result.get("removed", 0))
        if added == 0 and updated == 0 and removed == 0:
            return []
    return [
        f"L1: sync() is not a no-op after {_SYNC_ATTEMPTS} attempts: "
        f"added={added} updated={updated} removed={removed}"
    ]


def _retrieval_violations(engine: MemoryEngine) -> list[str]:
    """Law 5: retrieval honours the budget and never leaks filtered records."""
    out: list[str] = []
    budget = 300
    try:
        bundle = engine.session_start(max_tokens=budget)
    except Exception as exc:  # pragma: no cover - surfaced as a violation
        return [f"L5: session_start raised {type(exc).__name__}: {exc}"]
    text = bundle.get("text") or ""
    used = estimate_tokens(text)
    if used > budget:
        out.append(f"L5: session_start bundle uses {used} tokens, budget is {budget}")

    try:
        results = engine.search("memory", limit=10)
    except Exception as exc:  # pragma: no cover - surfaced as a violation
        return out + [f"L5: search raised {type(exc).__name__}: {exc}"]

    for result in results:
        record = result.record
        if record.status == "archived":
            out.append(f"L5: search returned archived record {record.id}")
        if record.status == "staged" and record.level == "L3" and record.supersedes:
            out.append(
                f"L5: search returned staged L3 clone {record.id} (supersedes {record.supersedes})"
            )
    return out


def collect_violations(
    engine: MemoryEngine,
    *,
    check_vector_parity: bool = True,
) -> list[str]:
    """Return every invariant violation across all of the engine's scopes."""
    violations: list[str] = []
    seen: set[int] = set()
    for store in engine.active_stores():
        key = id(store.conn)
        if key in seen:
            continue
        seen.add(key)
        violations.extend(_scope_violations(store, check_vector_parity))
        violations.extend(_sync_violations(store))
        violations.extend(_link_violations(store))
    violations.extend(_retrieval_violations(engine))
    return violations


def assert_memory_invariants(
    engine: MemoryEngine,
    *,
    check_vector_parity: bool = True,
) -> None:
    """Assert every core system law for ``engine``'s scopes.

    Args:
        engine: the engine whose stores are inspected.
        check_vector_parity: when True, every non-archived record must also
            have a ``vector_embeddings`` row. Turn it off for scopes that
            legitimately predate embedding support (legacy rows).

    Raises:
        AssertionError: with every violation collected, not just the first.
    """
    violations = collect_violations(engine, check_vector_parity=check_vector_parity)
    if violations:
        listing = "\n".join(f"  - {item}" for item in violations)
        raise AssertionError(f"{len(violations)} invariant violation(s):\n{listing}")
