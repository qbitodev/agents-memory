"""Lifecycle invariants: extraction, L1-L3 gates, telemetry, review, GC, skills."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_memory.consolidate import (
    _stage_l3_candidate,
    apply_telemetry,
    get_extraction_prompt_and_schema,
    ingest_extracted_atoms,
    review_staging,
    run_gc,
)
from agent_memory.models import (
    CandidateAtom,
    MemoryRecord,
    MemorySource,
    TelemetryItem,
)
from agent_memory.skills import create_skill, match_skills, record_skill_outcome
from agent_memory.store import ScopeStore


def _store(tmp_path: Path) -> ScopeStore:
    return ScopeStore(tmp_path / "proj", scope="project", is_project=True)


def _add(store: ScopeStore, memory_id: str, summary: str, **kwargs) -> MemoryRecord:
    record = MemoryRecord(
        id=memory_id,
        type=kwargs.pop("type", "semantic"),
        summary=summary,
        status=kwargs.pop("status", "verified"),
        level=kwargs.pop("level", "L1"),
        source=kwargs.pop("source", MemorySource(session_id="sx")),
        **kwargs,
    )
    return store.upsert_record(record)


def _recall_labels(store: ScopeStore, memory_id: str) -> list[str]:
    with sqlite3.connect(Path(store.scope_dir) / "memory.db") as conn:
        return [
            row[0]
            for row in conn.execute(
                "SELECT label FROM recall_events WHERE memory_id = ?", (memory_id,)
            )
        ]


def _old(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat().replace("+00:00", "Z")


# --- Tier 1 extraction prompt + parse ---


def test_extraction_prompt_and_schema_shape():
    bundle = get_extraction_prompt_and_schema([{"role": "user", "content": "use pnpm"}], ["mem_a"])
    assert "JSON" in bundle["instructions"] and "mem_a" in bundle["instructions"]
    schema = bundle["schema"]["properties"]
    assert schema["atoms"]["maxItems"] == 10
    assert set(schema["telemetry"]["items"]["properties"]["label"]["enum"]) == {
        "used",
        "ignored",
        "harmful",
    }


def test_ingest_gate_order_provenance(tmp_path: Path):
    store = _store(tmp_path)
    _add(store, "old", "Use npm here", status="provisional")
    result = ingest_extracted_atoms(
        store,
        "sx",
        [
            CandidateAtom(
                type="semantic",
                summary="Use pnpm instead of npm",
                confidence="user-stated",
                contradicts_id="old",
            )
        ],
        agent="omp",
    )
    assert result["superseded"] == ["old"] and result["created"]
    assert store.get_record("old").status == "archived"
    assert store.get_record(result["created"][0]).source.agent == "omp"


def test_ingest_l2_merge_then_status_gate(tmp_path: Path):
    store = _store(tmp_path)
    first = ingest_extracted_atoms(
        store,
        "s1",
        [CandidateAtom(type="semantic", summary="We use pnpm", confidence="user-stated")],
    )
    second = ingest_extracted_atoms(
        store,
        "s2",
        [CandidateAtom(type="semantic", summary="We use pnpm", confidence="user-stated")],
    )
    assert second["merged"] == first["created"] and not second["created"]
    merged = store.get_record(first["created"][0])
    assert merged.level == "L2" and merged.recall_count == 1
    inferred = ingest_extracted_atoms(
        store,
        "s3",
        [
            CandidateAtom(
                type="semantic",
                summary="A totally unrelated observation",
                confidence="agent-inferred",
            )
        ],
    )
    assert store.get_record(inferred["created"][0]).status == "provisional"


def test_ingest_open_loops_record_agent(tmp_path: Path):
    store = _store(tmp_path)
    ingest_extracted_atoms(store, "sx", [], open_loops=["finish the migration"], agent="omp")
    episodic = next(r for r in store.list_records(type="episodic") if "sx" in r.summary)
    assert episodic.source.agent == "omp"
    assert "finish the migration" in episodic.body


# --- telemetry ---


def test_apply_telemetry_label_and_outcome(tmp_path: Path):
    store = _store(tmp_path)
    _add(store, "m1", "fact one")
    _add(store, "m2", "fact two")
    result = apply_telemetry(
        store,
        [
            {"memory_id": "m1", "outcome": "used", "reason": "cited"},  # outcome alias
            {"memory_id": "m2", "label": "ignored"},  # label key
        ],
        session_id="sx",
    )
    assert result["used"] == ["m1"] and result["ignored"] == ["m2"]
    assert _recall_labels(store, "m1") == ["used"] and _recall_labels(store, "m2") == ["ignored"]
    assert store.get_record("m1").recall_count == 1
    assert store.get_record("m2").ignored_count == 1


def test_apply_telemetry_harmful_archives_at_two_flags(tmp_path: Path):
    store = _store(tmp_path)
    _add(store, "bad", "outdated claim")
    first = apply_telemetry(store, [TelemetryItem("bad", "harmful", "wrong")], session_id="s1")
    assert first["auto_archived"] == [] and store.get_record("bad").status == "staged"
    second = apply_telemetry(store, [TelemetryItem("bad", "harmful", "wrong")], session_id="s2")
    assert second["auto_archived"] == ["bad"] and store.get_record("bad").status == "archived"


def test_stage_l3_candidate_idempotent_and_core_skip(tmp_path: Path):
    store = _store(tmp_path)
    base = _add(store, "base", "Always use pnpm in this repo")
    one = _stage_l3_candidate(store, base, "sx")
    two = _stage_l3_candidate(store, base, "sx")
    assert one is not None and one.id == two.id  # at most one staged core_* per source
    assert one.supersedes == "base" and one.level == "L3"
    review_staging(store, "approve", memory_id=one.id, promote_to_core=True)
    assert "Always use pnpm in this repo" in store.read_core_md()
    assert _stage_l3_candidate(store, base, "sx") is None  # already in core.md


def test_telemetry_promotes_at_recall_threshold(tmp_path: Path):
    store = _store(tmp_path)
    _add(store, "hit", "popular fact")
    for session in ("s1", "s2"):
        apply_telemetry(store, [{"memory_id": "hit", "label": "used"}], session_id=session)
    result = apply_telemetry(store, [{"memory_id": "hit", "label": "used"}], session_id="s3")
    assert result["promoted"] and result["promoted"][0].startswith("core_")
    candidate = store.get_record(result["promoted"][0])
    assert candidate.level == "L3" and candidate.supersedes == "hit"


# --- review staging ---


def test_review_approve_cleans_redundant_core_candidates(tmp_path: Path):
    store = _store(tmp_path)
    candidate = _stage_l3_candidate(store, _add(store, "src", "Rule worth promoting"), "sx")
    _add(store, "other", "Unrelated staged", level="L3", status="staged", supersedes="zzz")
    _add(store, "dup", "Rule worth promoting", level="L3", status="staged", supersedes="src")
    result = review_staging(store, "approve", memory_id=candidate.id, promote_to_core=True)
    assert result["ok"] and result["promoted_to_core"]
    assert result["cleaned_core_candidates"] == ["dup"]
    assert store.get_record("dup") is None  # redundant candidate deleted
    assert store.get_record("other") is not None  # unrelated candidate untouched
    assert store.get_record(candidate.id) is not None  # approved candidate survives


def test_review_reject_deletes_staged(tmp_path: Path):
    store = _store(tmp_path)
    _add(store, "doomed", "stale draft", status="staged")
    result = review_staging(store, "reject", memory_id="doomed")
    assert result["ok"] and store.get_record("doomed") is None


def test_review_requires_staged_record(tmp_path: Path):
    store = _store(tmp_path)
    _add(store, "live", "active record")
    assert review_staging(store, "approve", memory_id="live")["ok"] is False
    assert review_staging(store, "approve")["ok"] is False


# --- skills ---


def test_create_skill_generates_mem_id_and_title(tmp_path: Path):
    store = _store(tmp_path)
    record = create_skill(
        store,
        "use-pnpm",
        "Always use pnpm.\n1. pnpm install",
        {"tool": "pnpm"},
        agent="omp",
        session_id="sx",
    )
    assert record.id.startswith("mem_")
    assert record.summary == "Always use pnpm."
    assert record.source.agent == "omp" and record.source.session_id == "sx"
    assert (Path(store.scope_dir) / record.rel_path).is_file()
    matches = match_skills("pnpm install", [store], context={"tool": "pnpm"})
    assert record.id in [m.id for m in matches]


def test_create_skill_slug_dir_and_explicit_id(tmp_path: Path):
    store = _store(tmp_path)
    record = create_skill(
        store, "Resolving Contradicting Memories", "1. Check status", {}, record_id="mem_explicit_1"
    )
    assert record.id == "mem_explicit_1"
    assert "resolving-contradicting-memories" in str(record.rel_path)
    # slug-named skills stay resolvable by name for outcome telemetry
    outcome = record_skill_outcome(store, "resolving-contradicting-memories", True)
    assert outcome is not None and outcome.recall_count == 1


# --- GC ---


def test_gc_archives_decayed_and_protects_verified_l3(tmp_path: Path):
    store = _store(tmp_path)
    _add(
        store,
        "stale",
        "old episodic note",
        type="episodic",
        status="provisional",
        source=MemorySource(session_id="old"),
    )
    _add(store, "fresh", "recent episodic note", type="episodic")
    _add(store, "l3", "promoted rule", level="L3")
    _add(store, "verified", "user preference")
    Path(store.scope_dir / "memories" / "episodic" / "2026" / "01").mkdir(
        parents=True, exist_ok=True
    )
    stale = store.get_record("stale")
    stale.created_at = _old(200)
    store.upsert_record(stale)
    fresh = store.get_record("fresh")
    fresh.created_at = _old(1)
    store.upsert_record(fresh)
    protected = store.get_record("l3")
    protected.created_at = _old(400)
    store.upsert_record(protected)

    metrics = run_gc(store, archive_days=90)
    assert metrics["archived"] == 1
    assert store.get_record("stale").status == "archived"
    assert store.get_record("fresh").status != "archived"
    assert store.get_record("l3").status != "archived"
    assert store.get_record("verified").status != "archived"
