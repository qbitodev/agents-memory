"""Canonical revisions, validity intervals, and guarded correction transitions.

Markdown remains the source of truth. A same-ID amendment never rewrites the
previous body in place: it appends a snapshot to the record's nonrecursive
``revisions`` list, closes the old half-open validity interval at the new
activation timestamp, and makes the corrected content valid from that instant.

Guarded transitions
-------------------
* A clean provisional, non-core, never-reviewed target is amended immediately.
* A ``verified``/core-backed target, a target carrying an earlier payload
  approval, or a scanner-positive proposed payload receives a **pending
  amendment** instead. The approved content, status, version and owned core
  bullet stay byte-identical until an explicit review decision.
* Approval validates the proposal's base version *and* content fingerprint,
  snapshots the old content once, increments the version once, clears the
  proposal and rewrites only the durably owned core bullet.
* Rejection clears the proposal and records a content-free diagnostic.

Supersession creates a new ID. Gated replacements stay staged and leave the
predecessor usable; activation closes the predecessor's validity interval and
archives it. L3 promotion clones also carry ``supersedes`` but are not
correction replacements (see :func:`is_correction_replacement`).

Coordination is cooperative and scope-local (a file lock under ``working/``),
with explicit failure results instead of a new transaction/audit subsystem.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from agent_memory.core_ownership import core_content_lines, owner_id, update_owned_bullet
from agent_memory.models import MemoryRecord, MemorySource, TrustLevel, generate_memory_id
from agent_memory.redaction import redact_secrets, redact_structure
from agent_memory.security import (
    SCANNER_NAME,
    SCANNER_VERSION,
    SecurityFinding,
    bind_payload_approval,
    scan_record,
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


_fcntl: Any = None
try:  # pragma: no cover - platform dependent
    import fcntl as _fcntl_mod

    _fcntl = _fcntl_mod
except ImportError:  # pragma: no cover - Windows
    pass

_msvcrt: Any = None
try:  # pragma: no cover - platform dependent
    import msvcrt as _msvcrt_mod

    _msvcrt = _msvcrt_mod
except ImportError:  # pragma: no cover - POSIX
    pass

__all__ = [
    "amend_record",
    "apply_managed_content_change",
    "approve_pending_amendment",
    "close_correction_predecessor",
    "content_fingerprint",
    "is_core_backed",
    "is_correction_replacement",
    "list_pending_amendments",
    "needs_review",
    "precise_now_iso",
    "record_content_fingerprint",
    "reject_pending_amendment",
    "revision_snapshot",
    "scope_mutation",
    "supersede_record",
]

_MUTATION_LOCK_NAME = ".mutation.lock"
_LOCK_STATE = threading.local()
_FALLBACK_LOCKS: dict[str, threading.Lock] = {}
_FALLBACK_GUARDS: dict[str, threading.Lock] = {}
_FALLBACK_GLOBAL_GUARD = threading.Lock()


# ---------------------------------------------------------------------------
# Time and content fingerprints
# ---------------------------------------------------------------------------


def precise_now_iso() -> str:
    """Return a UTC timestamp with microsecond precision.

    Repeated close-together amendments must receive distinct activation
    instants, otherwise half-open validity intervals would overlap. The
    legacy second-precision ``created_at`` remains untouched.
    """
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _normalized_entities(entities: Any) -> list[str]:
    values = {str(entity).strip() for entity in (entities or []) if str(entity).strip()}
    return sorted(values)


def content_fingerprint(
    summary: str,
    body: str,
    entities: Any = None,
    categories: Any = None,
    metadata: Any = None,
) -> str:
    """Stable fingerprint of the reviewed content fields only.

    Telemetry, provenance, timestamps and filesystem location are excluded, so
    a proposal stays valid across an unchanged rebuild or telemetry update. A
    meaningful content/entity edit changes the fingerprint.
    """
    payload = {
        "summary": (summary or "").strip(),
        "body": (body or "").strip(),
        "entities": _normalized_entities(entities),
        "categories": sorted({str(c) for c in (categories or [])}),
        "metadata": metadata or {},
    }
    return _sha256_text(_canonical_json(payload))


def record_content_fingerprint(record: MemoryRecord) -> str:
    """Fingerprint of a record's currently approved/proposed content fields."""
    return content_fingerprint(
        record.summary, record.body, record.entities, record.categories, record.metadata
    )


def _redacted_payload(
    summary: str | None,
    body: str | None,
    entities: Any,
    categories: Any = None,
    metadata: Any = None,
) -> tuple[str, str, list[str], list[str], dict[str, Any]]:
    redacted_summary = redact_secrets(summary or "")
    redacted_body = redact_secrets(body or "")
    redacted_entities = [redact_secrets(str(entity)) for entity in (entities or [])]
    redacted_categories = [redact_secrets(str(c)) for c in (categories or [])]
    redacted_metadata = {}
    if isinstance(metadata, dict):
        for k, v in metadata.items():
            redacted_metadata[redact_secrets(str(k))] = (
                redact_secrets(v) if isinstance(v, str) else v
            )
    return (
        redacted_summary,
        redacted_body,
        list(dict.fromkeys(redacted_entities)),
        list(dict.fromkeys(redacted_categories)),
        redacted_metadata,
    )


# ---------------------------------------------------------------------------
# Cooperative scope mutation coordination
# ---------------------------------------------------------------------------


def _depth_state() -> dict[str, int]:
    state = getattr(_LOCK_STATE, "depths", None)
    if not isinstance(state, dict):
        state = {}
        _LOCK_STATE.depths = state
    return cast(dict[str, int], state)


def _fallback_lock(key: str) -> threading.Lock:
    with _FALLBACK_GLOBAL_GUARD:
        return _FALLBACK_LOCKS.setdefault(key, threading.Lock())


def _fallback_guard(key: str) -> threading.Lock:
    with _FALLBACK_GLOBAL_GUARD:
        return _FALLBACK_GUARDS.setdefault(key, threading.Lock())


def _try_lock(handle: Any, key: str) -> bool:
    if _fcntl is not None:
        try:
            _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError:
            return False
        return True
    # Serialize intra-process threads first, then coordinate cross-process
    # access via msvcrt byte-range locking when available on Windows.
    thread_lock = _fallback_lock(key)
    if not thread_lock.acquire(blocking=False):
        return False
    if _msvcrt is not None:
        try:
            handle.seek(0)
            _msvcrt.locking(handle.fileno(), _msvcrt.LK_NBLCK, 1)
        except OSError:
            thread_lock.release()
            return False
    return True


def _release_lock(handle: Any, key: str) -> None:
    if _fcntl is not None:
        with suppress(OSError):
            _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
        return
    if _msvcrt is not None:
        with suppress(OSError):
            handle.seek(0)
            _msvcrt.locking(handle.fileno(), _msvcrt.LK_UNLCK, 1)
    lock = _fallback_lock(key)
    if lock.locked():
        lock.release()


@contextmanager
def scope_mutation(store: Any, *, timeout: float = 10.0) -> Iterator[None]:
    """Serialize content-changing transitions for one scope.

    The guard is cooperative: it protects the system's own multi-file
    transitions (record Markdown + owned core, predecessor closure) from
    interleaving, but it is not a filesystem-wide transaction and cannot stop
    an external editor. Nested acquisitions by the same thread are reentrant.
    """
    lock_path = Path(store.scope_dir) / "working" / _MUTATION_LOCK_NAME
    key = str(lock_path)
    depths = _depth_state()
    if depths.get(key, 0) > 0:
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
        return

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    acquired = False
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        while True:
            if _try_lock(handle, key):
                acquired = True
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        if not acquired:
            raise TimeoutError(f"scope mutation lock timeout: {key}")
        depths[key] = 1
        try:
            yield
        finally:
            depths.pop(key, None)
    finally:
        if acquired:
            _release_lock(handle, key)
        handle.close()


# ---------------------------------------------------------------------------
# Record helpers
# ---------------------------------------------------------------------------


def _resolve_record(store: Any, target: MemoryRecord | str) -> MemoryRecord | None:
    memory_id = target.id if isinstance(target, MemoryRecord) else str(target)
    record = store.get_record(memory_id)
    return record if isinstance(record, MemoryRecord) else None


def is_core_backed(store: Any, record: MemoryRecord) -> bool:
    """True when the record is L3 or owns a generated ``core.md`` bullet."""
    if record.level == "L3":
        return True
    try:
        content = store.read_core_md()
    except Exception:
        return False
    return any(owner_id(line) == record.id for line in core_content_lines(content))


def is_correction_replacement(record: MemoryRecord) -> bool:
    """True for a new-ID correction replacement, false for an L3 clone.

    L3 promotion clones also point at their source through ``supersedes`` but
    never replace it. Records explicitly marked ``correction_kind="supersede"``
    are replacements even when they inherit the predecessor's level.
    """
    if not record.supersedes:
        return False
    if record.correction_kind == "supersede":
        return True
    return record.level != "L3"


def _scan_payload(
    record: MemoryRecord,
    summary: str,
    body: str,
    entities: list[str],
    categories: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> list[SecurityFinding]:
    probe = MemoryRecord(
        id=record.id,
        type=record.type,
        summary=summary,
        body=body,
        entities=list(entities),
        categories=list(record.categories if categories is None else categories),
        metadata=dict(record.metadata if metadata is None else metadata),
        source=record.source,
        trigger=record.trigger,
    )
    return list(scan_record(probe))


def needs_review(
    store: Any,
    record: MemoryRecord,
    *,
    summary: str,
    body: str,
    entities: Any = None,
    categories: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> bool:
    """True when changing this target requires an explicit pending proposal."""
    if record.status == "verified":
        return True
    if is_core_backed(store, record):
        return True
    if record.security_findings:
        return True
    if isinstance((record.security_scan or {}).get("approval"), dict):
        return True
    return bool(
        _scan_payload(
            record,
            summary,
            body,
            _normalized_entities(entities),
            categories,
            metadata,
        )
    )


def _failure(kind: str, *, memory_id: str | None = None, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "error": kind}
    if memory_id is not None:
        result["memory_id"] = memory_id
    result.update(extra)
    return result


def _amendability_error(record: MemoryRecord) -> dict[str, Any] | None:
    if record.superseded_by or record.status == "archived":
        return _failure("target_archived", memory_id=record.id)
    if record.status == "staged":
        return _failure("target_is_staged", memory_id=record.id)
    return None


# ---------------------------------------------------------------------------
# Revision snapshots
# ---------------------------------------------------------------------------


def revision_snapshot(
    record: MemoryRecord,
    *,
    effective_to: str,
    replaced_at: str,
    reason: str,
    actor: str,
) -> dict[str, Any]:
    """Build one nonrecursive snapshot of the record's current revision.

    Only content plus the interval/lifecycle metadata needed for historical
    reads is kept. ``revisions`` and ``pending_amendment`` are deliberately
    never copied, so history can never recurse.
    """
    return {
        "revision": int(record.version),
        "summary": redact_secrets(record.summary),
        "body": redact_secrets(record.body),
        "entities": list(dict.fromkeys(record.entities)),
        "metadata": copy.deepcopy(record.metadata),
        "type": record.type,
        "level": record.level,
        "status": record.status,
        "effective_from": record.valid_from,
        "effective_to": effective_to,
        "replaced_at": replaced_at,
        "reason": redact_secrets(reason or ""),
        "actor": redact_secrets(actor or ""),
        "source_trust": record.source.trust,
    }


def _apply_content(
    record: MemoryRecord,
    *,
    summary: str,
    body: str,
    entities: list[str],
    categories: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    reason: str,
    actor: str,
    now: str,
    provenance: dict[str, Any],
) -> None:
    """Mutate ``record`` with a new revision, preserving the previous one."""
    snapshot = revision_snapshot(
        record,
        effective_to=now,
        replaced_at=now,
        reason=reason,
        actor=actor,
    )
    record.revisions = [*record.revisions, snapshot]
    record.summary = summary
    record.body = body
    record.entities = list(dict.fromkeys(entities))
    if categories is not None:
        record.categories = list(dict.fromkeys(categories))
    if metadata is not None:
        record.metadata = dict(metadata)
    record.version = int(record.version) + 1
    record.effective_from = now
    record.effective_to = None
    record.extra_provenance = [*record.extra_provenance, provenance]


def _persist(store: Any, candidate: MemoryRecord) -> tuple[MemoryRecord | None, str | None]:
    try:
        saved = store.upsert_record(candidate)
    except Exception as exc:
        return None, f"persistence_failed:{type(exc).__name__}"
    return saved, None


# ---------------------------------------------------------------------------
# Same-ID amendments
# ---------------------------------------------------------------------------


def amend_record(
    store: Any,
    target: MemoryRecord | str,
    *,
    summary: str,
    body: str | None = None,
    entities: Any = None,
    categories: Any = None,
    metadata: Any = None,
    reason: str = "",
    actor: str = "user",
    session_id: str = "manual",
    now: str | None = None,
) -> dict[str, Any]:
    """Amend a record in place, or file a pending proposal when review is needed.

    Returns a result dictionary; ``ok`` is only true after the intended state
    is actually persisted.
    """
    timestamp = now or precise_now_iso()
    redacted_summary, redacted_body, entity_list, category_list, metadata_dict = _redacted_payload(
        summary, body, entities, categories, metadata
    )
    with scope_mutation(store):
        record = _resolve_record(store, target)
        if record is None:
            return _failure("not_found")
        blocked = _amendability_error(record)
        if blocked is not None:
            return blocked

        proposed_fingerprint = content_fingerprint(
            redacted_summary, redacted_body, entity_list, category_list, metadata_dict
        )
        if proposed_fingerprint == record_content_fingerprint(record):
            return _failure("no_change", memory_id=record.id, pending=False)

        existing = record.pending_amendment
        if isinstance(existing, dict):
            if existing.get("proposed_fingerprint") == proposed_fingerprint and int(
                existing.get("base_version", -1)
            ) == int(record.version):
                return _failure(
                    "duplicate_pending_proposal",
                    memory_id=record.id,
                    pending=True,
                    proposal_id=existing.get("proposal_id"),
                )
            return _failure(
                "pending_proposal_exists",
                memory_id=record.id,
                pending=True,
                proposal_id=existing.get("proposal_id"),
            )

        if needs_review(
            store,
            record,
            summary=redacted_summary,
            body=redacted_body,
            entities=entity_list,
            categories=category_list,
            metadata=metadata_dict,
        ):
            return _propose_amendment(
                store,
                record,
                summary=redacted_summary,
                body=redacted_body,
                entities=entity_list,
                categories=category_list,
                metadata=metadata_dict,
                reason=reason,
                actor=actor,
                session_id=session_id,
                now=timestamp,
            )

        candidate = copy.deepcopy(record)
        previous_version = int(candidate.version)
        _apply_content(
            candidate,
            summary=redacted_summary,
            body=redacted_body,
            entities=entity_list,
            categories=category_list,
            metadata=metadata_dict,
            reason=reason,
            actor=actor,
            now=timestamp,
            provenance={
                "correction": "amend",
                "actor": redact_secrets(actor),
                "session_id": redact_secrets(session_id),
                "reason": redact_secrets(reason),
                "applied_at": timestamp,
                "previous_version": previous_version,
            },
        )
        candidate.pending_amendment = None
        saved, error = _persist(store, candidate)
        if saved is None:
            return _failure(error or "persistence_failed", memory_id=record.id)
        core = update_owned_bullet(store, saved) if is_core_backed(store, saved) else None
        if core is not None and core.get("error"):
            return _failure(
                "core_update_failed",
                memory_id=saved.id,
                activated=True,
                version=saved.version,
                recoverable=True,
            )
        return {
            "ok": True,
            "pending": False,
            "memory_id": saved.id,
            "version": saved.version,
            "previous_version": previous_version,
            "effective_from": saved.effective_from,
            "revisions": len(saved.revisions),
            "core_updated": bool(core and core.get("updated")),
        }


def _propose_amendment(
    store: Any,
    record: MemoryRecord,
    *,
    summary: str,
    body: str,
    entities: list[str],
    categories: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    reason: str,
    actor: str,
    session_id: str,
    now: str,
) -> dict[str, Any]:
    findings = _scan_payload(record, summary, body, entities, categories, metadata)
    proposal = {
        "proposal_id": generate_memory_id("amend"),
        "kind": "amend",
        "base_version": int(record.version),
        "base_fingerprint": record_content_fingerprint(record),
        "proposed_fingerprint": content_fingerprint(
            summary, body, entities, categories or [], metadata or {}
        ),
        "summary": summary,
        "body": body,
        "entities": list(dict.fromkeys(entities)),
        "categories": list(dict.fromkeys(categories or [])),
        "metadata": dict(metadata or {}),
        "reason": redact_secrets(reason or ""),
        "actor": redact_secrets(actor or ""),
        "session_id": redact_secrets(session_id or ""),
        "created_at": now,
        "security_findings": [finding.to_dict() for finding in findings],
        "scanner": {"name": SCANNER_NAME, "version": SCANNER_VERSION},
    }
    candidate = copy.deepcopy(record)
    candidate.pending_amendment = cast(dict[str, Any], redact_structure(proposal))
    saved, error = _persist(store, candidate)
    if saved is None:
        return _failure(error or "persistence_failed", memory_id=record.id)
    return {
        "ok": True,
        "pending": True,
        "memory_id": saved.id,
        "proposal_id": proposal["proposal_id"],
        "base_version": proposal["base_version"],
        "base_fingerprint": proposal["base_fingerprint"],
        "status": saved.status,
        "version": saved.version,
        "security_findings": proposal["security_findings"],
    }


def approve_pending_amendment(
    store: Any,
    target: MemoryRecord | str,
    *,
    proposal_id: str | None = None,
    actor: str = "reviewer",
    now: str | None = None,
) -> dict[str, Any]:
    """Activate a pending amendment after validating its base and payload."""
    timestamp = now or precise_now_iso()
    with scope_mutation(store):
        record = _resolve_record(store, target)
        if record is None:
            return _failure("not_found")
        if record.superseded_by or record.status == "archived":
            # A proposal filed before the target was superseded must never
            # revive archived content; reject it explicitly if desired.
            return _failure("target_archived", memory_id=record.id, pending=True)
        if record.status == "staged":
            return _failure("target_is_staged", memory_id=record.id, pending=True)
        proposal = record.pending_amendment
        if not isinstance(proposal, dict):
            return _failure("no_pending_amendment", memory_id=record.id)
        if proposal_id is not None and str(proposal.get("proposal_id")) != str(proposal_id):
            return _failure("proposal_mismatch", memory_id=record.id)

        current_fingerprint = record_content_fingerprint(record)
        if (
            int(proposal.get("base_version", -1)) != int(record.version)
            or str(proposal.get("base_fingerprint") or "") != current_fingerprint
        ):
            # A newer managed revision landed after the proposal was filed.
            # Keep the proposal inspectable; never overwrite the newer content.
            return _failure("stale_base_version", memory_id=record.id, pending=True)

        redacted_summary, redacted_body, entity_list, category_list, metadata_dict = (
            _redacted_payload(
                str(proposal.get("summary") or ""),
                str(proposal.get("body") or ""),
                proposal.get("entities") or [],
                proposal.get("categories") or record.categories,
                proposal.get("metadata") or record.metadata,
            )
        )
        candidate = copy.deepcopy(record)
        previous_version = int(candidate.version)
        _apply_content(
            candidate,
            summary=redacted_summary,
            body=redacted_body,
            entities=entity_list,
            categories=category_list,
            metadata=metadata_dict,
            reason=str(proposal.get("reason") or ""),
            actor=str(proposal.get("actor") or actor),
            now=timestamp,
            provenance={
                "correction": "amend-approved",
                "proposal_id": proposal.get("proposal_id"),
                "actor": redact_secrets(actor),
                "proposed_by": str(proposal.get("actor") or ""),
                "reason": redact_secrets(str(proposal.get("reason") or "")),
                "approved_at": timestamp,
                "previous_version": previous_version,
                "base_version": proposal.get("base_version"),
            },
        )
        candidate.pending_amendment = None

        # Approval is explicit review, so bind the accepted payload (including
        # any retained findings/scripts) before persistence. This mirrors the
        # existing review queue and keeps a changed payload from being restaged
        # by the generic enforcement pass.
        existing_scripts = (candidate.security_scan or {}).get("scripts")
        candidate.security_findings = [
            finding.to_dict()
            for finding in _scan_payload(
                candidate,
                redacted_summary,
                redacted_body,
                entity_list,
                category_list,
                metadata_dict,
            )
        ]
        candidate.security_scan = {
            **dict(candidate.security_scan or {}),
            "scripts": existing_scripts,
        }
        bind_payload_approval(candidate, scripts=existing_scripts)

        saved, error = _persist(store, candidate)
        if saved is None:
            return _failure(error or "persistence_failed", memory_id=record.id, pending=True)

        core: dict[str, Any] | None = None
        if is_core_backed(store, saved):
            core = update_owned_bullet(store, saved)
            if core.get("error"):
                # The record activation is recoverable, but the multi-file
                # transition is not complete: report failure rather than a
                # false success. A later core reconciliation can retry it.
                return _failure(
                    "core_update_failed",
                    memory_id=saved.id,
                    activated=True,
                    version=saved.version,
                    recoverable=True,
                )
        return {
            "ok": True,
            "pending": False,
            "memory_id": saved.id,
            "proposal_id": proposal.get("proposal_id"),
            "status": saved.status,
            "version": saved.version,
            "previous_version": previous_version,
            "effective_from": saved.effective_from,
            "revisions": len(saved.revisions),
            "core_updated": bool(core and core.get("updated")),
            "security_findings": [dict(item) for item in (saved.security_findings or [])],
        }


def reject_pending_amendment(
    store: Any,
    target: MemoryRecord | str,
    *,
    proposal_id: str | None = None,
    reason: str = "",
    actor: str = "reviewer",
    now: str | None = None,
) -> dict[str, Any]:
    """Reject a pending amendment without touching the approved content."""
    timestamp = now or precise_now_iso()
    with scope_mutation(store):
        record = _resolve_record(store, target)
        if record is None:
            return _failure("not_found")
        proposal = record.pending_amendment
        if not isinstance(proposal, dict):
            return _failure("no_pending_amendment", memory_id=record.id)
        if proposal_id is not None and str(proposal.get("proposal_id")) != str(proposal_id):
            return _failure("proposal_mismatch", memory_id=record.id)

        candidate = copy.deepcopy(record)
        candidate.pending_amendment = None
        candidate.extra_provenance = [
            *candidate.extra_provenance,
            {
                "correction": "amend-rejected",
                "proposal_id": proposal.get("proposal_id"),
                "base_version": proposal.get("base_version"),
                "rejected_at": timestamp,
                "actor": redact_secrets(actor),
                "reason": redact_secrets(reason),
            },
        ]
        saved, error = _persist(store, candidate)
        if saved is None:
            return _failure(error or "persistence_failed", memory_id=record.id, pending=True)
        return {
            "ok": True,
            "pending": False,
            "rejected": True,
            "deleted": False,
            "memory_id": saved.id,
            "proposal_id": proposal.get("proposal_id"),
            "status": saved.status,
            "version": saved.version,
        }


def list_pending_amendments(store: Any) -> list[MemoryRecord]:
    """Return active records carrying a pending amendment proposal."""
    try:
        records = store.list_records(include_archived=False)
    except TypeError:  # pragma: no cover - legacy store signature
        records = store.list_records()
    except Exception:  # pragma: no cover - defensive for maintenance contexts
        return []
    return [
        record
        for record in records or []
        if isinstance(record, MemoryRecord) and isinstance(record.pending_amendment, dict)
    ]


# ---------------------------------------------------------------------------
# Managed content updates
# ---------------------------------------------------------------------------


def apply_managed_content_change(
    store: Any,
    target: MemoryRecord | str,
    *,
    summary: str,
    body: str = "",
    entities: Any = None,
    reason: str,
    actor: str = "system",
    now: str | None = None,
) -> dict[str, Any]:
    """Replace content with a preserved prior revision (no review decision).

    This is for already-gated internal changes such as a deterministic merge:
    the caller has already applied the ingress/security policy. It still keeps
    canonical history so as-of reads can select the earlier revision.
    """
    timestamp = now or precise_now_iso()
    redacted_summary, redacted_body, entity_list, category_list, metadata_dict = _redacted_payload(
        summary, body, entities
    )
    with scope_mutation(store):
        record = _resolve_record(store, target)
        if record is None:
            return _failure("not_found")
        if record.superseded_by or record.status == "archived":
            return _failure("target_archived", memory_id=record.id)
        if content_fingerprint(
            redacted_summary, redacted_body, entity_list, record.categories, record.metadata
        ) == (record_content_fingerprint(record)):
            return {
                "ok": True,
                "changed": False,
                "memory_id": record.id,
                "version": record.version,
            }

        candidate = copy.deepcopy(record)
        previous_version = int(candidate.version)
        _apply_content(
            candidate,
            summary=redacted_summary,
            body=redacted_body,
            entities=entity_list,
            categories=None,
            metadata=None,
            reason=reason,
            actor=actor,
            now=timestamp,
            provenance={
                "managed_update": redact_secrets(reason or "managed-update"),
                "actor": redact_secrets(actor),
                "updated_at": timestamp,
                "previous_version": previous_version,
            },
        )
        saved, error = _persist(store, candidate)
        if saved is None:
            return _failure(error or "persistence_failed", memory_id=record.id)
        return {
            "ok": True,
            "changed": True,
            "memory_id": saved.id,
            "version": saved.version,
            "previous_version": previous_version,
            "effective_from": saved.effective_from,
            "revisions": len(saved.revisions),
        }


# ---------------------------------------------------------------------------
# Supersession
# ---------------------------------------------------------------------------


def _close_predecessor(
    store: Any,
    predecessor: MemoryRecord,
    successor_id: str,
    timestamp: str,
) -> MemoryRecord:
    candidate = copy.deepcopy(predecessor)
    candidate.status = "archived"
    candidate.superseded_by = successor_id
    candidate.version = int(candidate.version) + 1
    candidate.effective_to = timestamp
    saved = store.upsert_record(candidate)
    return saved if isinstance(saved, MemoryRecord) else candidate


def close_correction_predecessor(
    store: Any,
    predecessor_id: str,
    successor_id: str,
    *,
    now: str | None = None,
) -> dict[str, Any]:
    """Close a predecessor's validity interval and archive it at activation."""
    timestamp = now or precise_now_iso()
    with scope_mutation(store):
        predecessor = store.get_record(predecessor_id)
        if not isinstance(predecessor, MemoryRecord):
            return _failure("predecessor_not_found", memory_id=predecessor_id)
        try:
            saved = _close_predecessor(store, predecessor, successor_id, timestamp)
        except Exception as exc:
            return _failure(
                f"predecessor_close_failed:{type(exc).__name__}",
                memory_id=predecessor_id,
                recoverable=True,
            )
        return {
            "ok": True,
            "predecessor_id": saved.id,
            "superseded_by": successor_id,
            "status": saved.status,
            "effective_to": saved.effective_to,
        }


def supersede_record(
    store: Any,
    target: MemoryRecord | str,
    *,
    summary: str,
    body: str | None = None,
    entities: Any = None,
    categories: Any = None,
    metadata: Any = None,
    reason: str = "",
    actor: str = "user",
    session_id: str = "manual",
    agent: str = "cli",
    trust: TrustLevel = "untrusted",
    now: str | None = None,
    activate: bool | None = None,
) -> dict[str, Any]:
    """Create a new-ID replacement, gated when review is required.

    ``activate=False`` forces a pending/staged replacement, ``True`` forces
    immediate activation, and ``None`` decides from the shared review policy.
    A gated replacement never retires its predecessor before approval.
    """
    timestamp = now or precise_now_iso()
    redacted_summary, redacted_body, entity_list, category_list, metadata_dict = _redacted_payload(
        summary, body, entities, categories, metadata
    )
    with scope_mutation(store):
        predecessor = _resolve_record(store, target)
        if predecessor is None:
            return _failure("not_found")
        blocked = _amendability_error(predecessor)
        if blocked is not None:
            return blocked
        if content_fingerprint(
            redacted_summary, redacted_body, entity_list, category_list, metadata_dict
        ) == (record_content_fingerprint(predecessor)):
            return _failure("no_change", memory_id=predecessor.id, pending=False)

        gated = (
            needs_review(
                store,
                predecessor,
                summary=redacted_summary,
                body=redacted_body,
                entities=entity_list,
                categories=category_list,
                metadata=metadata_dict,
            )
            if activate is None
            else not activate
        )
        replacement = MemoryRecord(
            id=generate_memory_id(),
            type=predecessor.type,
            summary=redacted_summary,
            body=redacted_body,
            level=predecessor.level,
            status="staged" if gated else "provisional",
            scope=predecessor.scope,
            entities=list(dict.fromkeys(entity_list)),
            categories=list(dict.fromkeys(category_list)),
            metadata=dict(metadata_dict),
            source=MemorySource(
                agent=redact_secrets(agent),
                session_id=redact_secrets(session_id),
                confidence="user-stated",
                trust=trust,
            ),
            created_at=timestamp,
            effective_from=timestamp,
            ttl_policy=predecessor.ttl_policy,
            supersedes=predecessor.id,
            correction_kind="supersede",
            extra_provenance=[
                {
                    "correction": "supersede-proposal" if gated else "supersede",
                    "predecessor": predecessor.id,
                    "actor": redact_secrets(actor),
                    "session_id": redact_secrets(session_id),
                    "reason": redact_secrets(reason),
                    "recorded_at": timestamp,
                }
            ],
        )
        findings = list(scan_record(replacement))
        if findings:
            replacement.security_findings = [finding.to_dict() for finding in findings]

        saved, error = _persist(store, replacement)
        if saved is None:
            return _failure(error or "persistence_failed", memory_id=predecessor.id)
        if gated:
            return {
                "ok": True,
                "pending": True,
                "id": saved.id,
                "predecessor_id": predecessor.id,
                "status": saved.status,
                "rel_path": saved.rel_path,
            }

        try:
            closed = _close_predecessor(store, predecessor, saved.id, timestamp)
        except Exception:
            # Do not leave two active records (or silently retire the good
            # predecessor) when the second write fails. The replacement is our
            # own just-created record, so remove it and report the failure.
            with suppress(Exception):
                store.delete_record(saved.id)
            return _failure(
                "activation_failed",
                memory_id=predecessor.id,
                recoverable=True,
                pending=False,
            )
        return {
            "ok": True,
            "pending": False,
            "id": saved.id,
            "predecessor_id": predecessor.id,
            "predecessor_status": closed.status,
            "predecessor_effective_to": closed.effective_to,
            "status": saved.status,
            "rel_path": saved.rel_path,
        }
