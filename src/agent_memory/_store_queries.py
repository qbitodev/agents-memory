"""Scope-index record decoding, full-text and entity queries."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from .models import MemoryRecord, utc_now_iso

if TYPE_CHECKING:
    from .store import ScopeStore


# Recognised file extensions when scanning for paths. Conservative so that
# natural prose like "see bar.doc" still matches while "1.2.3" does not.
_PATH_PATTERN: re.Pattern[str] = re.compile(
    r"(?:"
    r"(?:~|\.{1,2})?/(?:[\w.\-]+/)+[\w.\-]+\.[A-Za-z]{1,5}"  # /-anchored paths
    r"|"
    r"(?<![\w/])(?:[\w.\-]+/)+[\w.\-]+\.[A-Za-z]{1,5}"  # relative/dotted paths
    r")"
)

_STRUCTURED_ENTITY: re.Pattern[str] = re.compile(
    r"\b(path|symbol|error|tool|repo|topic):([A-Za-z0-9_\-./]+)"
)

_SYMBOL_BACKTICK: re.Pattern[str] = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*)`")

# Error tokens: ClassNameError, ERR_xxxx, E12345.
_ERROR_PATTERN: re.Pattern[str] = re.compile(
    r"\b([A-Z][A-Za-z0-9_]*Error|ERR_[A-Z0-9_]+|E\d{4,5})\b"
)

# Shell / dev tool names commonly referenced in coding-agent transcripts.
# Sorted longest-first so the alternation prefers "docker compose" over
# "docker", "apt-get" over "apt", etc.
_TOOL_NAMES: tuple[str, ...] = tuple(
    sorted(
        {
            "git",
            "gh",
            "pytest",
            "unittest",
            "npm",
            "npx",
            "pnpm",
            "yarn",
            "pnpx",
            "docker",
            "docker-compose",
            "docker compose",
            "make",
            "cmake",
            "cargo",
            "go",
            "rustc",
            "python",
            "python3",
            "node",
            "deno",
            "bun",
            "bash",
            "sh",
            "zsh",
            "fish",
            "powershell",
            "curl",
            "wget",
            "ssh",
            "scp",
            "rsync",
            "tar",
            "kubectl",
            "helm",
            "terraform",
            "ansible",
            "systemctl",
            "journalctl",
            "apt",
            "apt-get",
            "brew",
            "yum",
            "dnf",
            "pacman",
            "pip",
            "uv",
            "poetry",
            "pipx",
            "ruff",
            "black",
            "mypy",
            "eslint",
            "prettier",
            "jest",
            "vitest",
            "ls",
            "cat",
            "grep",
            "rg",
            "fd",
            "find",
            "sed",
            "awk",
            "jq",
            "tmux",
            "screen",
            "htop",
            "top",
            "ps",
            "memory",
        },
        key=len,
        reverse=True,
    )
)
_TOOL_PATTERN: re.Pattern[str] = re.compile(
    r"(?<![\w\-./])(" + "|".join(re.escape(t) for t in _TOOL_NAMES) + r")(?![\w\-./])"
)

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "or",
        "a",
        "an",
        "of",
        "to",
        "for",
        "in",
        "on",
        "at",
        "by",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "as",
        "with",
        "from",
        "this",
        "that",
        "it",
        "its",
        "i",
        "you",
        "we",
        "they",
        "he",
        "she",
        "do",
        "does",
        "did",
        "have",
        "has",
        "had",
        "but",
        "if",
        "so",
        "not",
        "no",
        "yes",
        "can",
        "could",
        "should",
        "would",
        "will",
        "shall",
        "may",
        "might",
        "must",
        "than",
        "then",
        "there",
        "here",
        "what",
        "when",
        "where",
        "why",
        "how",
        "who",
        "which",
        "these",
        "those",
        "such",
        "into",
        "also",
        "any",
        "all",
        "each",
        "every",
        "some",
        "most",
        "more",
        "less",
        "much",
        "many",
        "few",
        "other",
        "another",
        "same",
        "about",
        "above",
        "below",
        "after",
        "before",
        "during",
        "until",
        "while",
        "between",
        "through",
        "use",
        "used",
        "using",
        "uses",
        "just",
        "only",
        "even",
        "still",
        "again",
        "once",
        "your",
        "our",
        "their",
        "his",
        "her",
        "make",
        "makes",
        "made",
    }
)


def tokenize_entities_and_terms(text: str) -> tuple[list[str], list[str]]:
    """Extract structured entities and normalised search tokens from ``text``.

    The function is intentionally regex-only (no model, no I/O) so it can run
    inside the hot retrieval path on every query.

    Returns:
        (entities, terms): entities are ``kind:value`` strings (for example
        ``path:src/auth/jwt.py`` or ``tool:git``); terms are lowercased
        alphanumeric tokens with English stop words filtered out.
    """
    if not text:
        return [], []

    entities: list[str] = []
    seen: set[str] = set()

    def add(ent: str) -> None:
        if ent and ent not in seen:
            seen.add(ent)
            entities.append(ent)

    # Explicit ``kind:value`` annotations in the input take priority — they
    # represent the user's (or caller's) intent and should override implicit
    # detection.
    for m in _STRUCTURED_ENTITY.finditer(text):
        add(f"{m.group(1)}:{m.group(2)}")

    for m in _PATH_PATTERN.finditer(text):
        candidate = m.group(0)
        # Reject version-like suffixes ("v1.2", "1.2.3") which the regex can
        # accidentally pick up. A trailing non-numeric extension is required.
        ext = candidate.rsplit(".", 1)[-1]
        if not ext or ext.isdigit():
            continue
        # Strip surrounding whitespace artifacts.
        candidate = candidate.strip(" \t\n,;\"'")
        add(f"path:{candidate}")

    for m in _SYMBOL_BACKTICK.finditer(text):
        add(f"symbol:{m.group(1)}")

    for m in _ERROR_PATTERN.finditer(text):
        add(f"error:{m.group(1)}")

    for m in _TOOL_PATTERN.finditer(text):
        add(f"tool:{m.group(1)}")

    terms: list[str] = []
    seen_terms: set[str] = set()
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9_\-]{2,}", text):
        word = m.group(0).lower()
        if word in _STOP_WORDS or word in seen_terms:
            continue
        seen_terms.add(word)
        terms.append(word)

    return entities, terms


def _fts_stem_prefix(token: str) -> str | None:
    """Return a safe >=3-char alphabetic stem for FTS5 prefix matching, or None."""
    low = token.lower()
    if not low.isalpha() or len(low) < 3 or low in _STOP_WORDS:
        return None
    for suffix in ("ation", "tion", "ing", "ied", "ies", "ed", "es", "s"):
        if low.endswith(suffix) and len(low) - len(suffix) >= 4:
            return low[: -len(suffix)]
    if low.endswith("s") and len(low) - 1 >= 3:
        return low[:-1]
    return low


def _sanitize_fts5(query: str) -> str:
    """Convert free-text into a safe FTS5 MATCH expression with stem prefixes.

    FTS5's MATCH parser treats ``AND`` / ``OR`` / ``NOT`` / ``NEAR`` as
    operators and unquoted tokens may be reinterpreted as column filters
    when they look like identifier references (e.g. ``-alpha`` triggers
    ``no such column: alpha``). Tokens are quoted literally, deduplicated
    case-insensitively, and expanded with safe morphological stem prefixes
    (``"stem"*``) for non-stopword alphabetic words.
    """
    if not query or not query.strip():
        return ""
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    if not tokens:
        return ""
    terms: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        low = tok.lower()
        if low in seen:
            continue
        seen.add(low)
        terms.append(f'"{tok}"')
        stem = _fts_stem_prefix(tok)
        if stem and stem not in _STOP_WORDS:
            pref = f'"{stem}"*'
            if stem != low:
                terms.extend([pref, pref])
            elif pref not in seen:
                seen.add(pref)
                terms.append(pref)
    return " OR ".join(terms)


def search_fts(
    self: ScopeStore,
    query: str,
    type_filter: str | None = None,
    limit: int = 30,
) -> list[tuple[MemoryRecord, float]]:
    """Full-text search over indexed memory content via FTS5 BM25.

    Archived and staged records are excluded by default, as are any
    records that have been superseded.
    """
    sanitized = _sanitize_fts5(query)
    if not sanitized:
        return []

    # ``bm25(memories_fts)`` returns a negative score (lower = better).
    # We negate so callers receive a higher-is-better float familiar
    # from common search-engine APIs.
    sql = """
        SELECT m.*, bm25(memories_fts) AS _score
        FROM memories_fts
        JOIN memories AS m ON m.id = memories_fts.id
        WHERE memories_fts MATCH ?
          AND m.status NOT IN ('archived', 'staged')
          AND m.superseded_by IS NULL
          {type_clause}
        ORDER BY _score ASC
        LIMIT ?
    """
    params: list[Any] = [sanitized]
    type_clause = ""
    if type_filter is not None:
        type_clause = "AND m.type = ?"
        params.append(type_filter)
    params.append(int(limit))

    rows = self.conn.execute(sql.format(type_clause=type_clause), params).fetchall()
    results: list[tuple[MemoryRecord, float]] = []
    for row in rows:
        score = -float(row["_score"])
        # ``Row`` supports both tuple-style and mapping-style access; copy
        # data into a plain tuple for ``_row_to_record``.
        rec = self._row_to_record(row)
        results.append((rec, score))
    return results


def get_related_entities(
    self: ScopeStore,
    entities: list[str],
    limit: int = 10,
) -> list[str]:
    """Return the top-``limit`` 1-hop neighbours of ``entities`` by weight."""
    if not entities:
        return []
    placeholders = ",".join("?" for _ in entities)
    rows = self.conn.execute(
        f"""
        SELECT entity_a, entity_b, weight FROM entity_graph
        WHERE entity_a IN ({placeholders}) OR entity_b IN ({placeholders})
        ORDER BY weight DESC
        LIMIT ?
        """,
        (*entities, *entities, int(limit)),
    ).fetchall()
    out: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for value in (row["entity_a"], row["entity_b"]):
            if value not in entities and value not in seen:
                seen.add(value)
                out.append(value)
                if len(out) >= limit:
                    return out
    return out


def row_to_record(
    row: sqlite3.Row | dict[str, Any] | None, *, entities: list[Any] | None = None
) -> MemoryRecord:
    if row is None:
        raise ValueError("row is None")
    # ``row`` may be a sqlite3.Row, which is both tuple- and map-like.
    data = {key: row[key] for key in row.keys()}
    if entities is not None:
        data["entities"] = entities
    return _record_from_data(data)


def _parse_json_list(raw: Any) -> list[Any]:
    if not raw or raw == "[]":
        return []
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _record_from_data(data: dict[str, Any]) -> MemoryRecord:
    from .models import MemorySource

    trigger = None
    if data.get("trigger_json"):
        try:
            trigger = json.loads(data["trigger_json"])
        except json.JSONDecodeError:
            trigger = None
    source = MemorySource.from_dict(json.loads(data.get("source") or "{}"))
    entities = _parse_json_list(data.get("entities"))
    categories = _parse_json_list(data.get("categories"))
    metadata_raw = data.get("metadata")
    metadata: dict[str, Any] = {}
    if isinstance(metadata_raw, str) and metadata_raw and metadata_raw != "{}":
        try:
            parsed_metadata = json.loads(metadata_raw)
        except (TypeError, json.JSONDecodeError):
            parsed_metadata = {}
        if isinstance(parsed_metadata, dict):
            metadata = dict(parsed_metadata)
    elif isinstance(metadata_raw, dict):
        metadata = dict(metadata_raw)
    extra_provenance = [
        item for item in _parse_json_list(data.get("extra_provenance")) if isinstance(item, dict)
    ]
    security_findings = [
        item for item in _parse_json_list(data.get("security_findings")) if isinstance(item, dict)
    ]
    security_scan_raw = data.get("security_scan")
    security_scan: dict[str, Any] | None = None
    if isinstance(security_scan_raw, str) and security_scan_raw:
        try:
            parsed_scan = json.loads(security_scan_raw)
        except json.JSONDecodeError:
            parsed_scan = None
        if isinstance(parsed_scan, dict):
            security_scan = parsed_scan
    elif isinstance(security_scan_raw, dict):
        security_scan = dict(security_scan_raw)
    revisions = [
        dict(item) for item in _parse_json_list(data.get("revisions")) if isinstance(item, dict)
    ]
    links: list[dict[str, Any]] = []
    for item in _parse_json_list(data.get("links")):
        if isinstance(item, dict):
            links.append(dict(item))
        elif isinstance(item, str):
            links.append({"target": item})
    evolution: list[dict[str, Any]] = []
    for item in _parse_json_list(data.get("evolution")):
        if isinstance(item, dict):
            evolution.append(dict(item))
        elif isinstance(item, str):
            evolution.append({"target": item})
    pending_raw = data.get("pending_amendment")
    pending_amendment: dict[str, Any] | None = None
    if isinstance(pending_raw, str) and pending_raw:
        try:
            parsed_pending = json.loads(pending_raw)
        except json.JSONDecodeError:
            parsed_pending = None
        if isinstance(parsed_pending, dict):
            pending_amendment = parsed_pending
    elif isinstance(pending_raw, dict):
        pending_amendment = dict(pending_raw)
    return MemoryRecord(
        id=data["id"],
        type=data["type"],
        summary=data["summary"],
        body=data.get("body") or "",
        level=data.get("level", "L1"),
        status=data.get("status", "provisional"),
        scope=data.get("scope", "project"),
        entities=[str(e) for e in entities],
        categories=[str(c) for c in categories],
        metadata=metadata,
        expires_at=data.get("expires_at"),
        source=source,
        created_at=data.get("created_at") or utc_now_iso(),
        last_recalled_at=data.get("last_recalled_at"),
        recall_count=int(data.get("recall_count") or 0),
        ignored_count=int(data.get("ignored_count") or 0),
        supersedes=data.get("supersedes"),
        superseded_by=data.get("superseded_by"),
        ttl_policy=data.get("ttl_policy", "permanent"),
        trigger=trigger,
        success_rate=data.get("success_rate"),
        version=int(data.get("version") or 1),
        extra_provenance=[dict(e) for e in extra_provenance if isinstance(e, dict)],
        security_findings=[dict(e) for e in security_findings if isinstance(e, dict)],
        security_scan=security_scan,
        rel_path=data.get("rel_path"),
        effective_from=data.get("effective_from"),
        effective_to=data.get("effective_to"),
        revisions=revisions,
        pending_amendment=pending_amendment,
        correction_kind=data.get("correction_kind"),
        links=links,
        evolution=evolution,
    )


def get_records(self: ScopeStore, memory_ids: Sequence[str]) -> dict[str, MemoryRecord]:
    """Fetch several records in one batched query, keyed by ID.

    Missing IDs are simply absent from the mapping. Graph expansion and
    inspection use this to recheck every endpoint without a per-neighbor
    SQLite round trip.
    """
    ordered = list(dict.fromkeys(str(memory_id) for memory_id in memory_ids if memory_id))
    if not ordered:
        return {}
    out: dict[str, MemoryRecord] = {}
    chunk = 500
    for start in range(0, len(ordered), chunk):
        batch = ordered[start : start + chunk]
        placeholders = ",".join("?" for _ in batch)
        rows = self.conn.execute(
            f"SELECT * FROM memories WHERE id IN ({placeholders})",
            tuple(batch),
        ).fetchall()
        for row in rows:
            record = self._row_to_record(row)
            out[record.id] = record
    return out


def list_records(
    self: ScopeStore,
    status: str | None = None,
    type: str | None = None,
    include_archived: bool = False,
    filters: Any = None,
    filter: Any = None,
) -> list[MemoryRecord]:
    if filter is not None and filters is None:
        filters = filter
    clauses: list[str] = []
    params: list[Any] = []
    if not include_archived:
        clauses.append("status != 'archived'")
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if type is not None:
        clauses.append("type = ?")
        params.append(type)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = self.conn.execute(
        f"SELECT * FROM memories{where} ORDER BY created_at DESC",
        tuple(params),
    ).fetchall()
    records = [self._row_to_record(row) for row in rows]
    if filters is not None:
        from .filters import matches

        records = [r for r in records if matches(r, filters)]
    return records


def list_ranking_records(self: ScopeStore) -> list[MemoryRecord]:
    """Return non-archived records, newest first, with only their ranking columns.

    Session-start ranking reads identity, text, entities, recall count and
    lifecycle fields (status, supersession, TTL, expiry) for every record
    but needs provenance and history only for the few it injects. These
    records leave the JSON-heavy columns (source, metadata, revisions,
    links, provenance, security) at their defaults: hydrate the selected
    IDs with :meth:`get_records` before formatting or returning them.
    """
    rows = self.conn.execute(
        "SELECT id, type, level, status, scope, summary, body, entities, created_at, "
        "recall_count, supersedes, superseded_by, ttl_policy, expires_at "
        "FROM memories WHERE status != 'archived' ORDER BY created_at DESC"
    ).fetchall()
    return [
        MemoryRecord(
            id=row["id"],
            type=row["type"],
            summary=row["summary"],
            body=row["body"] or "",
            level=row["level"],
            status=row["status"],
            scope=row["scope"],
            entities=[str(e) for e in _parse_json_list(row["entities"])],
            created_at=row["created_at"] or utc_now_iso(),
            recall_count=int(row["recall_count"] or 0),
            supersedes=row["supersedes"],
            superseded_by=row["superseded_by"],
            ttl_policy=row["ttl_policy"],
            expires_at=row["expires_at"],
        )
        for row in rows
    ]
