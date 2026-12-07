"""Memory disputes, L3 review and garbage collection."""

from __future__ import annotations

import shutil
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from agent_memory._consolidation_ingest import (
    _embeddings_module,
    _get_active,
    _iso_to_datetime,
    _safe_log_event,
)
from agent_memory.core_ownership import append_core_bullet
from agent_memory.corrections import (
    approve_pending_amendment,
    close_correction_predecessor,
    is_correction_replacement,
    list_pending_amendments,
    precise_now_iso,
    reject_pending_amendment,
)
from agent_memory.eligibility import is_expired
from agent_memory.models import (
    MemoryRecord,
    utc_now_iso,
)
from agent_memory.security import (
    SecurityFinding,
    apply_quarantine,
    bind_payload_approval,
    normalize_script_descriptors,
    payload_approval_matches,
    scan_record,
)
from agent_memory.skill_sidecars import (
    apply_approved_scripts,
    descriptors_for_target,
    inspect_script_at,
    inspect_skill_scripts,
    remove_skill_script,
    target_collision,
)


def dispute_memory(
    store: Any,
    memory_id: str,
    reason: str,
    session_id: str = "manual",
) -> MemoryRecord | None:
    """Flag a memory as harmful: stage it for review and record the dispute reason."""
    record = _get_active(store, memory_id)
    if record is None:
        return None
    record.status = "staged"
    record.version += 1
    dispute = {
        "disputed_by_session": session_id,
        "disputed_at": utc_now_iso(),
        "dispute_reason": reason,
    }
    record.extra_provenance = list(record.extra_provenance) + [dispute]
    _safe_log_event(store, session_id, memory_id, "harmful", reason)
    try:
        saved = store.upsert_record(record)
        return saved if isinstance(saved, MemoryRecord) else record
    except Exception:
        return record


def _delete_redundant_core_candidates(store: Any, approved: MemoryRecord) -> list[str]:
    """Delete staged ``core_*`` L3 candidates superseded by ``approved``.

    Approving a record to ``core.md`` (or approving an L3 candidate directly)
    makes every other staged candidate for the same source record redundant;
    leaving them behind accumulates orphaned ``core_*.md`` files in staging.
    Returns the ids of the deleted candidates (excluding ``approved`` itself).
    """
    source_id = approved.supersedes if approved.level == "L3" else approved.id
    deleted: list[str] = []
    try:
        staged = store.list_records(status="staged", include_archived=True)
    except Exception:
        return deleted
    for candidate in staged or []:
        if candidate.id == approved.id or candidate.level != "L3":
            continue
        if candidate.supersedes and candidate.supersedes == source_id:
            try:
                store.delete_record(candidate.id)
                deleted.append(candidate.id)
            except Exception:
                continue
    return deleted


def review_staging(
    store: Any,
    action: Literal["list", "approve", "reject"] = "list",
    memory_id: str | None = None,
    promote_to_core: bool = False,
) -> dict[str, Any]:
    """Review queue for staged memories: list, approve (verify), or reject (delete)."""
    if action == "list":
        try:
            staged = store.list_records(status="staged", include_archived=False)
        except TypeError:
            staged = store.list_records(status="staged")
        except Exception:
            staged = []
        items: list[dict[str, Any]] = []
        for record in staged or []:
            scan = dict(record.security_scan or {})
            items.append(
                {
                    "id": record.id,
                    "type": record.type,
                    "level": record.level,
                    "status": record.status,
                    "summary": record.summary,
                    "supersedes": record.supersedes,
                    "trust": record.source.trust,
                    "security_findings": [dict(item) for item in (record.security_findings or [])],
                    "review_required": scan.get("review_required"),
                    "payload_bound_approval": payload_approval_matches(record),
                    "approval": scan.get("approval"),
                    "scripts": normalize_script_descriptors(scan.get("scripts")),
                    "scripts_error": scan.get("scripts_error"),
                    "kind": "staged",
                }
            )
        for record in list_pending_amendments(store):
            proposal = dict(record.pending_amendment or {})
            items.append(
                {
                    "id": record.id,
                    "type": record.type,
                    "level": record.level,
                    "status": record.status,
                    "summary": record.summary,
                    "supersedes": record.supersedes,
                    "trust": record.source.trust,
                    "security_findings": [
                        dict(item) for item in (proposal.get("security_findings") or [])
                    ],
                    "review_required": "pending-amendment",
                    "payload_bound_approval": payload_approval_matches(record),
                    "approval": (record.security_scan or {}).get("approval"),
                    "kind": "amendment",
                    "pending_amendment": proposal,
                }
            )
        return {
            "action": "list",
            "count": len(items),
            "items": items,
        }
    if not memory_id:
        return {"action": action, "error": "memory_id is required", "ok": False}
    record = _get_active(store, memory_id)
    if record is None:
        return {"action": action, "error": f"memory not found: {memory_id}", "ok": False}
    if (
        record.status != "staged"
        and isinstance(record.pending_amendment, dict)
        and action in ("approve", "reject")
    ):
        if action == "approve":
            return approve_pending_amendment(store, record.id)
        return reject_pending_amendment(store, record.id)
    if record.status != "staged":
        return {"action": action, "error": f"memory is not staged: {memory_id}", "ok": False}
    if action == "approve":
        previous_rel = record.rel_path or store.target_rel_path(record)
        script_state = inspect_skill_scripts(store, record)
        if script_state.unsafe:
            # The script path escapes the scope or is not a regular file:
            # never activate the bundle, only the earlier staging stands.
            return {
                "action": "approve",
                "ok": False,
                "memory_id": record.id,
                "error": "unsafe_skill_payload",
            }
        scan_payload = (
            {script_state.identity: script_state.raw}
            if script_state.raw is not None and script_state.identity is not None
            else None
        )
        record.security_findings = [
            finding.to_dict() for finding in scan_record(record, scripts=scan_payload)
        ]
        record.status = "verified"
        if not (record.supersedes and record.version > 1):
            record.version += 1
        target_rel = store.target_rel_path(record)
        collision = target_collision(store, target_rel, record.id, record.supersedes)
        if collision is not None:
            record.status = "staged"
            return {
                "action": "approve",
                "ok": False,
                "memory_id": record.id,
                "error": f"ownership_collision:{collision}",
            }
        if script_state.redacted is None and inspect_script_at(store, target_rel).present:
            # A script already at the final destination was never part of the
            # reviewed staged bundle (an archived/deleted predecessor can
            # leave one behind). Activating here would silently inherit it.
            record.status = "staged"
            return {
                "action": "approve",
                "ok": False,
                "memory_id": record.id,
                "error": "destination_sidecar_not_in_bundle",
            }
        # A correction replacement closes its predecessor only after the
        # replacement itself is safely active. L3 promotion clones carry
        # ``supersedes`` too but never replace their source.
        replaces_predecessor = bool(record.supersedes and is_correction_replacement(record))
        # Activation happens now, not when the staged proposal was created:
        # historical reads must not see the replacement as valid between its
        # proposal and this approval. Both sides share one timestamp so the
        # half-open intervals meet exactly.
        activation_time = precise_now_iso()
        if replaces_predecessor:
            record.effective_from = activation_time
        descriptors = descriptors_for_target(script_state, target_rel)
        bind_payload_approval(record, scripts=descriptors)
        try:
            saved = store.upsert_record(record)
        except Exception as exc:
            return {
                "action": "approve",
                "ok": False,
                "memory_id": record.id,
                "error": f"persistence_failed:{type(exc).__name__}",
            }
        script_error = apply_approved_scripts(store, saved, previous_rel, script_state)
        if script_error is not None:
            return {
                "action": "approve",
                "ok": False,
                "memory_id": saved.id,
                "status": saved.status,
                "error": f"script_persistence_failed:{script_error}",
            }
        predecessor_closure: dict[str, Any] | None = None
        if replaces_predecessor and record.supersedes:
            predecessor_closure = close_correction_predecessor(
                store, record.supersedes, saved.id, now=activation_time
            )
            if not predecessor_closure.get("ok"):
                # The replacement is our own just-approved candidate. Revert it
                # to staging so the good predecessor stays the only active
                # record, and report a recoverable failure instead of leaving a
                # silently inconsistent activation.
                with suppress(Exception):
                    saved.status = "staged"
                    store.upsert_record(saved)
                return {
                    "action": "approve",
                    "ok": False,
                    "memory_id": saved.id,
                    "status": saved.status,
                    "error": str(predecessor_closure.get("error") or "predecessor_close_failed"),
                    "recoverable": True,
                }
        should_promote_core = bool(promote_to_core or saved.level == "L3")
        swap_info = (
            append_core_bullet(store, saved, force_swap=True)
            if should_promote_core
            else {
                "promoted": False,
                "evicted_bullet": None,
                "demoted_record_id": None,
                "error": None,
            }
        )
        if should_promote_core and swap_info.get("error"):
            return {
                "action": "approve",
                "ok": False,
                "memory_id": saved.id,
                "status": saved.status,
                "promoted_to_core": False,
                "error": "core_persistence_failed",
            }
        cleaned = _delete_redundant_core_candidates(store, saved)
        approval = (saved.security_scan or {}).get("approval")
        fingerprint = approval.get("payload_fingerprint") if isinstance(approval, dict) else None
        return {
            "action": "approve",
            "ok": True,
            "memory_id": saved.id,
            "status": saved.status,
            "promoted_to_core": should_promote_core,
            "core_evicted": swap_info.get("evicted_bullet"),
            "core_demoted_id": swap_info.get("demoted_record_id"),
            "cleaned_core_candidates": cleaned,
            "payload_bound_approval": payload_approval_matches(saved),
            "payload_fingerprint": fingerprint,
            "approval": approval,
            "security_findings": [dict(item) for item in (saved.security_findings or [])],
            "scripts": normalize_script_descriptors((saved.security_scan or {}).get("scripts")),
        }
    if action == "reject":
        try:
            deleted = bool(store.delete_record(memory_id))
        except Exception as exc:
            return {
                "action": "reject",
                "ok": False,
                "memory_id": memory_id,
                "deleted": False,
                "error": f"persistence_failed:{type(exc).__name__}",
            }
        cleanup_error = remove_skill_script(store, record) if deleted else None
        if cleanup_error is not None:
            return {
                "action": "reject",
                "ok": False,
                "memory_id": memory_id,
                "deleted": deleted,
                "error": f"script_cleanup_failed:{cleanup_error}",
            }
        return {"action": "reject", "ok": deleted, "memory_id": memory_id, "deleted": deleted}
    return {"action": action, "error": f"unknown action: {action}", "ok": False}


def run_gc(store: Any, archive_days: int = 90) -> dict[str, int]:
    """Garbage-collect a scope: archive stale memories, merge near-duplicates, rotate transcripts."""
    metrics = {"archived": 0, "merged": 0, "quarantined": 0, "transcripts_rotated": 0, "removed": 0}
    try:
        records = store.list_records(include_archived=False)
    except TypeError:
        records = store.list_records()
    except Exception:
        records = []
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=int(archive_days))
    records_list = list(records or [])
    # Archive explicitly expired records (expires_at or ttl_policy) first.
    expired_ids = {
        r.id
        for r in records_list
        if r.status != "staged" and not getattr(r, "superseded_by", None) and is_expired(r, now)
    }
    for record in records_list:
        if record.id in expired_ids:
            try:
                store.archive_record(record.id)
                metrics["archived"] += 1
            except Exception:
                pass
    active = [
        r
        for r in records_list
        if r.status not in ("archived", "staged")
        and not getattr(r, "superseded_by", None)
        and r.id not in expired_ids
    ]
    for record in active:
        if _is_stale(record, cutoff):
            try:
                _archive_in_place(store, record)
                metrics["archived"] += 1
            except Exception:
                pass
    merged, quarantined = _merge_near_duplicates(store, active)
    metrics["merged"] = merged
    metrics["quarantined"] = quarantined
    try:
        scope_dir = Path(store.scope_dir)
    except Exception:
        scope_dir = None
    if scope_dir is not None:
        metrics["transcripts_rotated"] = _rotate_transcripts(scope_dir, cutoff)
    return metrics


def _is_stale(record: MemoryRecord, cutoff: datetime) -> bool:
    """True for unrecalled episodic or provisional L1 memories older than the cutoff."""
    if record.level != "L1" or (record.type != "episodic" and record.status != "provisional"):
        return False
    anchor = _iso_to_datetime(record.last_recalled_at) or _iso_to_datetime(record.created_at)
    return anchor is not None and anchor < cutoff and record.recall_count == 0


def _created_sort_key(value: str | None) -> datetime:
    parsed = _iso_to_datetime(value)
    if parsed is None:
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _body_block_contained(victim_body: str | None, keeper_body: str | None) -> bool:
    """True when the victim's non-blank lines appear contiguously, whole-line, in the keeper."""
    victim = "\n".join(ln.strip() for ln in (victim_body or "").splitlines() if ln.strip())
    if not victim:
        return True
    keeper = "\n".join(ln.strip() for ln in (keeper_body or "").splitlines() if ln.strip())
    return f"\n{victim}\n" in f"\n{keeper}\n"


def _merge_near_duplicates(store: Any, records: list[MemoryRecord]) -> tuple[int, int]:
    """Merge near-duplicate active records (same type, extremely high similarity).

    Both records are scanned before merging. Scanner-positive content is
    quarantined instead of merged, so a suspicious legacy duplicate can never
    be folded into (or retire) a good active record. Returns
    ``(merged_count, quarantined_count)``.
    """
    embeddings = _embeddings_module()
    merged = 0
    quarantined = 0
    scans: dict[int, list[SecurityFinding]] = {}
    tokens: dict[int, frozenset[str]] = {}

    def findings_for(item: MemoryRecord) -> list[SecurityFinding]:
        key = id(item)
        if key not in scans:
            scans[key] = scan_record(item)
        return scans[key]

    def tokens_for(item: MemoryRecord) -> frozenset[str]:
        key = id(item)
        if key not in tokens:
            tokens[key] = embeddings.jaccard_token_set(item.content, list(item.entities))
        return tokens[key]

    def invalidate(item: MemoryRecord) -> None:
        scans.pop(id(item), None)
        tokens.pop(id(item), None)

    by_type: dict[str, list[MemoryRecord]] = {}
    for record in records:
        if record.status not in ("archived", "staged") and not record.superseded_by:
            by_type.setdefault(record.type, []).append(record)
    for group in by_type.values():
        group.sort(key=lambda item: item.id)
        group.sort(key=lambda item: _created_sort_key(item.created_at))
        group.sort(key=lambda item: (item.recall_count, item.version), reverse=True)
        for index, record in enumerate(group):
            for other in group[index + 1 :]:
                if _is_retired(record):
                    break
                if _is_retired(other):
                    continue
                findings = findings_for(record) or findings_for(other)
                if findings:
                    victim = other if findings_for(other) else record
                    apply_quarantine(victim, findings)
                    try:
                        store.upsert_record(victim)
                        quarantined += 1
                    except Exception:
                        pass
                    finally:
                        invalidate(victim)
                    continue
                try:
                    jaccard = embeddings.jaccard_from_sets(tokens_for(record), tokens_for(other))
                except Exception:
                    continue
                if jaccard >= 0.75:
                    keeper, victim = _choose_keeper(record, other)
                    keeper.entities = list(
                        dict.fromkeys(list(keeper.entities) + list(victim.entities))
                    )
                    keeper.recall_count = max(keeper.recall_count, victim.recall_count)
                    keeper.ignored_count = max(keeper.ignored_count, victim.ignored_count)
                    keeper.version += 1
                    keeper.extra_provenance = list(keeper.extra_provenance) + [
                        {"merged_duplicate": victim.id, "merged_at": utc_now_iso()}
                    ]
                    if not _body_block_contained(victim.body, keeper.body):
                        keeper.body = (
                            (keeper.body or "").strip() + "\n" + (victim.body or "").strip()
                        )
                    try:
                        store.upsert_record(keeper)
                        _archive_in_place(store, victim, superseded_by=keeper.id)
                        merged += 1
                    except Exception:
                        pass
                    finally:
                        invalidate(keeper)
                        invalidate(victim)
    return merged, quarantined


def _is_retired(record: MemoryRecord) -> bool:
    return record.status == "archived" or bool(record.superseded_by)


def _archive_in_place(store: Any, record: MemoryRecord, superseded_by: str | None = None) -> None:
    """Archive ``record`` in the store and mirror it on the in-memory copy GC keeps using."""
    store.archive_record(record.id, superseded_by=superseded_by)
    record.status = "archived"
    record.superseded_by = superseded_by


def _choose_keeper(a: MemoryRecord, b: MemoryRecord) -> tuple[MemoryRecord, MemoryRecord]:
    return (b, a) if (b.recall_count, b.version) > (a.recall_count, a.version) else (a, b)


def _rotate_transcripts(scope_dir: Path, cutoff: datetime) -> int:
    """Rotate transcripts older than the cutoff into transcripts/archive/."""
    transcripts_dir = scope_dir / "transcripts"
    if not transcripts_dir.is_dir():
        return 0
    rotated = 0
    archive_dir = transcripts_dir / "archive"
    for entry in sorted(transcripts_dir.iterdir()):
        if not entry.is_file() or entry.suffix != ".jsonl":
            continue
        if datetime.fromtimestamp(entry.stat().st_mtime, tz=UTC) < cutoff:
            archive_dir.mkdir(parents=True, exist_ok=True)
            try:
                shutil.move(str(entry), str(archive_dir / entry.name))
                rotated += 1
            except OSError:
                continue
    return rotated
