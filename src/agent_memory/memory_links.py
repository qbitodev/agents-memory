"""Canonical memory links and derived explicit/automatic graph edges.

Canonical authored links live in the Markdown frontmatter (``links`` and
``evolution``) or as memory-ID wikilinks in the record body. This module parses
them into the disposable SQLite ``memory_links`` table, resolving only exact
IDs in the same scope. Dangling authored references stay inspectable but are
marked ``dangling`` and never become traversal candidates.

Automatic neighbors are *derived* edges. For every eligible source record this
module selects at most three eligible same-scope targets that share a
normalized entity/tag, have fresh vectors in the store's currently effective
embedding space, and reach an embedding cosine of at least
``AUTOMATIC_THRESHOLD``. Ordering is deterministic: descending cosine, then
target ID. Nothing is written back to unrelated Markdown files.

All reads are batched. Building a scope's edges costs a constant number of SQL
statements regardless of how many records or candidates there are, so adding a
memory never introduces an N+1 loop over its possible neighbors.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from operator import mul
from typing import TYPE_CHECKING, Any

from ._store_queries import _parse_json_list
from .eligibility import is_eligible
from .embedding_index import record_fingerprint
from .embedding_preparation import coerce_vector
from .models import MemoryRecord, utc_now_iso

if TYPE_CHECKING:  # pragma: no cover - avoids a runtime import cycle
    from .store import ScopeStore

AUTOMATIC_THRESHOLD = 0.65
"""Minimum embedding cosine for an automatic neighbor."""

AUTOMATIC_LIMIT = 3
"""Maximum automatic neighbors retained per source record."""

ORIGIN_EXPLICIT = "explicit"
ORIGIN_AUTOMATIC = "automatic"

VIA_FRONTMATTER = "frontmatter"
VIA_WIKILINK = "wikilink"
VIA_EVOLUTION = "evolution"
VIA_EMBEDDING = "embedding"

ORIGINS: tuple[str, ...] = (ORIGIN_EXPLICIT, ORIGIN_AUTOMATIC)

_INSERT_COLUMNS = (
    "source_id",
    "target_id",
    "relation",
    "origin",
    "via",
    "score",
    "backend",
    "model",
    "dimensions",
    "algorithm",
    "space_key",
    "source_fingerprint",
    "target_fingerprint",
    "dangling",
    "valid_from",
    "valid_to",
    "invalidated_reason",
    "updated_at",
)

_MAX_INSERT_CHUNK = 500

_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]*$")
_WIKILINK_RE = re.compile(r"\[\[([^\[\]\n]{1,300})\]\]")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)*?\1", re.DOTALL)


@dataclass(frozen=True)
class DerivedEdge:
    """One row destined for ``memory_links`` before persistence."""

    source_id: str
    target_id: str
    relation: str
    origin: str
    via: str = ""
    score: float | None = None
    backend: str | None = None
    model: str | None = None
    dimensions: int | None = None
    algorithm: str | None = None
    space_key: str | None = None
    source_fingerprint: str | None = None
    target_fingerprint: str | None = None
    dangling: int = 0
    valid_from: str | None = None
    valid_to: str | None = None
    invalidated_reason: str | None = None

    def key(self) -> tuple[str, str, str, str]:
        return (self.source_id, self.target_id, self.relation, self.origin)

    def as_row(self, updated_at: str) -> tuple[Any, ...]:
        return (
            self.source_id,
            self.target_id,
            self.relation,
            self.origin,
            self.via,
            self.score,
            self.backend,
            self.model,
            self.dimensions,
            self.algorithm,
            self.space_key,
            self.source_fingerprint,
            self.target_fingerprint,
            self.dangling,
            self.valid_from if self.valid_from is not None else updated_at,
            self.valid_to,
            self.invalidated_reason,
            updated_at,
        )


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def ensure_memory_links_schema(conn: sqlite3.Connection) -> None:
    """Create the derived edge table in an existing or fresh scope database."""
    with conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS memory_links (
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                relation TEXT NOT NULL DEFAULT 'related',
                origin TEXT NOT NULL,
                via TEXT NOT NULL DEFAULT '',
                score REAL,
                backend TEXT,
                model TEXT,
                dimensions INTEGER,
                algorithm TEXT,
                space_key TEXT,
                source_fingerprint TEXT,
                target_fingerprint TEXT,
                dangling INTEGER NOT NULL DEFAULT 0,
                valid_from TEXT,
                valid_to TEXT,
                invalidated_reason TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (source_id, target_id, relation, origin)
            );
            CREATE INDEX IF NOT EXISTS idx_memory_links_source
                ON memory_links(source_id, origin);
            CREATE INDEX IF NOT EXISTS idx_memory_links_target
                ON memory_links(target_id, origin);
            CREATE TABLE IF NOT EXISTS memory_link_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                pending INTEGER NOT NULL DEFAULT 1,
                space_key TEXT
            );
            """
        )
    columns = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(memory_links)").fetchall()
    }
    additions = {
        "valid_from": "TEXT",
        "valid_to": "TEXT",
        "invalidated_reason": "TEXT",
    }
    with conn:
        for name, kind in additions.items():
            if name not in columns:
                # security: allow SQL_FSTRING -- name/kind come from the
                # hardcoded additions dict above, never from user input;
                # SQLite DDL cannot bind identifiers.
                conn.execute(f"ALTER TABLE memory_links ADD COLUMN {name} {kind}")


def links_pending(store: ScopeStore) -> bool:
    """True when derived edges may not reflect current records/provider.

    A missing marker (first open after upgrade), an explicit pending flag or a
    different effective embedding space all force one rebuild. Read-only sync
    passes over an unchanged scope skip the rebuild entirely, keeping search
    latency independent of graph size.
    """
    row = store.conn.execute(
        "SELECT pending, space_key FROM memory_link_state WHERE id = 1"
    ).fetchone()
    if row is None or int(row["pending"]):
        return True
    space = store.current_embedding_space()
    current_key = space.key if space is not None else None
    stored_key = row["space_key"]
    return bool(stored_key != current_key)


def _mark_links_current(store: ScopeStore) -> None:
    space = store.current_embedding_space()
    with store.conn:
        store.conn.execute(
            "INSERT INTO memory_link_state(id, pending, space_key) VALUES (1, 0, ?) "
            "ON CONFLICT(id) DO UPDATE SET pending = 0, space_key = excluded.space_key",
            (space.key if space is not None else None,),
        )


# ---------------------------------------------------------------------------
# Parsing and normalization
# ---------------------------------------------------------------------------


def normalize_entity(value: Any) -> str:
    """Return the stable comparison form of one entity/tag label."""
    text = " ".join(str(value or "").strip().split()).lower()
    return text


def normalized_entities(record: MemoryRecord) -> set[str]:
    """All normalized entity/tag labels authored on ``record``."""
    return {
        normalized
        for normalized in (normalize_entity(entity) for entity in (record.entities or []))
        if normalized
    }


def normalize_relation(value: Any, default: str = "related") -> str:
    """Normalize an authored relation label without inventing semantics."""
    text = re.sub(r"[^a-z0-9_.:-]+", "-", str(value or "").strip().lower()).strip("-")
    return text or default


def normalize_target(value: Any) -> str:
    """Return an exact memory-ID target, or ``""`` for titles/paths/garbage.

    Resolution is deliberately ID-only: titles and filesystem paths are never
    guessed into memories. Whitespace around a wikilink ID is tolerated.
    """
    text = str(value or "").strip()
    if not text or "/" in text or "\\" in text or not _ID_RE.fullmatch(text):
        return ""
    return text


def _strip_code_examples(text: str) -> str:
    """Remove fenced blocks and inline code spans before wikilink scanning."""
    kept: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in str(text or "").splitlines():
        match = _FENCE_RE.match(line)
        if match:
            marker = match.group(1)
            if not fence_char:
                fence_char = marker[0]
                fence_len = len(marker)
                kept.append("")
                continue
            if marker[0] == fence_char and len(marker) >= fence_len:
                fence_char = ""
                fence_len = 0
                kept.append("")
                continue
        if fence_char:
            continue
        kept.append(_INLINE_CODE_RE.sub(" ", line))
    return "\n".join(kept)


def parse_wikilinks(text: str) -> list[str]:
    """Return deduplicated same-scope memory-ID wikilink targets in ``text``."""
    cleaned = _strip_code_examples(text)
    targets: list[str] = []
    seen: set[str] = set()
    for match in _WIKILINK_RE.finditer(cleaned):
        raw = match.group(1)
        # ``[[id|display label]]`` points at the ID, not the label.
        candidate = normalize_target(raw.split("|", 1)[0])
        if candidate and candidate not in seen:
            seen.add(candidate)
            targets.append(candidate)
    return targets


def _entry_target(entry: Any) -> str:
    if isinstance(entry, str):
        return normalize_target(entry)
    if not isinstance(entry, dict):
        return ""
    for key in ("target", "id", "from"):
        if key in entry:
            candidate = normalize_target(entry.get(key))
            if candidate:
                return candidate
    return ""


def authored_edges(record: MemoryRecord, known_ids: set[str]) -> list[DerivedEdge]:
    """Collect a record's authored explicit/wikilink/evolution edges.

    ``known_ids`` is the set of memory IDs that exist in the same scope. A
    target outside it is still returned, marked ``dangling``, so inspection
    can report it without ever traversing it.
    """
    edges: list[DerivedEdge] = []
    seen: set[tuple[str, str, str, str]] = set()

    def add(target: str, relation: Any, via: str, invalidated_reason: str | None = None) -> None:
        if not target or target == record.id:
            return
        edge = DerivedEdge(
            source_id=record.id,
            target_id=target,
            relation=normalize_relation(relation),
            origin=ORIGIN_EXPLICIT,
            via=via,
            dangling=0 if target in known_ids else 1,
            invalidated_reason=invalidated_reason,
        )
        if edge.key() in seen:
            return
        seen.add(edge.key())
        edges.append(edge)

    for entry in record.links:
        relation = entry.get("relation") if isinstance(entry, dict) else None
        add(_entry_target(entry), relation or "related", VIA_FRONTMATTER)

    for entry in record.evolution:
        relation = entry.get("relation") if isinstance(entry, dict) else None
        add(_entry_target(entry), relation or "evolved_from", VIA_EVOLUTION)

    for target in parse_wikilinks(f"{record.summary}\n{record.body}"):
        add(target, "related", VIA_WIKILINK)

    if record.supersedes:
        # An L3 promotion clone also carries ``supersedes`` but is not a
        # correction replacement: it records provenance, not invalidation, so
        # only a real supersession closes the target's validity interval.
        promotes = record.level == "L3" and not record.correction_kind
        add(str(record.supersedes), "promotes" if promotes else "supersedes", VIA_EVOLUTION)
        if not promotes:
            add(
                str(record.supersedes),
                "invalidates",
                VIA_EVOLUTION,
                invalidated_reason=f"superseded by {record.id}",
            )
    if record.superseded_by:
        add(str(record.superseded_by), "superseded_by", VIA_EVOLUTION)

    return edges


def _merge_edges(edges: Iterable[DerivedEdge]) -> list[DerivedEdge]:
    merged: dict[tuple[str, str, str, str], DerivedEdge] = {}
    for edge in edges:
        merged[edge.key()] = edge
    return list(merged.values())


def _insert_edges(store: ScopeStore, edges: list[DerivedEdge]) -> None:
    """Insert a batch of edges with one statement per bounded chunk."""
    if not edges:
        return
    updated_at = utc_now_iso()
    placeholders = "(" + ", ".join("?" for _ in _INSERT_COLUMNS) + ")"
    columns = ", ".join(_INSERT_COLUMNS)
    chunk_size = min(
        _MAX_INSERT_CHUNK,
        store.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) // len(_INSERT_COLUMNS),
    )
    with store.conn:
        for start in range(0, len(edges), chunk_size):
            chunk = edges[start : start + chunk_size]
            values = ", ".join(placeholders for _ in chunk)
            params = [value for edge in chunk for value in edge.as_row(updated_at)]
            store.conn.execute(
                f"INSERT INTO memory_links({columns}) VALUES {values}",
                tuple(params),
            )


# ---------------------------------------------------------------------------
# Explicit and authored edges
# ---------------------------------------------------------------------------


def replace_explicit_links(store: ScopeStore) -> int:
    """Rebuild every authored edge for this scope from canonical records.

    Resolution is same-scope and exact-ID only. Deleted or cross-scope targets
    become dangling rows so inspection can report them without traversal.
    """
    rows = store.conn.execute("SELECT * FROM memories").fetchall()
    known_ids = {row["id"] for row in rows}
    records = (
        store._row_to_record(row)
        for row in rows
        if row["links"] not in (None, "", "[]")
        or row["evolution"] not in (None, "", "[]")
        or row["supersedes"]
        or row["superseded_by"]
        or "[[" in row["summary"]
        or "[[" in row["body"]
    )
    edges = _merge_edges(edge for record in records for edge in authored_edges(record, known_ids))
    with store.conn:
        store.conn.execute("DELETE FROM memory_links WHERE origin = ?", (ORIGIN_EXPLICIT,))
    _insert_edges(store, edges)
    return len(edges)


# ---------------------------------------------------------------------------
# Automatic embedding neighbors
# ---------------------------------------------------------------------------


def _ensure_vector_seq(store: ScopeStore, memory_id: str, *, force_bump: bool = False) -> int:
    vec_seqs: dict[str, int] | None = getattr(store, "_vector_seqs", None)
    if vec_seqs is None:
        vec_seqs = {}
        store._vector_seqs = vec_seqs
    if force_bump or memory_id not in vec_seqs:
        seq = int(getattr(store, "_vector_seq_counter", 0)) + 1
        store._vector_seq_counter = seq
        vec_seqs[memory_id] = seq
        return seq
    return vec_seqs[memory_id]


def _vector_rows(
    store: ScopeStore,
    *,
    ids: set[str] | None = None,
    entities_by_id: dict[str, list[Any]] | None = None,
) -> list[tuple[MemoryRecord, list[float], float, str, str | None, int]]:
    """Load eligible records with usable vectors in one batched query.

    The returned tuple is ``(record, vector, norm, space_key,
    content_fingerprint, dimension)`` so freshness can be judged without a
    second query per record.
    """
    if ids is not None and not ids:
        return []
    where = " WHERE m.id IN (SELECT value FROM json_each(?))" if ids is not None else ""
    rows = store.conn.execute(
        "SELECT m.*, v.vector_json AS _vector_json, v.space_key AS _space_key, "
        "v.content_fingerprint AS _content_fingerprint, v.dim AS _vector_dim "
        "FROM memories AS m JOIN vector_embeddings AS v ON v.memory_id = m.id" + where,
        (json.dumps(sorted(ids)),) if ids is not None else (),
    ).fetchall()
    usable: list[tuple[MemoryRecord, list[float], float, str, str | None, int]] = []
    cache: dict[str, tuple[str, list[float], float]] = getattr(store, "_vector_cache", {})
    for row in rows:
        record = (
            store._row_to_record(row)
            if entities_by_id is None
            else store._row_to_record(row, entities=entities_by_id[row["id"]])
        )
        if not is_eligible(record):
            continue
        vjson = row["_vector_json"]
        cached = cache.get(record.id)
        if cached is not None and cached[0] == vjson:
            vector, norm = cached[1], cached[2]
            if norm <= 0.0 or not math.isfinite(norm):
                continue
            _ensure_vector_seq(store, record.id, force_bump=False)
        else:
            try:
                loaded_vector = json.loads(vjson)
            except (TypeError, ValueError):
                continue
            coerced = coerce_vector(loaded_vector)
            if coerced is None:
                continue
            vector = coerced
            norm = math.sqrt(sum(map(mul, vector, vector)))
            if norm <= 0.0 or not math.isfinite(norm):
                continue
            cache[record.id] = (vjson, vector, norm)
            _ensure_vector_seq(store, record.id, force_bump=True)
        usable.append(
            (
                record,
                vector,
                norm,
                str(row["_space_key"] or ""),
                row["_content_fingerprint"],
                int(row["_vector_dim"]),
            )
        )
    return usable


def _fresh_vector_rows(
    store: ScopeStore,
    *,
    space_key: str,
    dimensions: int,
    ids: set[str] | None = None,
    entities_by_id: dict[str, list[Any]] | None = None,
) -> list[tuple[MemoryRecord, list[float], float, str]]:
    """Eligible rows whose persisted metadata exactly matches the current space."""
    fresh: list[tuple[MemoryRecord, list[float], float, str]] = []
    for record, vector, norm, row_space, fingerprint, row_dim in _vector_rows(
        store, ids=ids, entities_by_id=entities_by_id
    ):
        if row_space != space_key or row_dim != dimensions or len(vector) != dimensions:
            continue
        current_fingerprint = record_fingerprint(store, record)
        if fingerprint != current_fingerprint:
            continue
        fresh.append((record, vector, norm, current_fingerprint))
    return fresh


def _legacy_cosine(a: list[float], b: list[float], norm_a: float, norm_b: float) -> float:
    denom = norm_a * norm_b
    if not (denom > 0.0 and math.isfinite(denom)):
        return -math.inf
    return float(sum(map(mul, a, b))) / denom


def _automatic_pair_scorer(
    dimensions: int,
) -> Callable[[list[float], list[float], float, float], float]:
    """Return exact scores for potential links and a sentinel for clear misses."""
    sumprod: Callable[[list[float], list[float]], float] | None = getattr(math, "sumprod", None)
    if sumprod is None:
        return _legacy_cosine

    # Cauchy-Schwarz bounds the sum of absolute products by the norm product.
    # Leave room for rounding in both dot products; use the original score
    # for any potential hit so the threshold, ties and stored scores stay exact.
    cutoff = AUTOMATIC_THRESHOLD - 8 * dimensions * math.ulp(1.0)
    rejected = -math.inf

    def score(a: list[float], b: list[float], norm_a: float, norm_b: float) -> float:
        # _vector_rows already drops non-positive/non-finite norms; keep the
        # guard so a weakened filter can never raise instead of skipping.
        denom = norm_a * norm_b
        if not (denom > 0.0 and math.isfinite(denom)):
            return rejected
        if (
            sumprod(a, b) < cutoff * denom
            # Only use the bound when squared norms are well within float range.
            and 2.0**-500 <= norm_a <= 2.0**500
            and 2.0**-500 <= norm_b <= 2.0**500
        ):
            return rejected
        return float(sum(map(mul, a, b))) / denom

    return score


def _automatic_edges(store: ScopeStore) -> list[DerivedEdge]:
    """Compute the bounded automatic-neighbor selection for one scope."""
    space = store.current_embedding_space()
    if space is None:
        return []
    with store.read_snapshot():
        entity_ids: dict[str, set[str]] = defaultdict(set)
        entities_by_id: dict[str, list[Any]] = {}
        parsed_entities: dict[str, tuple[list[Any], set[str]]] = {}
        for row in store.conn.execute("SELECT id, entities FROM memories"):
            raw_entities = row["entities"]
            cached = parsed_entities.get(raw_entities)
            if cached is None:
                entities = _parse_json_list(raw_entities)
                labels = {normalize_entity(str(entity)) for entity in entities} - {""}
                parsed_entities[raw_entities] = (entities, labels)
            else:
                entities, labels = cached
            entities_by_id[row["id"]] = entities
            for label in labels:
                entity_ids[label].add(row["id"])
        shared_ids = {
            memory_id
            for members in entity_ids.values()
            if len(members) > 1
            for memory_id in members
        }
        candidates = _fresh_vector_rows(
            store,
            space_key=space.key,
            dimensions=int(space.dimensions),
            ids=None if shared_ids and len(shared_ids) == len(entities_by_id) else shared_ids,
            entities_by_id=entities_by_id,
        )
    if len(candidates) < 2:
        return []

    by_id: dict[str, tuple[MemoryRecord, list[float], float, str]] = {
        record.id: (record, vector, norm, fingerprint)
        for record, vector, norm, fingerprint in candidates
    }
    # Pairing by shared entity keeps the comparison set bounded and prevents
    # unrelated records from ever being scored against each other. Because
    # cosine similarity is symmetric, score each undirected pair once and
    # cache unchanged vector-sequence pairs across writes.
    undirected_pairs: set[tuple[str, str]] = set()
    for members in entity_ids.values():
        if len(members) < 2:
            continue
        unique_members = sorted(members & by_id.keys())
        for idx, u_id in enumerate(unique_members):
            for v_id in unique_members[idx + 1 :]:
                undirected_pairs.add((u_id, v_id))

    vec_seqs: dict[str, int] = getattr(store, "_vector_seqs", {})
    pair_cache: dict[tuple[str, str, int, str, int], float] | None = getattr(
        store, "_pair_cosine_cache", None
    )
    if pair_cache is None:
        pair_cache = {}
        store._pair_cosine_cache = pair_cache

    score_pair = _automatic_pair_scorer(int(space.dimensions))
    ranked: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for u_id, v_id in undirected_pairs:
        _u_record, u_vector, u_norm, u_fp = by_id[u_id]
        _v_record, v_vector, v_norm, v_fp = by_id[v_id]
        u_seq = vec_seqs.get(u_id) or hash(u_fp)
        v_seq = vec_seqs.get(v_id) or hash(v_fp)
        cache_key = (space.key, u_id, u_seq, v_id, v_seq)
        score = pair_cache.get(cache_key)
        if score is None:
            score = score_pair(u_vector, v_vector, u_norm, v_norm)
            pair_cache[cache_key] = score
        if not math.isfinite(score) or score < AUTOMATIC_THRESHOLD:
            continue
        ranked[u_id].append((score, v_id))
        ranked[v_id].append((score, u_id))

    edges: list[DerivedEdge] = []
    for source_id, scored in ranked.items():
        scored.sort(key=lambda item: (-item[0], item[1]))
        source_record, _vector, _norm, source_fp = by_id[source_id]
        for score, target_id in scored[:AUTOMATIC_LIMIT]:
            target_record, _tvec, _tnorm, target_fp = by_id[target_id]
            edges.append(
                DerivedEdge(
                    source_id=source_id,
                    target_id=target_id,
                    relation="similar",
                    origin=ORIGIN_AUTOMATIC,
                    via=VIA_EMBEDDING,
                    score=score,
                    backend=space.backend,
                    model=space.model,
                    dimensions=int(space.dimensions),
                    algorithm=space.algorithm,
                    space_key=space.key,
                    source_fingerprint=source_fp,
                    target_fingerprint=target_fp,
                )
            )
    return edges


def recompute_automatic_links(
    store: ScopeStore,
    *,
    refresh_embeddings: bool = True,
) -> int:
    """Recompute every automatic edge in this scope from fresh vectors.

    A content, entity, membership, lifecycle or deletion change can alter
    *other* records' rankings, so selection is scope-wide rather than local to
    the changed record. ``refresh_embeddings`` first reconciles unknown legacy
    metadata, stale content fingerprints and provider-space transitions; only
    rows in the final effective space are eligible for comparison.
    """
    if refresh_embeddings:
        store.refresh_embeddings()
    edges = _automatic_edges(store)
    with store.conn:
        store.conn.execute("DELETE FROM memory_links WHERE origin = ?", (ORIGIN_AUTOMATIC,))
    _insert_edges(store, edges)
    return len(edges)


def refresh_scope_links(
    store: ScopeStore,
    *,
    refresh_embeddings: bool = True,
) -> dict[str, int]:
    """Rebuild authored and automatic edges for one scope.

    Called after every managed write, deletion and sync pass. It never writes
    canonical Markdown, so repeated calls converge to the same derived state
    without churn or unrelated-record rewrites.
    """
    explicit = replace_explicit_links(store)
    automatic = recompute_automatic_links(store, refresh_embeddings=refresh_embeddings)
    _mark_links_current(store)
    return {"explicit": explicit, "automatic": automatic}


# ---------------------------------------------------------------------------
# Inspection API (consumed by graph/doctor surfaces)
# ---------------------------------------------------------------------------


def _row_to_link(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "source_id": row["source_id"],
        "target_id": row["target_id"],
        "relation": row["relation"],
        "origin": row["origin"],
        "via": row["via"],
        "score": float(row["score"]) if row["score"] is not None else None,
        "backend": row["backend"],
        "model": row["model"],
        "dimensions": row["dimensions"],
        "algorithm": row["algorithm"],
        "space_key": row["space_key"],
        "dangling": bool(row["dangling"]),
        "valid_from": row["valid_from"],
        "valid_to": row["valid_to"],
        "invalidated_reason": row["invalidated_reason"],
    }


def get_memory_links(
    store: ScopeStore,
    memory_id: str | None = None,
    *,
    direction: str = "both",
    origins: tuple[str, ...] | None = None,
    include_dangling: bool = False,
) -> list[dict[str, Any]]:
    """Return derived edges for inspection without any canonical write."""
    clauses: list[str] = []
    params: list[Any] = []
    if memory_id is not None:
        if direction == "out":
            clauses.append("source_id = ?")
            params.append(memory_id)
        elif direction == "in":
            clauses.append("target_id = ?")
            params.append(memory_id)
        else:
            clauses.append("(source_id = ? OR target_id = ?)")
            params.extend([memory_id, memory_id])
    if origins:
        placeholders = ",".join("?" for _ in origins)
        clauses.append(f"origin IN ({placeholders})")
        params.extend(origins)
    if not include_dangling:
        clauses.append("dangling = 0")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = store.conn.execute(
        "SELECT * FROM memory_links" + where + " ORDER BY origin, source_id, target_id, relation",
        tuple(params),
    ).fetchall()
    return [_row_to_link(row) for row in rows]


def get_automatic_neighbors(store: ScopeStore, memory_id: str) -> list[dict[str, Any]]:
    """Automatic neighbors of ``memory_id`` in deterministic selection order."""
    rows = store.conn.execute(
        "SELECT * FROM memory_links WHERE source_id = ? AND origin = ? AND dangling = 0 "
        "ORDER BY score DESC, target_id",
        (memory_id, ORIGIN_AUTOMATIC),
    ).fetchall()
    return [_row_to_link(row) for row in rows]


def get_dangling_memory_links(
    store: ScopeStore,
    memory_id: str | None = None,
) -> list[dict[str, Any]]:
    """Authored links that do not resolve to a same-scope memory ID."""
    clauses = ["dangling = 1"]
    params: list[Any] = []
    if memory_id is not None:
        clauses.append("source_id = ?")
        params.append(memory_id)
    rows = store.conn.execute(
        "SELECT * FROM memory_links WHERE "
        + " AND ".join(clauses)
        + " ORDER BY source_id, target_id, relation, origin",
        tuple(params),
    ).fetchall()
    return [_row_to_link(row) for row in rows]


def link_status(store: ScopeStore) -> dict[str, Any]:
    """Report effective backend metadata and derived-edge counts."""
    space = store.current_embedding_space()
    counts = {
        str(row["origin"]): int(row["n"])
        for row in store.conn.execute(
            "SELECT origin, COUNT(*) AS n FROM memory_links GROUP BY origin"
        ).fetchall()
    }
    dangling = int(
        store.conn.execute("SELECT COUNT(*) AS n FROM memory_links WHERE dangling = 1").fetchone()[
            "n"
        ]
    )
    return {
        "space": space.to_dict() if space is not None else None,
        "origins": counts,
        "dangling": dangling,
    }
