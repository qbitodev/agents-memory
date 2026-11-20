"""Session-start candidate ranking and snapshot-bound hydration."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from .eligibility import is_eligible
from .history import parse_timestamp
from .models import MemoryRecord

if TYPE_CHECKING:
    from .store import ScopeStore


def _created_timestamp(record: MemoryRecord) -> float:
    parsed = parse_timestamp(record.created_at)
    return parsed.timestamp() if parsed is not None else 0.0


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
        if is_eligible(record) and record.id not in ignored_ids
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
        if not is_eligible(record) or record.id in ignored_ids:
            continue
        text = f"{record.summary} {record.body}".lower()
        (preferences if "prefer" in text else others).append(record)

    def _sort_key(record: MemoryRecord) -> tuple[int, float, str]:
        return (-record.recall_count, -_created_timestamp(record), record.id)

    return (sorted(preferences, key=_sort_key) + sorted(others, key=_sort_key))[:2]
