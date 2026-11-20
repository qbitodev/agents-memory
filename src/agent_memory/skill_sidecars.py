"""Skill ``check.sh`` sidecar ownership, quarantine and sync reconciliation.

A skill's security-relevant bundle is its ``SKILL.md`` payload plus the exact
sibling script ``<same directory>/check.sh``. The markdown sync walk only sees
``*.md`` files, so a sidecar-only addition, modification or removal would
otherwise go unnoticed. :func:`reconcile_skill_artifacts` runs after the
Markdown pass and compares the owning record's persisted script snapshot
(identity/presence/content hash) with what is actually on disk.

Quarantining moves the whole owned bundle into ``memories/staging/skills/``:
the record becomes staged with findings, the Redacted script is preserved for
review, and no active ``SKILL.md``/``check.sh`` artifact remains. Paths are
validated to stay inside the scope; symlinks that escape, non-file scripts and
destination collisions are refused and reported instead of followed or
overwritten.

Slug reuse is covered at both activation boundaries: ``create_skill`` inspects
a leftover sibling script when the destination ``SKILL.md`` is gone
(archive/delete), and staging approval refuses a destination script that was
not part of the reviewed bundle.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from agent_memory.models import MemoryRecord
from agent_memory.redaction import redact_secrets, redact_structure
from agent_memory.security import (
    SecurityFinding,
    apply_quarantine,
    bind_payload_approval,
    invalidate_payload_approval,
    merge_findings,
    normalize_script_descriptors,
    payload_approval_matches,
    scan_record_memoized,
    scan_texts,
    set_script_snapshot,
)

CHECK_SCRIPT_NAME = "check.sh"
SCRIPT_FIELD = "skill_script"
MAX_SCRIPT_BYTES = 512_000

__all__ = [
    "CHECK_SCRIPT_NAME",
    "SkillBundleError",
    "SkillScriptState",
    "adopt_retained_script",
    "apply_approved_scripts",
    "candidate_matches_prior_approval",
    "descriptors_for_target",
    "destination_is_free",
    "inspect_script_at",
    "inspect_skill_scripts",
    "owned_record_for_rel",
    "reconcile_skill_artifacts",
    "remove_skill_script",
    "script_descriptor",
    "script_identity_for_rel",
    "target_collision",
    "write_skill_script",
]


@dataclass
class SkillScriptState:
    """Current on-disk script bundle for one owning skill record."""

    identity: str | None = None
    descriptors: list[dict[str, Any]] = field(default_factory=list)
    raw: str | None = None
    redacted: str | None = None
    findings: list[SecurityFinding] = field(default_factory=list)

    @property
    def present(self) -> bool:
        """True when something exists at the script path (readable or not)."""
        return bool(self.descriptors)

    @property
    def unsafe(self) -> bool:
        return bool(self.findings)


class SkillBundleError(RuntimeError):
    """A bundle could not be quarantined or promoted unambiguously."""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _within_scope(scope_dir: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(scope_dir.resolve())
    except (OSError, ValueError):
        return False
    return True


def _lexically_within_scope(scope_dir: Path, path: Path) -> bool:
    """Containment check that does not follow a final symlink."""
    try:
        Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(scope_dir)))
    except (OSError, ValueError):
        return False
    return True


def _atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def script_identity_for_rel(rel_path: str) -> str:
    """Scope-relative identity of the exact sibling script for a SKILL.md path."""
    return (Path(rel_path).parent / CHECK_SCRIPT_NAME).as_posix()


def script_descriptor(identity: str, content: str) -> dict[str, Any]:
    """Content-free descriptor for a persisted (redacted) script."""
    return {
        "identity": identity,
        "present": True,
        "sha256": _sha256_text(redact_secrets(content)),
    }


def _structural_finding(code: str = "unsafe-skill-path") -> SecurityFinding:
    return SecurityFinding(code=code, severity="high", field=SCRIPT_FIELD)


def inspect_skill_scripts(store: Any, record: MemoryRecord) -> SkillScriptState:
    """Read the exact owning skill's sibling ``check.sh``.

    Returns an empty state for non-skill records or a missing script. A
    symlink resolving outside the scope, a non-file entry, an unreadable file
    or an oversized script yields a stable structural finding and no content:
    the scanner never follows it.
    """
    return inspect_script_at(store, record.rel_path)


def inspect_script_at(store: Any, rel_path: str | None) -> SkillScriptState:
    """Read the sibling ``check.sh`` for a prospective ``SKILL.md`` path."""
    if not isinstance(rel_path, str) or not rel_path.endswith("/SKILL.md"):
        return SkillScriptState()
    scope_dir = Path(store.scope_dir)
    skill_dir = scope_dir / Path(rel_path).parent
    script = skill_dir / CHECK_SCRIPT_NAME
    identity = script_identity_for_rel(rel_path)
    if not script.exists() and not script.is_symlink():
        return SkillScriptState(identity=identity)
    if script.is_symlink() and not _within_scope(scope_dir, script):
        return SkillScriptState(
            identity=identity,
            descriptors=[
                {
                    "identity": identity,
                    "present": True,
                    "sha256": None,
                    "error": "unsafe-skill-path",
                }
            ],
            findings=[_structural_finding()],
        )
    if not script.is_file():
        return SkillScriptState(
            identity=identity,
            descriptors=[
                {
                    "identity": identity,
                    "present": True,
                    "sha256": None,
                    "error": "unsafe-skill-path",
                }
            ],
            findings=[_structural_finding()],
        )
    if not _within_scope(scope_dir, script):
        return SkillScriptState(
            identity=identity,
            descriptors=[
                {
                    "identity": identity,
                    "present": True,
                    "sha256": None,
                    "error": "unsafe-skill-path",
                }
            ],
            findings=[_structural_finding()],
        )
    try:
        if script.stat().st_size > MAX_SCRIPT_BYTES:
            return SkillScriptState(
                identity=identity,
                descriptors=[
                    {
                        "identity": identity,
                        "present": True,
                        "sha256": None,
                        "error": "script-too-large",
                    }
                ],
                findings=[_structural_finding("script-too-large")],
            )
        raw = script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return SkillScriptState(
            identity=identity,
            descriptors=[
                {
                    "identity": identity,
                    "present": True,
                    "sha256": None,
                    "error": "script-unreadable",
                }
            ],
            findings=[_structural_finding("script-unreadable")],
        )
    redacted = redact_secrets(raw)
    return SkillScriptState(
        identity=identity,
        descriptors=[script_descriptor(identity, redacted)],
        raw=raw,
        redacted=redacted,
    )


def descriptors_for_target(state: SkillScriptState, target_rel: str) -> list[dict[str, Any]]:
    """Descriptors rebased onto the destination SKILL.md directory."""
    if state.redacted is None:
        return []
    return [script_descriptor(script_identity_for_rel(target_rel), state.redacted)]


def target_collision(
    store: Any, target_rel: str, record_id: str, ignore_owner: str | None = None
) -> str | None:
    """Refuse a staging destination owned by another record or left unowned.

    ``ignore_owner`` lets an approved replacement reuse the directory of the
    record it supersedes without weakening ownership for any other record.
    """
    scope_dir = Path(store.scope_dir)
    target = scope_dir / target_rel
    row = store.conn.execute(
        "SELECT memory_id FROM file_index WHERE rel_path = ?", (target_rel,)
    ).fetchone()
    if row is not None and str(row[0]) != record_id and str(row[0]) != ignore_owner:
        return "owned-by-other-record"
    if row is None and target.exists():
        return "unowned-destination-file"
    return None


def destination_is_free(store: Any, target_rel: str) -> bool:
    """True when no indexed record and no file owns a ``SKILL.md`` destination.

    A free destination means a sibling ``check.sh`` there is an unowned
    leftover from an archived/deleted predecessor, not a live skill's script.
    """
    row = store.conn.execute(
        "SELECT memory_id FROM file_index WHERE rel_path = ?", (target_rel,)
    ).fetchone()
    if row is not None:
        return False
    return not (Path(store.scope_dir) / target_rel).exists()


def owned_record_for_rel(store: Any, target_rel: str) -> MemoryRecord | None:
    """The record currently indexed as the owner of ``target_rel``, if any."""
    row = store.conn.execute(
        "SELECT memory_id FROM file_index WHERE rel_path = ?", (target_rel,)
    ).fetchone()
    if row is None:
        return None
    try:
        record = store.get_record(str(row[0]))
    except Exception:
        return None
    return record if isinstance(record, MemoryRecord) else None


def candidate_matches_prior_approval(
    predecessor: MemoryRecord | None,
    candidate: MemoryRecord,
    state: SkillScriptState | None,
    target_rel: str,
) -> bool | None:
    """Compare a prospective bundle with the active predecessor's approval.

    Returns ``None`` when the predecessor carries no payload-bound approval
    (legacy behavior applies), ``True`` when the candidate content plus its
    retained script is exactly the reviewed payload, and ``False`` when the
    candidate is a meaningful change that must be reviewed before replacing
    the active bundle.

    Content is compared in its persisted (redacted) form and the current
    script descriptors are compared with the approved ones. A predecessor
    whose own approval is stale is never treated as unchanged.
    """
    if predecessor is None:
        return None
    scan = predecessor.security_scan or {}
    if not isinstance(scan.get("approval"), Mapping):
        return None
    if not payload_approval_matches(predecessor):
        return False
    descriptors = (
        descriptors_for_target(state, target_rel)
        if state is not None and state.redacted is not None
        else []
    )
    stored_scripts = normalize_script_descriptors(scan.get("scripts"))
    if descriptors != stored_scripts:
        return False
    probe = replace(candidate)
    probe.summary = redact_secrets(probe.summary or "")
    probe.body = redact_secrets(probe.body or "")
    probe.entities = [
        redact_secrets(str(entity)) if isinstance(entity, str) else entity
        for entity in (probe.entities or [])
    ]
    if probe.trigger is not None:
        probe.trigger = redact_structure(probe.trigger)  # type: ignore[assignment]
    same_content = (
        probe.summary == predecessor.summary
        and probe.body == predecessor.body
        and sorted(set(probe.entities or [])) == sorted(set(predecessor.entities or []))
        and probe.trigger == predecessor.trigger
    )
    return same_content


def adopt_retained_script(store: Any, state: SkillScriptState, target_rel: str) -> str | None:
    """Take an unowned destination script into the newly created skill bundle.

    A readable script is copied (redacted) beside the new ``SKILL.md`` and the
    leftover source is removed, so the recreated skill's persisted snapshot and
    ingress findings cover the exact bytes it will activate. An escaping
    symlink is unlinked without being followed; unreadable, oversized and
    non-file entries are left untouched and remain review-gated.
    """
    if state.identity is None:
        return None
    scope_dir = Path(store.scope_dir)
    source = scope_dir / state.identity
    if state.redacted is None:
        if source.is_symlink():
            return _remove_path(scope_dir, source)
        return None
    target = scope_dir / script_identity_for_rel(target_rel)
    if source != target:
        try:
            _atomic_write(target, state.redacted, mode=0o755)
        except OSError:
            return "script-write-failed"
        removal_error = _remove_path(scope_dir, source)
        if removal_error:
            return removal_error
    return None


def _skill_records(store: Any) -> list[MemoryRecord]:
    try:
        records = store.list_records(type="procedural")
    except Exception:
        return []
    return [
        record
        for record in records or []
        if isinstance(record, MemoryRecord)
        and record.status != "archived"
        and isinstance(record.rel_path, str)
        and record.rel_path.endswith("/SKILL.md")
    ]


def _fresh_findings(record: MemoryRecord, state: SkillScriptState) -> list[SecurityFinding]:
    findings = scan_record_memoized(record)
    if state.raw is not None:
        findings = merge_findings(findings, scan_texts({SCRIPT_FIELD: state.raw}))
    return merge_findings(findings, state.findings)


def _remove_path(scope_dir: Path, path: Path) -> str | None:
    """Remove an owned file/symlink without following it outside the scope."""
    if not _lexically_within_scope(scope_dir, path):
        return f"refused-path-escape:{path.name}"
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
    except OSError as exc:
        return f"remove-failed:{type(exc).__name__}"
    return None


def _stage_bundle(
    store: Any,
    record: MemoryRecord,
    state: SkillScriptState,
    findings: list[SecurityFinding],
    *,
    changed_fields: list[str],
    reason: str,
) -> bool:
    """Move the owned SKILL.md + script bundle into staging for review."""
    scope_dir = Path(store.scope_dir)
    previous_rel = record.rel_path or store.target_rel_path(record)
    previous_script = scope_dir / script_identity_for_rel(previous_rel)
    record.status = "staged"
    if isinstance((record.security_scan or {}).get("approval"), Mapping):
        invalidate_payload_approval(record, reason=reason, changed_fields=changed_fields)
    apply_quarantine(record, findings)
    target_rel = store.target_rel_path(record)
    collision = target_collision(store, target_rel, record.id)
    if collision is not None:
        raise SkillBundleError(f"ownership-collision:{collision}")

    target_script = scope_dir / script_identity_for_rel(target_rel)
    if state.redacted is not None and target_script != previous_script and target_script.exists():
        # An unrelated leftover must not be overwritten; report the failure.
        raise SkillBundleError("script-destination-collision")

    set_script_snapshot(record, descriptors_for_target(state, target_rel))
    store.upsert_record(record)

    error: str | None = None
    if state.redacted is not None:
        try:
            _atomic_write(target_script, state.redacted, mode=0o755)
        except OSError:
            error = "script-write-failed"
    if previous_script != target_script:
        removal_error = _remove_path(scope_dir, previous_script)
        if removal_error and error is None:
            error = removal_error
    if error:
        raise SkillBundleError(error)
    return True


def _persist_staged_snapshot(store: Any, record: MemoryRecord, state: SkillScriptState) -> bool:
    record.security_findings = [finding.to_dict() for finding in _fresh_findings(record, state)]
    set_script_snapshot(record, state.descriptors)
    store.upsert_record(record)
    return True


def _reconcile_one(store: Any, record: MemoryRecord) -> bool:
    state = inspect_skill_scripts(store, record)
    scan = dict(record.security_scan or {})
    stored_raw = scan.get("scripts")
    stored = normalize_script_descriptors(stored_raw)
    approval = scan.get("approval")
    findings = _fresh_findings(record, state)

    if state.unsafe:
        return _stage_bundle(
            store,
            record,
            state,
            findings,
            changed_fields=["script"],
            reason="new-findings",
        )

    if isinstance(approval, Mapping):
        if payload_approval_matches(record, scripts=state.descriptors):
            return False
        if stored == state.descriptors:
            # The record payload (not the script) changed; ingress handles it.
            return False
        if stored_raw is None and not findings:
            # Legacy approval recorded before script binding: adopt a clean
            # current bundle instead of demanding a fresh review.
            bind_payload_approval(record, scripts=state.descriptors)
            store.upsert_record(record)
            return True
        return _stage_bundle(
            store,
            record,
            state,
            findings,
            changed_fields=["script"],
            reason="payload-changed",
        )

    if stored_raw is not None and stored == state.descriptors and not findings:
        return False
    if stored_raw is None and not state.descriptors and not findings:
        return False
    if record.status == "staged":
        return _persist_staged_snapshot(store, record, state)
    if findings:
        return _stage_bundle(
            store,
            record,
            state,
            findings,
            changed_fields=["script"] if stored != state.descriptors else [],
            reason="new-findings",
        )
    set_script_snapshot(record, state.descriptors)
    store.upsert_record(record)
    return True


def reconcile_skill_artifacts(store: Any) -> dict[str, Any]:
    """Detect sidecar-only script changes for every indexed skill record.

    Idempotent: after a clean change is bound (or a suspicious bundle is
    staged) the next pass compares equal and reports no update.
    """
    updated = 0
    errors: list[str] = []
    for record in _skill_records(store):
        try:
            if _reconcile_one(store, record):
                updated += 1
        except SkillBundleError as exc:
            errors.append(f"{record.id}:{exc}")
        except Exception as exc:
            errors.append(f"{record.id}:{type(exc).__name__}")
    return {"updated": updated, "errors": errors}


def apply_approved_scripts(
    store: Any, record: MemoryRecord, previous_rel: str, state: SkillScriptState
) -> str | None:
    """Persist the approved bundle's script at its final active location."""
    scope_dir = Path(store.scope_dir)
    target_rel = record.rel_path or store.target_rel_path(record)
    target_script = scope_dir / script_identity_for_rel(target_rel)
    previous_script = scope_dir / script_identity_for_rel(previous_rel)
    if state.redacted is not None:
        if not _within_scope(scope_dir, target_script):
            return "refused-path-escape"
        try:
            _atomic_write(target_script, state.redacted, mode=0o755)
        except OSError as exc:
            return f"script-write-failed:{type(exc).__name__}"
    if previous_script != target_script:
        return _remove_path(scope_dir, previous_script)
    return None


def remove_skill_script(store: Any, record: MemoryRecord) -> str | None:
    """Remove a rejected staged replacement's script and empty directories."""
    rel = record.rel_path
    if not isinstance(rel, str) or not rel.endswith("/SKILL.md"):
        return None
    scope_dir = Path(store.scope_dir)
    script = scope_dir / script_identity_for_rel(rel)
    error = _remove_path(scope_dir, script)
    if error:
        return error
    parent = script.parent
    while parent != scope_dir / "memories" and _within_scope(scope_dir, parent):
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent
    return None


def write_skill_script(store: Any, rel_path: str, content: str) -> dict[str, Any] | None:
    """Write a redacted script beside ``rel_path`` and return its descriptor."""
    scope_dir = Path(store.scope_dir)
    target = scope_dir / script_identity_for_rel(rel_path)
    if not _within_scope(scope_dir, target):
        return None
    redacted = redact_secrets(content)
    _atomic_write(target, redacted, mode=0o755)
    return script_descriptor(script_identity_for_rel(rel_path), redacted)


def carry_script_on_relocation(store: Any, previous_rel: str, record: MemoryRecord) -> str | None:
    """Move the sibling script when a skill record changes location.

    Called after a record is restaged or promoted so an active ``check.sh`` is
    never left behind as an orphan while the owning ``SKILL.md`` moved. On an
    unreadable/escaping source the symlink is removed and a stable error is
    recorded instead of following it.
    """
    target_rel = record.rel_path
    if (
        not previous_rel.endswith("/SKILL.md")
        or not isinstance(target_rel, str)
        or not target_rel.endswith("/SKILL.md")
    ):
        return None
    scope_dir = Path(store.scope_dir)
    previous_script = scope_dir / script_identity_for_rel(previous_rel)
    target_script = scope_dir / script_identity_for_rel(target_rel)
    if previous_script == target_script:
        return None
    if not previous_script.exists() and not previous_script.is_symlink():
        return None
    error: str | None = None
    redacted: str | None = None
    if previous_script.is_symlink() or not _within_scope(scope_dir, previous_script):
        error = "unsafe-skill-path"
    elif not previous_script.is_file():
        error = "unsafe-skill-path"
    else:
        try:
            redacted = redact_secrets(previous_script.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            error = "script-unreadable"
    if redacted is not None:
        try:
            _atomic_write(target_script, redacted, mode=0o755)
        except OSError:
            error = "script-write-failed"
    removal_error = _remove_path(scope_dir, previous_script)
    if removal_error and error is None:
        error = removal_error
    descriptors = (
        [script_descriptor(script_identity_for_rel(target_rel), redacted)]
        if redacted is not None and error is None
        else []
    )
    set_script_snapshot(record, descriptors)
    if error is not None:
        scan = dict(record.security_scan or {})
        scan["scripts_error"] = error
        record.security_scan = scan
    store.upsert_record(record)
    return error
