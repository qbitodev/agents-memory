"""Hybrid retrieval: query understanding, multi-channel search, RRF + rerank."""

from __future__ import annotations

import hashlib
import math
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .categories import category_key
from .category_index import category_subtree_ids
from .config import RetrievalConfig
from .disclosure import DisclosureTier, format_memory_record
from .eligibility import is_eligible
from .embedding_preparation import prepare_query_embedding
from .embeddings import EmbeddingProvider, get_embedding_provider
from .history import parse_timestamp, select_revision
from .link_retrieval import LINK_SEED_LIMIT, select_link_expansion
from .models import MemoryRecord, SearchResult, SessionWorkingState

if TYPE_CHECKING:  # pragma: no cover - type-only, avoids store import at runtime
    from .store import ScopeStore

TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+")
# Structured entity tags: ``path:src/store.py``, ``repo:agent-memory``,
# ``error:ValueError``, ``topic:...``. The lookahead terminates a value at
# punctuation that cannot legally appear inside an identifier-ish value.
ENTITY_TAG_RE = re.compile(
    r"\b(path|repo|error|topic|symbol|tool|file|module|package)\s*[:=]\s*"
    r"([A-Za-z0-9_./@#:+\-\[\]$().,~]+?)\s*(?=[,;)\]\s?!]|$)",
    re.IGNORECASE,
)
PATH_HINT_RE = re.compile(r"(?:^|[\s'\"])([\w./-]+(?:/[A-Za-z0-9_.-]+)+)(?:[\s'\"]|$)")
QUOTED_RE = re.compile(r'"([^"]+)"|\'([^\']+)\'')
ERROR_CODE_RE = re.compile(r"\b([A-Z][A-Za-z]+(?:Error|Exception|Warning))\b|\b(E[A-Z0-9]{3,})\b")

_INTENT_RULES: list[tuple[str, list[str]]] = [
    (
        "procedural",
        [
            "how do i",
            "how to",
            "how can i",
            "what's the command",
            "steps",
            "run the",
            "deploy",
            "install",
            "configure",
            "set up",
            "setup",
            "fix the",
            "debug",
            "debugging",
            "build the",
            "test the",
            "invoke",
            "execute",
            "restart",
            "rollback",
            "migrate",
            "cli command",
        ],
    ),
    (
        "episodic",
        [
            "yesterday",
            "last week",
            "last time",
            "last session",
            "previously",
            "earlier",
            "recently",
            "when did",
            "what did i",
            "remember when",
            "last month",
            "ago",
            "in the meeting",
            "earlier today",
            "history",
        ],
    ),
    (
        "semantic",
        [
            "what is",
            "what are",
            "what does",
            "why does",
            "why is",
            "why do",
            "explain",
            "difference between",
            "describe",
            "architecture of",
            "does the",
            "definition",
            "overview of",
            "how does",
            "who owns",
        ],
    ),
]

_TYPE_PRIORS: dict[str, dict[str, float]] = {
    "procedural": {"procedural": 1.25, "semantic": 0.90, "episodic": 0.90},
    "episodic": {"episodic": 1.25, "semantic": 0.90, "procedural": 0.90},
    "semantic": {"semantic": 1.25, "procedural": 1.00, "episodic": 0.90},
    "general": {"semantic": 1.00, "episodic": 1.00, "procedural": 1.00},
}

_STATUS_WEIGHTS: dict[str, float] = {
    "verified": 1.10,
    "provisional": 1.00,
    "staged": 0.60,
    "archived": 0.40,
}

_SCOPE_BOOST: dict[str, float] = {"project": 1.15, "global": 1.00}

RECENCY_LAMBDA_DAYS = 365.0
STOPWORDS = frozenset(
    """a an and are as at be by for from has have in is it its of on or that the
    to was were will with this these those i me my we our you your not no do does
    did can could should would about into over under again more most some such only
    own same so than too very s t just don now""".split()
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_iso(value: str | None) -> datetime | None:
    return parse_timestamp(value)


def _created_timestamp(record: MemoryRecord) -> float:
    parsed = _parse_iso(record.created_at)
    return parsed.timestamp() if parsed is not None else 0.0


def _parse_as_of(value: str | None) -> datetime | None:
    """Parse an ``as_of`` point-in-time string (ISO timestamp or ``YYYY-MM-DD``)."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) == 10 and "T" not in text and "t" not in text and " " not in text:
        parsed = _parse_iso(f"{text}T23:59:59+00:00")
    else:
        parsed = _parse_iso(text)
    if parsed is None:
        raise ValueError(
            f"Invalid --as-of timestamp: {value!r}. Expected ISO-8601 date (YYYY-MM-DD) or timestamp."
        )
    return parsed


def _days_since(created_at: str | None, now: datetime | None = None) -> float:
    parsed = _parse_iso(created_at)
    if parsed is None:
        return 0.0
    current = now or _utc_now()
    return max(0.0, (current - parsed).total_seconds() / 86400.0)


def _norm_token(token: str) -> str:
    return token.strip().lower().strip("._-")


def estimate_tokens(text: str) -> int:
    """Rough deterministic token estimate (~4 chars/token, min 1)."""
    return max(1, math.ceil(len(text) / 4))


def query_channel_weights(token_count: int, *, has_vectors: bool = True) -> tuple[float, float]:
    """Return ``(lexical_weight, vector_weight)`` for RRF channel fusion.

    Short identifier/keyword queries (``<= 2`` non-stopword tokens) emphasize
    exact lexical matching; longer natural-language queries emphasize dense
    vector similarity when a vector leg is active. When no vector leg is
    present, lexical weight remains ``1.0`` so single-channel RRF scores are
    unchanged.
    """
    if not has_vectors:
        return (1.0, 0.0)
    if token_count <= 2:
        return (1.15, 0.85)
    return (0.90, 1.10)


def understand_query(query: str) -> dict[str, Any]:
    """Extract structured entities, search tokens, and intent from a query.

    Returns ``{"query", "entities", "tokens", "quoted", "intent", "type_hint"}``
    where ``entities`` lists surfaced ``path:...``/``repo:...``/``error:...``/
    ``topic:...`` markers plus detected file paths and error codes, ``tokens``
    holds normalized non-stopword search tokens, and ``intent`` is one of
    ``"procedural"``, ``"episodic"``, ``"semantic"``, or ``"general"``.
    """
    raw = query or ""
    lowered = raw.lower()
    entities: list[str] = []
    seen: set[str] = set()

    def _push(entity: str) -> None:
        value = entity.strip().strip("'\"").strip()
        if value and value.lower() not in seen:
            seen.add(value.lower())
            entities.append(value)

    for match in ENTITY_TAG_RE.finditer(raw):
        _push(f"{match.group(1).lower()}:{match.group(2).strip()}")

    for match in PATH_HINT_RE.finditer(raw):
        _push(f"path:{match.group(1).strip()}")

    for match in ERROR_CODE_RE.finditer(raw):
        _push(f"error:{match.group(1) or match.group(2)}")

    quoted: list[str] = []
    for match in QUOTED_RE.finditer(raw):
        phrase = (match.group(1) or match.group(2) or "").strip()
        if phrase:
            quoted.append(phrase)
            _push(f"topic:{phrase}")

    tokens: list[str] = []
    token_seen: set[str] = set()
    for raw_token in TOKEN_RE.findall(raw):
        token = _norm_token(raw_token)
        if not token or token in STOPWORDS or len(token) < 2:
            continue
        if token not in token_seen:
            token_seen.add(token)
            tokens.append(token)
    for phrase in quoted:
        for raw_token in TOKEN_RE.findall(phrase):
            token = _norm_token(raw_token)
            if token and token not in STOPWORDS and token not in token_seen:
                token_seen.add(token)
                tokens.append(token)

    intent = "general"
    best_score = 0.0
    for candidate, keywords in _INTENT_RULES:
        hits = sum(1 for keyword in keywords if keyword in lowered)
        # Temporal markers ("last session", "yesterday", "previously") are
        # near-unambiguous episodic signals; a half-point edge stops a single
        # narrative verb ("deploy" in "the deploy failed") from outranking
        # them on a bare tie without overriding a stronger interrogative.
        score = hits + (0.5 if candidate == "episodic" and hits else 0.0)
        if score > best_score:
            best_score = score
            intent = candidate

    return {
        "query": raw,
        "entities": entities,
        "tokens": tokens,
        "quoted": quoted,
        "intent": intent,
        "type_hint": intent if intent in ("procedural", "episodic", "semantic") else None,
    }


def _eligible(record: MemoryRecord) -> bool:
    """Return True when a record may appear in normal retrieval results.

    Delegates to the one shared eligibility policy: archived, staged
    (quarantine or pending patch) and superseded records never participate.
    Staged L3 promotion clones are therefore excluded like every other staged
    record; approved L3 promotions stay eligible but are deduplicated against
    their source by :func:`_dedupe_results`.
    """
    return is_eligible(record)


def _eligible_temporal(
    record: MemoryRecord,
    include_archived: bool = False,
) -> bool:
    """Return True when ``record`` may appear in a current (non-as-of) read.

    As-of reads never use this helper: they select the revision whose
    half-open validity interval contains the requested instant and therefore
    match historical content instead of the current FTS row.
    """
    if not include_archived:
        return _eligible(record)
    return record.status != "staged"


def check_record_staleness(
    record: MemoryRecord,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Check whether file paths referenced by ``record`` are missing or modified."""
    if repo_root is None:
        return {"stale": False, "missing_paths": [], "modified_paths": [], "reason": None}
    root = Path(repo_root)
    if not root.is_dir():
        return {"stale": False, "missing_paths": [], "modified_paths": [], "reason": None}

    try:
        root_resolved = root.resolve()
    except OSError:
        return {"stale": False, "missing_paths": [], "modified_paths": [], "reason": None}

    def _normalize_rel_path(raw_value: str) -> str | None:
        raw = raw_value.strip()
        if raw.lower().startswith("path:"):
            raw = raw[5:].strip()
        if not raw or "*" in raw or "?" in raw:
            return None
        path_obj = Path(raw)
        if path_obj.is_absolute():
            try:
                rel = path_obj.resolve().relative_to(root_resolved)
            except (OSError, ValueError):
                return None
            return rel.as_posix()
        try:
            resolved = (root_resolved / path_obj).resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            return None
        return path_obj.as_posix()

    referenced_paths: list[str] = []
    seen_paths: set[str] = set()
    expected_shas: dict[str, str] = {}

    for entity in record.entities or []:
        text = str(entity).strip()
        if not text.lower().startswith("path:"):
            continue
        norm_rel = _normalize_rel_path(text[5:])
        if norm_rel and norm_rel not in seen_paths:
            seen_paths.add(norm_rel)
            referenced_paths.append(norm_rel)

    for prov in record.extra_provenance or []:
        if not isinstance(prov, dict):
            continue
        imported_from = prov.get("imported_from")
        sha_val = prov.get("sha256") or prov.get("file_sha256")
        if isinstance(imported_from, str) and imported_from.strip():
            norm_rel = _normalize_rel_path(imported_from)
            if norm_rel:
                if norm_rel not in seen_paths:
                    seen_paths.add(norm_rel)
                    referenced_paths.append(norm_rel)
                if isinstance(sha_val, str) and sha_val.strip():
                    expected_shas[norm_rel] = sha_val.strip().lower()

    missing_paths: list[str] = []
    modified_paths: list[str] = []
    record_dt = _parse_iso(getattr(record, "updated_at", None)) or _parse_iso(record.created_at)
    md_mtime: float | None = None
    record_rel = getattr(record, "rel_path", None)
    if isinstance(record_rel, str) and record_rel:
        for candidate_dir in (root / ".agent-memory", root):
            md_path = candidate_dir / record_rel
            if md_path.is_file():
                try:
                    md_mtime = md_path.stat().st_mtime
                except OSError:
                    md_mtime = None
                break

    for rel_path in referenced_paths:
        target = root / rel_path
        if not target.exists():
            missing_paths.append(rel_path)
            continue
        if not target.is_file():
            continue
        expected_sha = expected_shas.get(rel_path)
        if expected_sha is not None:
            try:
                file_bytes = target.read_bytes()
            except OSError:
                continue
            if hashlib.sha256(file_bytes).hexdigest().lower() != expected_sha:
                modified_paths.append(rel_path)
        elif md_mtime is not None or record_dt is not None:
            try:
                target_mtime = target.stat().st_mtime
                mtime_dt = datetime.fromtimestamp(target_mtime, tz=UTC)
            except OSError:
                continue
            if md_mtime is not None and target_mtime > md_mtime + 0.001:
                modified_paths.append(rel_path)
            elif record_dt is not None and (mtime_dt - record_dt).total_seconds() > 1.0:
                modified_paths.append(rel_path)

    stale = bool(missing_paths or modified_paths)
    reason_parts: list[str] = []
    if missing_paths:
        reason_parts.append(f"missing: {', '.join(missing_paths)}")
    if modified_paths:
        reason_parts.append(f"modified since memory recorded: {', '.join(modified_paths)}")
    reason = "; ".join(reason_parts) if stale else None

    return {
        "stale": stale,
        "missing_paths": missing_paths,
        "modified_paths": modified_paths,
        "reason": reason,
    }


def _is_staged_l3_clone(record: MemoryRecord) -> bool:
    """True for a staged L3 promotion clone of an active source memory."""
    return record.status == "staged" and record.level == "L3" and bool(record.supersedes)


def _dedupe_results(results: list[SearchResult]) -> list[SearchResult]:
    """Drop promoted-but-not-yet-archived clones whose source also ranks.

    When ``memory review`` approves an L3 core candidate the clone becomes
    active (``status == "verified"``) while the source record keeps its own
    active status. Both then match the same query. Keep whichever ranks higher
    and drop the other side of the ``supersedes`` pair, so a source memory and
    its own promotion never duplicate each other in top-k. Records whose
    counterpart is absent stay visible.
    """
    by_id = {result.record.id: result for result in results}
    suppressed: set[str] = set()
    for result in results:
        source_id = result.record.supersedes
        if not source_id:
            continue
        other = by_id.get(source_id)
        if other is None:
            continue
        # Keep the higher-scoring side; ties favor the newer L3 promotion.
        loser = result if result.score >= other.score else other
        suppressed.add(loser.record.id)
    if not suppressed:
        return results
    return [result for result in results if result.record.id not in suppressed]


def _final_score(
    record: MemoryRecord,
    rrf_score: float,
    intent: str,
    type_filter: str | None,
    now: datetime,
) -> float:
    prior_map = _TYPE_PRIORS.get(intent, _TYPE_PRIORS["general"])
    type_prior = prior_map.get(record.type, 1.0)
    if type_filter:
        type_prior = 1.30 if record.type == type_filter else 0.85
    status_weight = _STATUS_WEIGHTS.get(record.status, 1.0)
    recency_decay = math.exp(-_days_since(record.created_at, now) / RECENCY_LAMBDA_DAYS)
    recall_factor = 1.0 + 0.25 * math.log1p(max(0, record.recall_count))
    ignore_factor = 0.85 ** max(0, record.ignored_count)
    return rrf_score * type_prior * status_weight * recency_decay * recall_factor * ignore_factor


def _safe_call(func: Any, *args: Any, default: Any = None, **kwargs: Any) -> Any:
    """Call a store method, returning ``default`` if the store raises."""
    try:
        return func(*args, **kwargs)
    except Exception:
        return default


def _to_record_pair(pair: Any) -> tuple[MemoryRecord, Any] | None:
    if isinstance(pair, tuple) and len(pair) >= 2 and isinstance(pair[0], MemoryRecord):
        return pair[0], pair[1]
    return None


def _dedupe_records(records: list[MemoryRecord]) -> list[MemoryRecord]:
    """Drop promoted clones whose source record is also present.

    Bundle sections are built from ``list_records()``, which returns active
    records regardless of ``level``; an approved L3 promotion therefore shows
    up next to its still-active source. Keep only one side of each
    ``supersedes`` pair (the newer promotion) so both slots are not spent on
    the same knowledge.
    """
    by_id = {record.id: record for record in records}
    kept: list[MemoryRecord] = []
    for record in records:
        source = by_id.get(record.supersedes) if record.supersedes else None
        if source is not None:
            # Both clone and source are present: skip the source, keep the
            # newer L3 promotion (records arrive newest-first).
            continue
        kept.append(record)
    return kept


def _historical_matches(
    store: ScopeStore,
    *,
    query: str,
    understood: dict[str, Any],
    as_of: datetime,
    type_filter: str | None,
    candidate_limit: int,
) -> list[tuple[float, float, MemoryRecord, set[str]]]:
    """Batch-scan canonical records whose revision was valid at ``as_of``.

    The FTS and vector indexes only describe current content, so scoring
    historical reads from them would leak future text. Query entity
    expansion is skipped for the same reason: the derived co-occurrence
    graph reflects current relationships, not those that existed at the
    requested instant. Staged (quarantined or pending) records never
    participate because :func:`select_revision` excludes them.
    """
    all_records = _safe_call(
        store.list_records, type=type_filter, include_archived=True, default=None
    )
    if all_records is None:
        all_records = _safe_call(store.list_records, include_archived=True, default=None)
    if all_records is None:
        all_records = _safe_call(store.list_records, default=[])
    records = [rec for rec in all_records or [] if isinstance(rec, MemoryRecord)]
    by_id = {rec.id: rec for rec in records}

    q_tokens = [str(token) for token in understood["tokens"]]
    q_quoted = [str(phrase).lower() for phrase in understood["quoted"]]
    q_raw = query.strip().lower()
    expanded_lower = {str(entity).lower() for entity in understood["entities"]}
    matches: list[tuple[float, float, MemoryRecord, set[str]]] = []
    for rec in records:
        if type_filter is not None and rec.type != type_filter:
            continue
        selected = select_revision(rec, as_of, by_id=by_id)
        if selected is None:
            continue
        historical = selected.record
        haystack = f"{historical.summary} {historical.body} {' '.join(historical.entities)}".lower()
        rec_tokens = {_norm_token(t) for t in TOKEN_RE.findall(haystack) if _norm_token(t)}
        rec_entities = {str(e).strip().lower() for e in (historical.entities or [])}
        token_hits = sum(1 for t in q_tokens if t in rec_tokens or t in haystack)
        phrase_hits = sum(1 for p in q_quoted if p and p in haystack)
        entity_hits = sum(1 for e in expanded_lower if e in rec_entities or e in haystack)
        raw_hit = 1 if (q_raw and q_raw in haystack) else 0
        total_hits = entity_hits * 2 + token_hits + phrase_hits * 2 + raw_hit
        if total_hits <= 0 and (q_tokens or expanded_lower or q_quoted or q_raw):
            continue
        matched: set[str] = set()
        if token_hits > 0 or phrase_hits > 0 or raw_hit > 0 or not (q_tokens or expanded_lower):
            matched.add("fts")
        if entity_hits > 0:
            matched.add("entity")
        start_ts = selected.valid_from.timestamp() if selected.valid_from is not None else 0.0
        matches.append((float(total_hits), start_ts, historical, matched))

    matches.sort(key=lambda item: (-item[0], -item[1], item[2].id))
    return matches[:candidate_limit]


def _invalidated_ids(store: ScopeStore) -> set[str]:
    """Return IDs that an active record currently invalidates.

    ``memory_links`` materializes one open ``invalidates`` edge per authored
    supersession (target = predecessor, ``via = evolution``), rebuilt from
    canonical frontmatter. Eligibility already drops a record that carries its
    own ``superseded_by``; this catches the cross-check the frontmatter can miss
    after a hand edit or a write by an older version, where a successor still
    names the target.

    Two guards keep the check conservative. A staged source is a pending
    proposal or quarantined payload, so its invalidation is not in effect yet
    and the predecessor stays searchable until approval. A closed interval
    (``valid_to``) means the invalidation was retracted, so the target is
    searchable again. Only current reads call this: an ``--as-of`` read selects
    the revision valid at that instant and must still see content that was
    invalidated later, and ``include_archived`` asks for retired records too.
    """
    try:
        rows = store.conn.execute(
            "SELECT DISTINCT l.target_id FROM memory_links AS l "
            "JOIN memories AS m ON m.id = l.source_id "
            "WHERE l.relation = 'invalidates' AND l.valid_to IS NULL "
            "AND COALESCE(m.status, '') <> 'staged'"
        ).fetchall()
    except Exception:
        return set()
    return {str(row["target_id"] if hasattr(row, "keys") else row[0]) for row in rows}


def hybrid_search(
    query: str,
    stores: list[ScopeStore],
    config: RetrievalConfig | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    type_filter: str | None = None,
    limit: int = 10,
    as_of: str | None = None,
    include_archived: bool = False,
    filters: Any = None,
    category: str | None = None,
) -> list[SearchResult]:
    """Run hybrid search across stores and return ranked ``SearchResult``s.

    Syncs each store, expands query entities one hop via the entity graph,
    gathers FTS / entity-recall / vector candidates, fuses ranks with RRF
    (``k = config.rrf_k``), boosts project-scope stores 1.15x over global,
    then applies the deterministic reranker. Archived, staged, superseded and
    expired records are filtered out unless ``include_archived`` is supplied.

    ``filters`` (see :mod:`agent_memory.filters`) narrows the ranked results
    without re-scoring them. A current read also drops records an active
    successor invalidated; ``as_of`` and ``include_archived`` reads keep those
    retired records reachable.

    ``category`` is a namespace *scope*, not a filter: it resolves the subtree
    from the derived ``memory_categories`` index and removes out-of-scope
    candidates before ranking and before link-expansion seeds are chosen, so a
    scoped search never spends RRF rank on records it will discard. Matching is
    exact on materialized ancestor paths, so ``auth`` covers ``auth/oauth`` and
    an unknown path scopes to nothing rather than silently matching everything.

    With ``as_of`` the search is historical: each record's revision valid at
    that instant is selected through its half-open activation interval and
    matched by one batch lexical/entity scan. Current-only FTS, vector and
    entity-graph channels are skipped for that request so future content
    cannot leak into the past and no historical vector index is required.
    """
    cfg = config or RetrievalConfig()
    provider = embedding_provider or get_embedding_provider()
    understood = understand_query(query)
    entities = understood["entities"]
    intent = understood["intent"]
    limit = max(1, int(limit))
    candidate_limit = max(limit * 3, 30)
    now = _utc_now()
    as_of_dt = _parse_as_of(as_of)

    query_vector = None
    query_embedding = prepare_query_embedding(provider, query)
    if query_embedding is not None:
        query_vector = query_embedding.vector
    has_vec = bool(query_vector and query_embedding is not None)
    lex_weight, vec_weight = query_channel_weights(len(understood["tokens"]), has_vectors=has_vec)

    rrf_scores: dict[str, float] = defaultdict(float)
    records: dict[str, MemoryRecord] = {}
    channels: dict[str, set[str]] = defaultdict(set)
    # Only a current read hides graph-invalidated targets; historical and
    # archived reads are asked for exactly those retired records.
    track_invalidation = as_of_dt is None and not include_archived
    invalidated_ids: set[str] = set()
    category_prefix = category_key(category) if category else ""
    # Union across stores; ``None`` means "no scope was requested".
    category_allowed: set[str] | None = set() if category_prefix else None

    for store in stores or []:
        if store is None:
            continue
        _safe_call(store.sync, default={"added": 0, "updated": 0, "removed": 0})
        if track_invalidation:
            invalidated_ids |= _invalidated_ids(store)
        if category_allowed is not None:
            category_allowed |= category_subtree_ids(store, category_prefix)

        boost = 1.0
        scope = getattr(store, "scope", None)
        if isinstance(scope, str) and scope in _SCOPE_BOOST:
            boost = _SCOPE_BOOST[scope]

        # Direct candidates for this scope, in discovery-rank order. Only
        # these records may seed the one-hop memory-link channel; expanded
        # neighbors are deliberately never re-expanded.
        store_candidates: dict[str, MemoryRecord] = {}
        store_scores: dict[str, float] = defaultdict(float)

        if as_of_dt is not None:
            for rank, (_hits, _start, rec, historical_channels) in enumerate(
                _historical_matches(
                    store,
                    query=query,
                    understood=understood,
                    as_of=as_of_dt,
                    type_filter=type_filter,
                    candidate_limit=candidate_limit,
                )
            ):
                for ch in historical_channels:
                    rrf_scores[rec.id] += boost / (cfg.rrf_k + rank + 1)
                    channels[rec.id].add(ch)
                records[rec.id] = rec
            continue

        expanded: set[str] = {str(entity) for entity in entities}
        related = _safe_call(store.get_related_entities, entities, limit=10, default=[])
        for entity in related or []:
            expanded.add(str(entity))

        fts_hits = _safe_call(
            store.search_fts, query, type_filter=type_filter, limit=candidate_limit, default=[]
        )
        for rank, pair in enumerate(fts_hits or []):
            parsed = _to_record_pair(pair)
            if parsed is None:
                continue
            record = parsed[0]
            if not _eligible_temporal(record, include_archived):
                continue
            store_candidates[record.id] = record
            store_scores[record.id] += lex_weight / (cfg.rrf_k + rank + 1)
            rrf_scores[record.id] += boost * lex_weight / (cfg.rrf_k + rank + 1)
            records[record.id] = record
            channels[record.id].add("fts")

        ordered_entities = sorted(expanded)
        recalled = _safe_call(store.recall_by_entities, ordered_entities, limit=20, default={})
        for entity in ordered_entities:
            for rank, record in enumerate(recalled.get(entity.strip(), [])):
                if not isinstance(record, MemoryRecord) or not _eligible_temporal(
                    record, include_archived
                ):
                    continue
                store_candidates[record.id] = record
                store_scores[record.id] += 1.0 / (cfg.rrf_k + rank + 1)
                rrf_scores[record.id] += boost / (cfg.rrf_k + rank + 1)
                records[record.id] = record
                channels[record.id].add("entity")

        if query_vector and query_embedding is not None:
            vector_hits = _safe_call(
                store.search_vectors,
                query_vector,
                type_filter=type_filter,
                limit=candidate_limit,
                space=query_embedding.space,
                default=[],
            )
            for rank, pair in enumerate(vector_hits or []):
                parsed = _to_record_pair(pair)
                if parsed is None:
                    continue
                record = parsed[0]
                if not _eligible_temporal(record, include_archived):
                    continue
                store_candidates[record.id] = record
                store_scores[record.id] += vec_weight / (cfg.rrf_k + rank + 1)
                rrf_scores[record.id] += boost * vec_weight / (cfg.rrf_k + rank + 1)
                records[record.id] = record
                channels[record.id].add("vector")

        if include_archived:
            all_records = _safe_call(
                store.list_records,
                type=type_filter,
                include_archived=True,
                filters=filters,
                default=None,
            )
            if all_records is None:
                all_records = _safe_call(
                    store.list_records, include_archived=True, filters=filters, default=None
                )
            if all_records is None:
                all_records = _safe_call(store.list_records, default=[])
            hist_matches: list[tuple[float, float, MemoryRecord, set[str]]] = []
            q_tokens = [str(t) for t in understood["tokens"]]
            q_quoted = [str(q).lower() for q in understood["quoted"]]
            q_raw = query.strip().lower()
            expanded_lower = {e.lower() for e in expanded}
            for rec in all_records or []:
                if not isinstance(rec, MemoryRecord):
                    continue
                if type_filter is not None and rec.type != type_filter:
                    continue
                if not _eligible_temporal(rec, include_archived):
                    continue
                if rec.id in records:
                    continue
                haystack = f"{rec.summary} {rec.body} {' '.join(rec.entities)}".lower()
                rec_tokens = {_norm_token(t) for t in TOKEN_RE.findall(haystack) if _norm_token(t)}
                rec_entities = {str(e).strip().lower() for e in (rec.entities or [])}
                token_hits = sum(1 for t in q_tokens if t in rec_tokens or t in haystack)
                phrase_hits = sum(1 for p in q_quoted if p and p in haystack)
                entity_hits = sum(1 for e in expanded_lower if e in rec_entities or e in haystack)
                raw_hit = 1 if (q_raw and q_raw in haystack) else 0
                total_hits = entity_hits * 2 + token_hits + phrase_hits * 2 + raw_hit
                if total_hits <= 0 and (q_tokens or expanded_lower or q_quoted or q_raw):
                    continue
                matched_ch: set[str] = set()
                if (
                    token_hits > 0
                    or phrase_hits > 0
                    or raw_hit > 0
                    or not (q_tokens or expanded_lower)
                ):
                    matched_ch.add("fts")
                if entity_hits > 0:
                    matched_ch.add("entity")
                parsed_created = _parse_iso(rec.created_at)
                created_ts = parsed_created.timestamp() if parsed_created is not None else 0.0
                hist_matches.append((float(total_hits), created_ts, rec, matched_ch))

            hist_matches.sort(key=lambda item: (-item[0], -item[1], item[2].id))
            for rank, (_hits, _cts, rec, matched_ch) in enumerate(hist_matches[:candidate_limit]):
                for ch in matched_ch:
                    store_candidates[rec.id] = rec
                    store_scores[rec.id] += 1.0 / (cfg.rrf_k + rank + 1)
                    rrf_scores[rec.id] += boost / (cfg.rrf_k + rank + 1)
                    records[rec.id] = rec
                    channels[rec.id].add(ch)

        # Category scope is applied here, after every channel for this store
        # has contributed and before ranking or link seeds, so an out-of-scope
        # record can neither earn RRF rank nor drag its neighbors along.
        if category_allowed is not None:
            for memory_id in list(store_candidates):
                if memory_id not in category_allowed:
                    del store_candidates[memory_id]
                    store_scores.pop(memory_id, None)

        # One bounded memory-link hop. Seeds are the scope's direct candidates
        # in deterministic rank order; expansion never recurses, duplicates a
        # target or reuses an ineligible endpoint (rechecked by the helper).
        # Historical reads returned above, so current automatic edges are
        # never used to reveal relationships that did not exist at `as_of`.
        seed_order = sorted(
            store_candidates.values(),
            key=lambda rec: (-store_scores[rec.id], -_created_timestamp(rec), rec.id),
        )
        seeds = [
            rec
            for rec in seed_order
            if _eligible_temporal(rec, include_archived)
            and (type_filter is None or rec.type == type_filter)
        ][:LINK_SEED_LIMIT]
        link_expansion = _safe_call(
            select_link_expansion,
            store,
            seeds,
            type_filter=type_filter,
            include_archived=include_archived,
            default=[],
        )
        for rank, item in enumerate(link_expansion or []):
            record = item.record
            rrf_scores[record.id] += boost / (cfg.rrf_k + LINK_SEED_LIMIT + rank + 1)
            records[record.id] = record
            channels[record.id].add("link")

    results: list[SearchResult] = []
    for record_id, rrf_score in rrf_scores.items():
        record = records[record_id]
        results.append(
            SearchResult(
                record=record,
                score=_final_score(record, rrf_score, intent, type_filter, now),
                rrf_score=rrf_score,
                matched_channels=sorted(channels[record_id]),
            )
        )

    if not include_archived:
        results = _dedupe_results(results)

    if category_allowed is not None:
        results = [r for r in results if r.record.id in category_allowed]
    if invalidated_ids:
        results = [r for r in results if r.record.id not in invalidated_ids]
    if filters is not None:
        from .filters import matches as _filter_matches

        results = [r for r in results if _filter_matches(r.record, filters)]

    def _ts(iso_val: str) -> float:
        parsed = _parse_iso(iso_val)
        return parsed.timestamp() if parsed is not None else 0.0

    results.sort(
        key=lambda r: (
            -r.score,
            -_ts(r.record.created_at),
            r.record.id,
        )
    )
    return results[:limit]


def format_results_within_budget(
    results: list[SearchResult],
    max_tokens: int = 800,
    project_name: str | None = None,
    tier: DisclosureTier | None = None,
) -> str:
    """Format ranked results as text, truncating at the token budget.

    ``tier`` selects the shared progressive-disclosure projection (``l0`` /
    ``l1`` / ``l2``). When omitted the legacy full injection text is retained.
    """
    if not results:
        return ""
    budget = max(1, int(max_tokens))
    base_header = f"## Memory results ({len(results)})"
    used = estimate_tokens(base_header) + 1
    blocks: list[str] = []

    for index, result in enumerate(results, start=1):
        if tier is None:
            rendered = result.record.format_for_injection(project_name=project_name)
        else:
            rendered = format_memory_record(result.record, tier, project_name=project_name)
        block = f"{index}. {rendered}"
        cost = estimate_tokens(block) + 1
        if used + cost > budget:
            break
        blocks.append(block)
        used += cost

    if not blocks:
        return ""
    if len(blocks) < len(results):
        omitted = len(results) - len(blocks)
        header = f"## Memory results ({len(blocks)} of {len(results)} — {omitted} omitted by token budget)"
    else:
        header = base_header
    return "\n\n".join([header, *blocks])


def _core_md(store: ScopeStore | None) -> str:
    if store is None:
        return ""
    content = _safe_call(store.read_core_md, default="")
    if not isinstance(content, str):
        return ""
    kept: list[str] = []
    for raw_line in content.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            continue
        kept.append(raw_line.rstrip())
    return "\n".join(kept).strip()


def _latest_working_state(store: ScopeStore | None) -> SessionWorkingState | None:
    if store is None:
        return None
    state = _safe_call(store.load_working_state, "latest", default=None)
    return state if isinstance(state, SessionWorkingState) else None


def _recent_working_states(
    store: ScopeStore | None,
    limit: int = 5,
) -> list[SessionWorkingState]:
    if store is None or limit <= 0:
        return []
    if hasattr(store, "list_working_states"):
        listed = _safe_call(store.list_working_states, limit, default=None)
        if isinstance(listed, list):
            states = [item for item in listed if isinstance(item, SessionWorkingState)]
            if states:
                return states[:limit]
    latest = _latest_working_state(store)
    return [latest] if latest is not None else []


def _match_score(record: MemoryRecord, touched_files: list[str]) -> int:
    text = f"{record.summary} {record.body}".lower()
    blob = " ".join(record.entities).lower()
    score = 0
    for file_path in touched_files:
        path = str(file_path).strip().lower()
        if not path:
            continue
        if path in text or path in blob:
            score += 4
            continue
        name = path.rsplit("/", 1)[-1]
        if name and len(name) > 3 and (name in text or name in blob):
            score += 2
        parts = [part for part in path.replace(".", "/").split("/") if len(part) > 2]
        score += sum(1 for part in parts if part in text)
    return score


def _record_ref(record: MemoryRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "type": record.type,
        "status": record.status,
        "summary": record.summary,
    }


def _rank_and_hydrate(
    store: ScopeStore,
    rank: Callable[[list[MemoryRecord]], list[MemoryRecord]],
) -> tuple[list[MemoryRecord], list[MemoryRecord]]:
    """Rank one scope from narrow rows, then fully load only the picks.

    Both reads share one SQLite snapshot, so a concurrent write cannot drop
    or change a picked record between ranking and hydration. Returns every
    ranking candidate (reused by the episodic open-loop fallback) and the
    hydrated picks in ``rank`` order.
    """
    with store.read_snapshot():
        candidates = [
            item for item in store.list_ranking_records() if isinstance(item, MemoryRecord)
        ]
        picked = rank(candidates)
        hydrated = store.get_records([record.id for record in picked])
    return candidates, [hydrated[record.id] for record in picked if record.id in hydrated]


def _rank_project_facts(
    candidates: list[MemoryRecord],
    touched_files: list[str],
    ignored_ids: set[str],
) -> list[MemoryRecord]:
    """Pick up to 4 project facts: best file match, then newest, then ID."""
    scored = [
        (_match_score(record, touched_files), record)
        for record in candidates
        if _eligible(record) and record.id not in ignored_ids
    ]
    scored.sort(key=lambda item: (-item[0], -_created_timestamp(item[1]), item[1].id))
    return [record for _score, record in scored[:4]]


def _rank_global_preferences(
    candidates: list[MemoryRecord],
    ignored_ids: set[str],
) -> list[MemoryRecord]:
    """Pick up to 2 global records, preferences first, then most recalled and newest."""
    preferences: list[MemoryRecord] = []
    others: list[MemoryRecord] = []
    for record in candidates:
        if not _eligible(record) or record.id in ignored_ids:
            continue
        text = f"{record.summary} {record.body}".lower()
        (preferences if "prefer" in text else others).append(record)

    def _sort_key(record: MemoryRecord) -> tuple[int, float, str]:
        return (-record.recall_count, -_created_timestamp(record), record.id)

    return (sorted(preferences, key=_sort_key) + sorted(others, key=_sort_key))[:2]


def build_session_start_bundle(
    project_store: ScopeStore | None,
    global_store: ScopeStore | None,
    touched_files: list[str] | None = None,
    task_hint: str | None = None,
    max_tokens: int = 1500,
) -> dict[str, Any]:
    """Build the stratified session-start bundle (Section 8).

    Sections: core memory, up to 3 open loops, up to 4 project facts matched
    to ``touched_files``, and up to 2 global preferences. Memories flagged
    ``ignored`` in the last 2 sessions are suppressed (novelty check).
    """
    files = [str(f) for f in (touched_files or []) if str(f).strip()]
    budget = max(1, int(max_tokens))

    ignored_ids: set[str] = set()
    for store in (project_store, global_store):
        if store is None:
            continue
        ids = _safe_call(store.get_recent_ignored_ids, 2, default=set())
        if ids:
            ignored_ids.update(str(item) for item in ids)

    core_parts: list[str] = []
    for store in (project_store, global_store):
        content = _core_md(store)
        if content:
            core_parts.append(content)
    core_md = "\n\n".join(core_parts)

    project_candidates: list[MemoryRecord] = []
    project_facts: list[MemoryRecord] = []
    if project_store is not None:
        project_candidates, project_facts = _safe_call(
            _rank_and_hydrate,
            project_store,
            lambda candidates: _rank_project_facts(candidates, files, ignored_ids),
            default=([], []),
        )
        project_facts = _dedupe_records(project_facts)

    open_loops: list[str] = []
    for store in (project_store, global_store):
        if len(open_loops) >= 3:
            break
        if store is None:
            continue
        for state in _recent_working_states(store):
            for raw_loop in state.open_loops:
                s = str(raw_loop).strip()
                candidates_loops: list[str] = [s]
                if s.startswith("[") and s.endswith("]"):
                    import json as _json

                    try:
                        parsed_loops = _json.loads(s)
                        if isinstance(parsed_loops, list):
                            candidates_loops = [
                                str(x).strip() for x in parsed_loops if str(x).strip()
                            ]
                    except Exception:
                        pass
                for loop in candidates_loops:
                    if loop and loop not in open_loops:
                        open_loops.append(loop)
                        if len(open_loops) >= 3:
                            break
                if len(open_loops) >= 3:
                    break
            if len(open_loops) >= 3:
                break
    if len(open_loops) < 3:
        episodic = [item for item in project_candidates if item.type == "episodic"]
        episodic = [item for item in episodic if _eligible(item)]
        episodic.sort(key=lambda r: r.created_at, reverse=True)
        for record in episodic:
            if len(open_loops) >= 3:
                break
            loop = record.summary.strip()
            if loop and loop not in open_loops:
                open_loops.append(loop)

    global_preferences: list[MemoryRecord] = []
    if global_store is not None:
        _global_candidates, global_preferences = _safe_call(
            _rank_and_hydrate,
            global_store,
            lambda candidates: _rank_global_preferences(candidates, ignored_ids),
            default=([], []),
        )
        global_preferences = _dedupe_records(global_preferences)

    repo_root: Path | None = None
    if project_store is not None and getattr(project_store, "scope_dir", None):
        repo_root = Path(project_store.scope_dir).parent

    stale_warnings: list[dict[str, Any]] = []
    project_fact_blocks: list[str] = []
    for record in project_facts[:4]:
        info = check_record_staleness(record, repo_root)
        formatted = f"- {record.format_for_injection()}"
        if info["stale"]:
            stale_warnings.append(
                {
                    "id": record.id,
                    "summary": record.summary,
                    "missing_paths": info["missing_paths"],
                    "modified_paths": info["modified_paths"],
                    "reason": info["reason"],
                }
            )
            formatted = f"{formatted} [STALE FILE WARNING: {info['reason']}]"
        project_fact_blocks.append(formatted)

    sections: dict[str, Any] = {
        "core_md": core_md,
        "open_loops": open_loops[:3],
        "project_facts": [_record_ref(record) for record in project_facts[:4]],
        "global_preferences": [_record_ref(record) for record in global_preferences[:2]],
        "ignored_ids": sorted(ignored_ids),
        "stale_warnings": stale_warnings,
    }

    lines: list[str] = ["# Session start memory bundle"]
    used = estimate_tokens(lines[0]) + 1
    if task_hint and task_hint.strip():
        lines.append(f"**Task:** {task_hint.strip()}")
        used += estimate_tokens(lines[-1]) + 1

    def _append(header: str, blocks: list[str]) -> None:
        nonlocal used
        if not blocks:
            return
        block = f"## {header}\n" + "\n".join(blocks)
        cost = estimate_tokens(block) + 1
        if used + cost > budget:
            return
        lines.append(block)
        used += cost

    if core_md:
        _append("Core memory", [core_md])
    if open_loops[:3]:
        _append("Open loops", [f"- {loop}" for loop in open_loops[:3]])
    if project_fact_blocks:
        _append("Project facts", project_fact_blocks)
    if global_preferences[:2]:
        _append(
            "Global preferences",
            [f"- {record.format_for_injection()}" for record in global_preferences[:2]],
        )

    injected_ids = [record.id for record in project_facts[:4]] + [
        record.id for record in global_preferences[:2]
    ]

    return {
        "text": "\n\n".join(lines),
        "injected_ids": injected_ids,
        "sections": sections,
    }
