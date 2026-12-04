"""L1 ingestion, L2 duplicate merges, L3 candidate staging and telemetry."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime
from typing import Any

from agent_memory._consolidation_extract import _coerce_atoms
from agent_memory.config import RetrievalConfig
from agent_memory.core_ownership import append_core_bullet, summary_in_core_md
from agent_memory.models import (
    CandidateAtom,
    MemoryRecord,
    MemorySource,
    TelemetryItem,
    TrustLevel,
    generate_memory_id,
    utc_now_iso,
)
from agent_memory.open_loops import save_open_loops
from agent_memory.security import (
    apply_quarantine,
    scan_record,
)

MergeThresholds = tuple[float, float]


def _embeddings_module() -> Any:
    from agent_memory import embeddings as embeddings_module

    return embeddings_module


def _iso_to_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _thresholds(config: RetrievalConfig | None) -> MergeThresholds:
    if config is not None:
        cosine = getattr(config, "l2_merge_cosine_threshold", None)
        jaccard = getattr(config, "l2_merge_jaccard_threshold", None)
        return (
            float(cosine) if cosine is not None else 0.88,
            float(jaccard) if jaccard is not None else 0.75,
        )
    return (0.88, 0.75)


def _atom_record(
    atom: CandidateAtom,
    session_id: str,
    agent: str = "cli",
    trust: TrustLevel = "transcript",
) -> MemoryRecord:
    """Fresh L1 record for an atom, carrying its confidence and origin trust."""
    anchor = getattr(atom, "transcript_anchor", None)
    src = MemorySource(
        agent=agent,
        session_id=session_id,
        confidence=atom.confidence,
        transcript_anchor=str(anchor) if anchor else None,
        trust=trust,
    )
    rec = MemoryRecord(
        id=generate_memory_id(),
        type=atom.type,
        summary=atom.summary,
        body=atom.body,
        level="L1",
        status="provisional",
        scope=atom.scope,
        entities=list(dict.fromkeys(atom.entities)),
        source=src,
        trigger=atom.trigger,
    )
    if anchor:
        rec.extra_provenance.append({"session_id": session_id, "transcript_anchor": str(anchor)})
    return rec


def _stage_l3_candidate(
    store: Any,
    record: MemoryRecord,
    session_id: str,
    agent: str = "cli",
) -> MemoryRecord | None:
    """Stage an L3 promotion candidate in memories/staging/ (idempotent per source record).

    Skips staging when a candidate for ``record`` is already staged or when
    ``record.summary`` is already a bullet in ``core.md`` (already promoted).
    """
    if record.level == "L3":
        return None
    try:
        existing_staged = store.list_records(status="staged", include_archived=True)
        for cand in existing_staged or []:
            if (
                isinstance(cand, MemoryRecord)
                and cand.level == "L3"
                and cand.supersedes == record.id
            ):
                return cand
    except Exception:
        pass
    if summary_in_core_md(store, record.summary):
        return None
    promoted = MemoryRecord(
        id=generate_memory_id(prefix="core"),
        type=record.type,
        summary=record.summary,
        body=record.body,
        level="L3",
        status="staged",
        scope=record.scope,
        entities=list(record.entities),
        source=MemorySource(
            agent=agent,
            session_id=session_id,
            confidence=record.source.confidence,
            trust=record.source.trust,
        ),
        trigger=record.trigger,
        supersedes=record.id,
        ttl_policy="permanent",
    )
    try:
        saved = store.upsert_record(promoted)
        return saved if isinstance(saved, MemoryRecord) else promoted
    except Exception:
        return None


class _BatchEmbeddings:
    """Embeddings of duplicate-check texts, memoized for one ingestion batch.

    Each distinct text is embedded once per batch. Memoized vectors are dropped
    whenever the provider reports a different embedding space (for example after
    degrading to its fallback), so vectors from different spaces are never compared.
    """

    def __init__(self, provider: Any) -> None:
        self._provider = provider
        self._space: Any = None
        self._vectors: dict[str, list[float]] = {}

    def vectors_for(self, texts: list[str]) -> dict[str, list[float]]:
        if self._provider is None:
            return {}
        self._track_space()
        missing = [text for text in dict.fromkeys(texts) if text not in self._vectors]
        if missing:
            self._embed(missing)
            if self._track_space():
                self._embed(list(dict.fromkeys(texts)))
        return self._vectors

    def _track_space(self) -> bool:
        """Adopt the provider's current space, forgetting vectors if it changed."""
        space_of = getattr(self._provider, "embedding_space", None)
        space = space_of() if callable(space_of) else None
        if space == self._space:
            return False
        self._space = space
        self._vectors.clear()
        return True

    def _embed(self, texts: list[str]) -> None:
        try:
            embedded = self._provider.embed_texts(texts)
        except Exception:
            return
        for text, vector in zip(texts, embedded or [], strict=False):
            if isinstance(vector, (list, tuple)) and vector:
                self._vectors[text] = [float(x) for x in vector]


def _find_duplicate(
    store: Any, atom: CandidateAtom, threshold: MergeThresholds, embeddings_memo: _BatchEmbeddings
) -> MemoryRecord | None:
    """Return the active same-type record this atom merges into, if any.

    Similarity is a per-record max of cosine similarity (when an embedding provider is
    available) and token/Jaccard similarity; merging requires the same type and an
    inactive/archived-free active record.
    """
    try:
        candidates = store.list_records(type=atom.type, include_archived=False)
    except TypeError:
        candidates = store.list_records(type=atom.type)
    except Exception:
        candidates = []
    cosine_threshold, jaccard_threshold = threshold
    embeddings = _embeddings_module()
    atom_text = f"{atom.summary}\n{atom.body}".strip()
    vectors = embeddings_memo.vectors_for([atom_text] + [r.content for r in candidates or []])
    best: tuple[float, MemoryRecord] | None = None
    for record in candidates or []:
        if record.status in ("archived", "staged") or record.superseded_by:
            continue
        cosine = 0.0
        atom_vec = vectors.get(atom_text)
        rec_vec = vectors.get(record.content)
        if atom_vec and rec_vec:
            try:
                cosine = embeddings.cosine_similarity(atom_vec, rec_vec)
            except Exception:
                cosine = 0.0
        try:
            jaccard = embeddings.jaccard_similarity(
                atom_text, list(atom.entities), record.content, list(record.entities)
            )
        except Exception:
            jaccard = 0.0
        score = max(jaccard, cosine)
        if jaccard >= jaccard_threshold or cosine >= cosine_threshold:
            if best is None or score > best[0]:
                best = (score, record)
    return best[1] if best else None


def _merge_atom_into_record(
    store: Any,
    target: MemoryRecord,
    atom: CandidateAtom,
    session_id: str,
    config: RetrievalConfig | None,
    trust: TrustLevel = "transcript",
    agent: str = "cli",
) -> tuple[MemoryRecord, list[dict[str, str]]]:
    """L1 -> L2 deterministic lazy merge: fold the new observation into ``target``.

    The combined payload is scanned before it replaces ``target``. If merging
    would introduce scanner findings (for example because an unscanned legacy
    target carries an injection string), the atom is staged as a quarantine
    record instead and the existing record is left byte-for-byte unchanged.
    Returns ``(saved_record, findings)``; a non-empty findings list means the
    merge was refused and ``saved_record`` is the staged atom.
    """
    pending = _atom_record(atom, session_id, agent=agent, trust=trust)
    provenance: dict[str, Any] = {
        "merged_session_id": session_id,
        "merged_at": utc_now_iso(),
        "merged_summary": atom.summary,
    }
    anchor = getattr(atom, "transcript_anchor", None)
    if anchor:
        provenance["transcript_anchor"] = str(anchor)
    combined_body = (target.body or "").strip()
    addition = atom.summary.strip()
    if addition and addition.lower() not in (target.summary or "").lower():
        if combined_body:
            combined_body = f"{combined_body}\n- {addition}"
        else:
            combined_body = f"- {addition}"
    merged = dataclass_replace(
        target,
        level="L2",
        recall_count=target.recall_count + 1,
        version=target.version + 1,
        last_recalled_at=utc_now_iso(),
        entities=list(dict.fromkeys(list(target.entities) + list(atom.entities))),
        extra_provenance=list(target.extra_provenance) + [provenance],
        body=combined_body,
    )
    findings = scan_record(merged)
    if findings:
        apply_quarantine(pending, findings)
        saved_pending = store.upsert_record(pending)
        saved = saved_pending if isinstance(saved_pending, MemoryRecord) else pending
        return saved, [finding.to_dict() for finding in findings]
    saved = store.upsert_record(merged)
    return (saved if isinstance(saved, MemoryRecord) else merged), []


def ingest_extracted_atoms(
    store: Any,
    session_id: str,
    atoms: Sequence[CandidateAtom | dict[str, Any]],
    open_loops: list[str] | None = None,
    telemetry: Sequence[TelemetryItem | dict[str, Any]] | None = None,
    config: RetrievalConfig | None = None,
    embedding_provider: Any = None,
    agent: str = "cli",
    trust: TrustLevel = "transcript",
    injected_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Apply the L0 -> L1 -> L2 -> L3 gate rules to extracted atoms.

    Every atom is scanned before it can merge into a good record, supersede a
    predecessor, or append to ``core.md``. Scanner-positive atoms are written
    as staged quarantine records with stable finding codes; they are reported
    in both ``staged`` (so existing callers see them pending) and
    ``quarantined``. ``trust`` describes the extraction origin and defaults to
    ``transcript`` because atoms come from session text, never direct input.

    ``injected_ids`` is the trusted set of memory ids exposed to the extractor.
    When supplied (including an explicit empty set), contradiction and telemetry
    targets are restricted to that set. Omitting it preserves compatibility for
    lower-level direct callers that have their own trusted input.

    Returns a summary dict describing created, merged, staged, quarantined,
    suppressed, and superseded memory ids plus the working state written for
    the session.
    """
    created: list[str] = []
    merged: list[str] = []
    staged: list[str] = []
    quarantined: list[str] = []
    superseded: list[str] = []
    skipped: list[str] = []
    threshold = _thresholds(config)
    promotion_threshold = (
        int(getattr(config, "l3_promotion_recall_threshold", 3)) if config is not None else 3
    )

    authorized_ids = set(injected_ids) if injected_ids is not None else None
    normalized_atoms: list[CandidateAtom] = []
    for atom in atoms or []:
        if isinstance(atom, CandidateAtom):
            normalized_atoms.append(atom)
            continue
        if isinstance(atom, dict):
            normalized_atoms.extend(_coerce_atoms([atom]))

    # Reject unauthorized targets before scanning/staging: an attacker must not
    # get a quarantine record (or any other write) merely for naming a victim.
    allowed_atoms: list[CandidateAtom] = []
    for atom in normalized_atoms:
        if (
            authorized_ids is not None
            and atom.contradicts_id
            and atom.contradicts_id not in authorized_ids
        ):
            skipped.append(f"unauthorized-contradiction:{atom.contradicts_id}")
            continue
        allowed_atoms.append(atom)
    normalized_atoms = allowed_atoms

    embeddings_memo = _BatchEmbeddings(embedding_provider)
    for atom in normalized_atoms:
        if not atom.summary.strip():
            skipped.append("empty-summary")
            continue

        # Scan the full atom payload before any duplicate/contradiction/core
        # effect. A suspicious atom must not mutate or retire a good record.
        preview = _atom_record(atom, session_id, agent=agent, trust=trust)
        findings = scan_record(preview)
        if findings:
            apply_quarantine(preview, findings)
            store.upsert_record(preview)
            quarantined.append(preview.id)
            staged.append(preview.id)
            continue

        contradiction_target = (
            _get_active(store, atom.contradicts_id) if atom.contradicts_id else None
        )
        if contradiction_target is not None:
            outcome = _handle_contradiction(
                store, contradiction_target, atom, session_id, agent=agent, trust=trust
            )
            if outcome is None:
                skipped.append(atom.contradicts_id or "contradiction")
            else:
                saved, action = outcome
                if action == "supersede":
                    superseded.append(contradiction_target.id)
                    created.append(saved.id)
                else:
                    staged.append(saved.id)
            continue

        duplicate = _find_duplicate(store, atom, threshold, embeddings_memo)
        if duplicate is not None and not _contradicts(atom, duplicate):
            merged_record, merge_findings_list = _merge_atom_into_record(
                store,
                duplicate,
                atom,
                session_id,
                config,
                trust=trust,
                agent=agent,
            )
            if merge_findings_list:
                quarantined.append(merged_record.id)
                staged.append(merged_record.id)
                continue
            merged.append(merged_record.id)
            if merged_record.recall_count >= promotion_threshold:
                candidate = _stage_l3_candidate(store, merged_record, session_id, agent=agent)
                if candidate is not None:
                    staged.append(candidate.id)
            continue

        record = preview
        action = _apply_status_gate(record)
        store.upsert_record(record)
        if action == "staged":
            staged.append(record.id)
        else:
            created.append(record.id)
        if action == "verified_core":
            append_core_bullet(store, record)

    state, quarantined_loops = save_open_loops(
        store, session_id, open_loops or [], agent=agent, trust=trust
    )
    if quarantined_loops:
        quarantined.extend(quarantined_loops)
        staged.extend(quarantined_loops)
    telemetry_summary = apply_telemetry(
        store,
        telemetry or [],
        session_id=session_id,
        config=config,
        authorized_ids=authorized_ids,
    )

    return {
        "session_id": session_id,
        "created": created,
        "merged": merged,
        "staged": staged,
        "quarantined": quarantined,
        "quarantined_open_loops": quarantined_loops,
        "superseded": superseded,
        "skipped": skipped,
        "open_loops": (open_loops or [])[:5],
        "telemetry": telemetry_summary,
        "working_state": state.to_dict() if state else None,
    }


def _apply_status_gate(record: MemoryRecord) -> str:
    """Normal L1 indexing gate; returns 'staged', 'verified_core', or 'provisional'."""
    if record.type == "procedural":
        record.status = "staged"
        return "staged"
    if record.source.confidence == "user-stated":
        record.status = "verified"
        return "verified_core" if _is_foundational(record) else "verified"
    record.status = "provisional"
    return "provisional"


def _is_foundational(record: MemoryRecord) -> bool:
    if record.type != "semantic":
        return False
    text = record.content.lower()
    return any(term in text for term in ("always", "never", "convention", "prefer", "standard"))


def compute_record_heat(record: MemoryRecord, now: datetime | None = None) -> float:
    """Compute Tencent MemoryOS-style page heat for L3 <-> L2 replacement."""
    ref_now = now if now is not None else datetime.now(UTC)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=UTC)
    active_iso = record.last_recalled_at or getattr(record, "updated_at", None) or record.created_at
    active_dt = _iso_to_datetime(str(active_iso) if active_iso else None)
    if active_dt is not None and active_dt.tzinfo is None:
        active_dt = active_dt.replace(tzinfo=UTC)
    days = max(0.0, (ref_now - active_dt).total_seconds() / 86400.0) if active_dt else 0.0
    return (
        2.0 * math.log(1.0 + max(0, int(record.recall_count)))
        + math.exp(-days / 30.0)
        - 1.5 * max(0, int(record.ignored_count))
    )


def _harmful_event_count(store: Any, memory_id: str) -> int:
    """Number of prior ``harmful`` recall events recorded for ``memory_id``."""
    try:
        conn = store.conn
    except Exception:
        return 0
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM recall_events WHERE memory_id = ? AND label = ?",
            (memory_id, "harmful"),
        ).fetchone()
    except Exception:
        return 0
    return int(row["n"] if row is not None else 0)


def _get_active(store: Any, memory_id: str) -> MemoryRecord | None:
    try:
        rec = store.get_record(memory_id)
        return rec if isinstance(rec, MemoryRecord) else None
    except Exception:
        return None


def _contradicts(atom: CandidateAtom, record: MemoryRecord) -> bool:
    """Detect an opposite preference on an identical entity/topic."""
    if atom.contradicts_id and atom.contradicts_id == record.id:
        return True
    atom_entities = {e.lower() for e in atom.entities}
    record_entities = {e.lower() for e in record.entities}
    shared = atom_entities & record_entities
    if not shared:
        return False
    atom_negative = bool(re.search(r"\b(?:never|don'?t|do not|avoid|stop)\b", atom.summary, re.I))
    record_negative = bool(
        re.search(r"\b(?:never|don'?t|do not|avoid|stop)\b", record.summary, re.I)
    )
    return atom_negative != record_negative and bool(shared)


def _safe_log_event(
    store: Any, session_id: str, memory_id: str, label: str, reason: str | None
) -> None:
    try:
        store.log_recall_event(session_id, memory_id, label, reason)
    except Exception:
        pass


def _handle_contradiction(
    store: Any,
    target: MemoryRecord,
    atom: CandidateAtom,
    session_id: str,
    agent: str = "cli",
    trust: TrustLevel = "transcript",
) -> tuple[MemoryRecord, str] | None:
    """Contradiction handling for provisional (supersede) vs verified (stage) targets."""
    if target.status not in ("provisional", "verified"):
        return None
    new_record = _atom_record(atom, session_id, agent=agent, trust=trust)
    new_record.supersedes = target.id
    new_record.summary = atom.summary
    new_record.status = "provisional" if target.status == "provisional" else "staged"
    try:
        saved = store.upsert_record(new_record)
    except Exception:
        return None
    if target.status == "provisional":
        try:
            store.archive_record(target.id, superseded_by=saved.id)
        except Exception:
            pass
        _safe_log_event(store, session_id, saved.id, "harmful", "contradicts " + target.id)
        return saved, "supersede"
    _safe_log_event(store, session_id, saved.id, "harmful", "contradicts verified " + target.id)
    return saved, "stage"


# ---------------------------------------------------------------------------
# Telemetry
# ---------------------------------------------------------------------------


def apply_telemetry(
    store: Any,
    telemetry: Sequence[TelemetryItem | dict[str, Any]],
    session_id: str = "manual",
    config: RetrievalConfig | None = None,
    agent: str = "cli",
    authorized_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Apply session-end recall feedback: used / ignored / harmful.

    ``authorized_ids`` optionally restricts feedback to ids exposed to the
    extractor. ``None`` preserves unrestricted behavior for trusted direct
    callers; an empty set rejects every target.
    """
    used: list[str] = []
    ignored: list[str] = []
    harmful: list[str] = []
    promoted: list[str] = []
    auto_archived: list[str] = []
    errors: list[str] = []
    threshold = (
        int(getattr(config, "l3_promotion_recall_threshold", 3)) if config is not None else 3
    )

    for item in telemetry or []:
        if isinstance(item, dict):
            memory_id = str(item.get("memory_id") or item.get("id") or "").strip()
            label = item.get("label") or item.get("outcome")
            reason = item.get("reason")
            if not memory_id or label not in ("used", "ignored", "harmful"):
                errors.append(f"invalid:{memory_id or 'unknown'}")
                continue
            item = TelemetryItem(memory_id=memory_id, label=label, reason=reason)
        elif not isinstance(item, TelemetryItem):
            errors.append("invalid:item")
            continue

        if authorized_ids is not None and item.memory_id not in authorized_ids:
            errors.append(f"unauthorized:{item.memory_id}")
            continue

        record = _get_active(store, item.memory_id)
        if record is None:
            errors.append(f"missing:{item.memory_id}")
            continue

        try:
            if item.label == "used":
                record.recall_count += 1
                record.last_recalled_at = utc_now_iso()
                record.version += 1
                store.upsert_record(record)
                _safe_log_event(store, session_id, record.id, "used", item.reason)
                used.append(record.id)
                if record.recall_count >= threshold:
                    cand = _stage_l3_candidate(store, record, session_id, agent=agent)
                    if cand is not None:
                        promoted.append(cand.id)
            elif item.label == "ignored":
                record.ignored_count += 1
                record.version += 1
                store.upsert_record(record)
                _safe_log_event(store, session_id, record.id, "ignored", item.reason)
                ignored.append(record.id)
            elif item.label == "harmful":
                record.status = "staged"
                record.version += 1
                store.upsert_record(record)
                prior_harmful = _harmful_event_count(store, record.id)
                _safe_log_event(store, session_id, record.id, "harmful", item.reason)
                harmful.append(record.id)
                if prior_harmful + 1 >= 2:
                    auto_archived.append(record.id)
                    try:
                        store.archive_record(record.id)
                    except Exception:
                        pass
        except Exception as exc:
            errors.append(f"error:{item.memory_id}:{type(exc).__name__}")

    return {
        "used": used,
        "ignored": ignored,
        "harmful": harmful,
        "promoted": promoted,
        "auto_archived": auto_archived,
        "errors": errors,
    }
