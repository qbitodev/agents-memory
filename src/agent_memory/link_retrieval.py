"""Bounded one-hop memory-link expansion for retrieval.

Search keeps the authored/automatic graph separate from the entity graph. After
the direct FTS, entity and vector channels produce candidates for one scope,
this module expands at most :data:`LINK_SEED_LIMIT` direct seeds by at most
:data:`LINK_NEIGHBORS_PER_SEED` eligible outgoing neighbors, for no more than
:data:`LINK_CANDIDATE_LIMIT` unique candidates in that scope. Expanded records
never become seeds, so traversal is exactly one hop and cannot recurse through
a cycle.

Both endpoints are re-read from the current index before use: an ineligible
(staged/quarantined, archived when excluded, or superseded) seed contributes
nothing, and an ineligible target is skipped rather than surfaced. Edges are
scope-local because the source and target records are resolved through the
same :class:`~agent_memory.store.ScopeStore`. Dangling authored targets are
never traversed.

All reads are batched: one statement for the outgoing edges of every seed and
one for the union of seed/target records, regardless of fan-out.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .eligibility import is_eligible
from .models import MemoryRecord

if TYPE_CHECKING:  # pragma: no cover - avoids a runtime import cycle
    from .store import ScopeStore

LINK_SEED_LIMIT = 5
"""Maximum direct seeds expanded per scope."""

LINK_NEIGHBORS_PER_SEED = 3
"""Maximum eligible neighbors retained per seed."""

LINK_CANDIDATE_LIMIT = 15
"""Maximum unique expanded candidates per scope."""


@dataclass(frozen=True)
class ExpandedLink:
    """One neighbor reached from a direct seed in a single bounded hop."""

    record: MemoryRecord
    seed_id: str
    relation: str
    origin: str
    via: str
    score: float | None = None
    backend: str | None = None
    model: str | None = None
    dimensions: int | None = None
    algorithm: str | None = None
    direction: str = "out"
    dangling: bool = False


def _eligible_target(record: MemoryRecord, *, include_archived: bool) -> bool:
    if include_archived:
        return record.status != "staged"
    return is_eligible(record)


def _ordered_neighbors(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate target IDs and order authored intent before similarity.

    A target reachable through both a frontmatter/wikilink relation and an
    automatic embedding edge is one neighbor, reported through the authored
    edge. Authored neighbors sort by relation then target ID; automatic
    neighbors sort by descending cosine then target ID, matching the derived
    top-three selection order.
    """
    by_target: dict[str, dict[str, Any]] = {}
    for row in rows:
        target = str(row["target_id"])
        current = by_target.get(target)
        if current is None:
            by_target[target] = row
            continue
        current_explicit = current["origin"] == "explicit"
        row_explicit = row["origin"] == "explicit"
        if row_explicit and not current_explicit:
            by_target[target] = row
        elif row_explicit == current_explicit and row_explicit:
            if (str(row["relation"]), str(row["via"])) < (
                str(current["relation"]),
                str(current["via"]),
            ):
                by_target[target] = row
        elif row_explicit == current_explicit and not row_explicit:
            row_score = float(row["score"] or 0.0)
            current_score = float(current["score"] or 0.0)
            if (row_score, target) > (current_score, target):
                by_target[target] = row

    explicit = sorted(
        (row for row in by_target.values() if row["origin"] == "explicit"),
        key=lambda row: (str(row["relation"]), str(row["target_id"]), str(row["via"])),
    )
    automatic = sorted(
        (row for row in by_target.values() if row["origin"] != "explicit"),
        key=lambda row: (-float(row["score"] or 0.0), str(row["target_id"])),
    )
    return [*explicit, *automatic]


def select_link_expansion(
    store: ScopeStore,
    seeds: Sequence[MemoryRecord | str] | None,
    *,
    type_filter: str | None = None,
    include_archived: bool = False,
) -> list[ExpandedLink]:
    """Return the bounded, eligible one-hop expansion for ``seeds``.

    ``seeds`` is expected in retrieval order; only the first
    :data:`LINK_SEED_LIMIT` distinct IDs are considered. Targets already in
    the seed set are skipped (a back-edge must not inflate a direct match),
    and a target reached from several seeds is expanded once.
    """
    seed_ids: list[str] = []
    for seed in seeds or []:
        if isinstance(seed, MemoryRecord):
            memory_id = seed.id
        else:  # defensive: accept a bare ID from internal callers
            memory_id = str(seed)
        if memory_id and memory_id not in seed_ids:
            seed_ids.append(memory_id)
    seed_ids = seed_ids[:LINK_SEED_LIMIT]
    if not seed_ids:
        return []

    placeholders = ",".join("?" for _ in seed_ids)
    rows = store.conn.execute(
        "SELECT source_id, target_id, relation, origin, via, score, backend, model, "
        "dimensions, algorithm, dangling FROM memory_links "
        f"WHERE source_id IN ({placeholders}) AND dangling = 0 "
        "AND origin IN ('explicit', 'automatic') "
        "AND (relation IS NULL OR relation <> 'invalidates') "
        "AND (valid_to IS NULL)",
        tuple(seed_ids),
    ).fetchall()
    by_source: dict[str, list[dict[str, Any]]] = {seed_id: [] for seed_id in seed_ids}
    target_ids: set[str] = set()
    for row in rows:
        entry = dict(row)
        by_source.setdefault(str(entry["source_id"]), []).append(entry)
        target_ids.add(str(entry["target_id"]))

    record_ids = list(dict.fromkeys([*seed_ids, *sorted(target_ids)]))
    records = store.get_records(record_ids)

    seed_set = set(seed_ids)
    eligible_seeds: list[str] = []
    for seed_id in seed_ids:
        record = records.get(seed_id)
        if record is None or not _eligible_target(record, include_archived=include_archived):
            continue
        if type_filter is not None and record.type != type_filter:
            continue
        eligible_seeds.append(seed_id)

    expanded: list[ExpandedLink] = []
    seen_targets: set[str] = set()
    for seed_id in eligible_seeds:
        per_seed = 0
        for row in _ordered_neighbors(by_source.get(seed_id, [])):
            if per_seed >= LINK_NEIGHBORS_PER_SEED or len(expanded) >= LINK_CANDIDATE_LIMIT:
                break
            target_id = str(row["target_id"])
            if target_id in seed_set or target_id in seen_targets:
                continue
            target = records.get(target_id)
            if target is None or not _eligible_target(target, include_archived=include_archived):
                continue
            if type_filter is not None and target.type != type_filter:
                continue
            seen_targets.add(target_id)
            per_seed += 1
            expanded.append(
                ExpandedLink(
                    record=target,
                    seed_id=seed_id,
                    relation=str(row["relation"]),
                    origin=str(row["origin"]),
                    via=str(row["via"]),
                    score=float(row["score"]) if row["score"] is not None else None,
                    backend=str(row["backend"]) if row["backend"] is not None else None,
                    model=str(row["model"]) if row["model"] is not None else None,
                    dimensions=int(row["dimensions"]) if row["dimensions"] is not None else None,
                    algorithm=str(row["algorithm"]) if row["algorithm"] is not None else None,
                    direction="out",
                    dangling=False,
                )
            )
        if len(expanded) >= LINK_CANDIDATE_LIMIT:
            break
    return expanded
