"""Procedural skills: capture, trigger matching, and outcome telemetry.

A skill is a versioned procedure with explicit trigger conditions (plan.md
Section 6). Verified (or user-stated) skills live at
``memories/skills/<slug>/SKILL.md``; agent-inferred skills that are not yet
verified land in ``memories/staging/skills/<slug>/SKILL.md`` for review. Every
skill is also indexed as a ``procedural`` memory record so retrieval can match
it by trigger fingerprint first and by keyword fallback.
"""

from __future__ import annotations

import fnmatch
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from ._fsio import atomic_write_text
from .eligibility import is_eligible
from .models import (
    ConfidenceType,
    MemoryRecord,
    MemorySource,
    TrustLevel,
    generate_memory_id,
    utc_now_iso,
)
from .redaction import redact_secrets
from .security import (
    apply_quarantine,
    invalidate_payload_approval,
    merge_findings,
    normalize_script_descriptors,
    scan_record,
    set_script_snapshot,
)
from .skill_sidecars import (
    SCRIPT_FIELD,
    SkillScriptState,
    adopt_retained_script,
    candidate_matches_prior_approval,
    descriptors_for_target,
    destination_is_free,
    inspect_script_at,
    owned_record_for_rel,
    script_descriptor,
    script_identity_for_rel,
    write_skill_script,
)

if TYPE_CHECKING:
    from .store import ScopeStore

__all__ = [
    "auto_evolve_skills_from_turns",
    "create_skill",
    "evolve_skill",
    "match_skills",
    "record_skill_outcome",
]

FINGERPRINT_KEYS = ("tool", "error_class", "os", "path_glob")
EMA_ALPHA = 0.3

_WORD_RE = re.compile(r"[a-z0-9]+")
_FAILURE_TEXT_RE = re.compile(
    r"\b(?:error|exception|traceback|failed|failure|fatal|command not found|permission denied|errno)\b",
    flags=re.IGNORECASE,
)
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "are",
        "was",
        "were",
        "with",
        "when",
        "that",
        "this",
        "from",
        "into",
        "how",
        "why",
        "not",
        "you",
        "your",
        "our",
        "use",
        "used",
        "using",
        "via",
        "after",
        "before",
        "then",
        "than",
        "has",
        "have",
        "had",
        "all",
        "any",
        "can",
        "could",
        "should",
        "would",
        "get",
        "got",
        "set",
        "new",
        "one",
        "two",
        "its",
        "his",
        "her",
    }
)
_OS_ALIASES = {"macos": "darwin", "mac": "darwin", "win": "windows", "win32": "windows"}


#: Device names Windows refuses as a file or directory name, whatever the
#: extension. A skill called "CON" would otherwise be unwritable there.
_WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)


def _slugify(name: str) -> str:
    """Canonical skill slug: lowercase, non-alphanumeric runs collapsed to dashes."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).strip().lower()).strip("-")
    if not slug:
        return "skill"
    if slug in _WINDOWS_RESERVED_NAMES:
        return f"{slug}-skill"
    return slug


def _human_title(name: str, steps_markdown: str) -> str:
    """Clean human-readable skill title.

    ``MemoryEngine.add`` derives ``name`` from the content's first line and
    passes a slug ("use-pnpm", "resolving-contradicting-memories-in-agen"),
    so the record summary would be a bare slug. Prefer the first meaningful
    line of ``steps_markdown`` — the full title — when the slug name is
    truncated relative to it; keep the slug when it already is the title.
    """
    candidate = str(name).strip()
    body_first = _first_text_line(steps_markdown)
    if not candidate:
        return body_first or "skill"
    if " " not in candidate:
        cand_slug = _slugify(candidate)
        body_slug = _slugify(body_first) if body_first else ""
        if not body_first:
            return cand_slug
        if body_slug and body_slug.startswith(cand_slug) and body_first != candidate:
            return body_first
        if candidate == cand_slug:
            if body_slug == candidate:
                return candidate
            if candidate.endswith("-agen") or len(candidate) < 12:
                return body_first
            return candidate
        return body_first
    return candidate


def _first_text_line(steps_markdown: str) -> str:
    """First heading/step line of a skill body, stripped of markup."""
    for raw_line in str(steps_markdown or "").strip().splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        text = stripped.lstrip("#").strip()
        text = re.sub(r"^\d+[.)]\s*", "", text)  # drop "1. " step numbering
        text = re.sub(r"^[-*]\s+", "", text)  # drop bullet markers
        if text:
            return text
    return ""


def _store_scope(store: ScopeStore) -> str:
    return str(getattr(store, "scope", "project") or "project")


def _tokenize(text: str) -> list[str]:
    return [t for t in _WORD_RE.findall(str(text).lower()) if len(t) >= 3 and t not in _STOPWORDS]


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", str(text).lower())).strip()


def _norm_os(value: str) -> str:
    key = str(value).strip().lower()
    return _OS_ALIASES.get(key, key)


def _current_os() -> str:
    return _norm_os(sys.platform)


def _skill_rel_path(slug: str, staged: bool) -> str:
    if staged:
        return f"memories/staging/skills/{slug}/SKILL.md"
    return f"memories/skills/{slug}/SKILL.md"


def _confidence_label(record: MemoryRecord) -> str:
    return "verified" if record.status == "verified" else "agent-inferred"


def _write_atomic(path: Path, text: str) -> None:
    """Write one skill file; LF-only bytes on every platform (see ``_fsio``)."""
    atomic_write_text(path, text)


def _render_skill_md(record: MemoryRecord, display_name: str) -> str:
    """Render SKILL.md: contract skill frontmatter first, record metadata after.

    The trailing record fields (id/type/status/trigger/success_rate/...) make
    the file round-trip through ``MemoryRecord.from_markdown`` so a
    ``ScopeStore.sync`` re-index reproduces the same procedural record.
    """
    frontmatter: dict[str, Any] = {
        "name": _slugify(display_name),
        "version": record.version,
        "trigger": record.trigger or {},
        "confidence": _confidence_label(record),
        "success_rate": record.success_rate if record.success_rate is not None else 1.0,
    }
    frontmatter.update(record.to_frontmatter_dict(include_history=True))
    fm_text = yaml.safe_dump(
        frontmatter, sort_keys=False, allow_unicode=True, default_flow_style=False
    ).strip()
    heading = str(display_name).strip() or record.id
    if not heading.startswith("#"):
        heading = f"# {heading}"
    body = record.body.strip()
    parts = [f"---\n{fm_text}\n---", heading]
    if body:
        parts.append(body)
    return "\n\n".join(parts) + "\n"


def create_skill(
    store: ScopeStore,
    name: str,
    steps_markdown: str,
    trigger: dict[str, Any],
    confidence: ConfidenceType = "agent-inferred",
    check_script: str | None = None,
    verified: bool = False,
    record_id: str | None = None,
    agent: str = "agent-memory",
    session_id: str = "skill-capture",
    trust: TrustLevel = "verified_agent",
) -> MemoryRecord:
    """Create a procedural skill, index it in ``store``, and return its record.

    The record id is a standard ``mem_*`` id (or ``record_id`` when a caller
    passes one), while the markdown still lands at ``memories/skills/<slug>/SKILL.md``
    (or ``memories/staging/skills/<slug>/SKILL.md`` when the skill is
    agent-inferred and not yet verified). ``record.summary`` carries the clean
    human-readable title rather than the slug.

    The full payload (steps, trigger, ``check_script``, and any retained
    sibling ``check.sh``) is scanned before any file is written. A
    scanner-positive skill is forced into staging with findings and never
    writes an active ``SKILL.md``; ``check.sh`` is redacted before it is
    persisted.

    A slug that still has an active, approved bundle is never overwritten by a
    changed payload: the predecessor ``SKILL.md``/``check.sh`` stay in place and
    the changed candidate is staged as a complete bundle for review. Repeating
    the identical accepted payload is an idempotent no-op.
    """
    slug = _slugify(name)
    title = _human_title(name, steps_markdown)
    inferred = (not verified) and (confidence == "agent-inferred")
    scripts = {"script": str(check_script)} if check_script else None
    active_rel = _skill_rel_path(slug, staged=False)
    retained: SkillScriptState | None = None
    orphan_retained = False
    predecessor: MemoryRecord | None = None
    if check_script is None:
        if destination_is_free(store, active_rel):
            # Archive/delete can leave a previously reviewed check.sh behind
            # at the same slug. Reusing the slug without a supplied script
            # must not silently activate those unreviewed bytes: inspect them
            # with the new payload so a suspicious script stages the bundle.
            candidate_retained = inspect_script_at(store, active_rel)
            if candidate_retained.present:
                retained = candidate_retained
                orphan_retained = True
        else:
            # A live record still owns this slug. Its sibling check.sh is part
            # of any bundle subsequently created at the same path, so scan it
            # and preserve it instead of silently inheriting it.
            predecessor = owned_record_for_rel(store, active_rel)
            candidate_retained = inspect_script_at(store, active_rel)
            if candidate_retained.present:
                retained = candidate_retained
    candidate = MemoryRecord(
        id=record_id if (record_id and str(record_id).startswith("mem_")) else generate_memory_id(),
        type="procedural",
        summary=title,
        body=str(steps_markdown).strip(),
        status="staged" if inferred else "verified",
        scope=_store_scope(store),  # type: ignore[arg-type]
        entities=[f"skill:{slug}"],
        source=MemorySource(
            agent=agent,
            session_id=session_id,
            turn=0,
            confidence=confidence,
            trust=trust,
        ),
        trigger=dict(trigger or {}),
        success_rate=1.0,
    )
    findings = scan_record(
        candidate,
        scripts=scripts,
        extra_texts=(
            {SCRIPT_FIELD: retained.raw}
            if retained is not None and retained.raw is not None
            else None
        ),
    )
    if retained is not None:
        findings = merge_findings(findings, retained.findings)

    # Re-creating an approved still-active bundle must not drop its approval
    # and inherit its script. An identical combined payload is an idempotent
    # re-creation; anything else stages without touching the predecessor.
    approval_state = candidate_matches_prior_approval(predecessor, candidate, retained, active_rel)
    if approval_state is True and predecessor is not None and not inferred:
        return predecessor
    replacement = approval_state is False and predecessor is not None
    staged = inferred or bool(findings) or replacement
    if replacement:
        assert predecessor is not None
        candidate.supersedes = predecessor.id
        candidate.version = int(predecessor.version or 1) + 1
        if candidate.version > 1:
            rel_path = _skill_rel_path(f"{slug}-v{candidate.version}", staged=True)
        else:
            rel_path = _skill_rel_path(slug, staged=True)
    else:
        rel_path = _skill_rel_path(slug, staged)
    chosen_id = candidate.id
    version = candidate.version
    if not (record_id and str(record_id).startswith("mem_")):
        existing_row = store.conn.execute(
            "SELECT id, version FROM memories WHERE rel_path = ? AND status != 'archived'",
            (rel_path,),
        ).fetchone()
        if existing_row is not None:
            chosen_id = str(existing_row[0])
            # An existing pending replacement keeps its published version path.
            version = int(existing_row[1] or 1) + (0 if replacement else 1)
    candidate.id = chosen_id
    candidate.version = version
    candidate.status = "staged" if staged else "verified"
    if replacement:
        prior_scan = dict(predecessor.security_scan or {}) if predecessor is not None else {}
        approval = prior_scan.get("approval")
        if isinstance(approval, dict):
            candidate.security_scan = {"approval": dict(approval)}
        candidate.security_findings = [finding.to_dict() for finding in findings]
        previous_scripts = normalize_script_descriptors(prior_scan.get("scripts"))
        current_scripts = descriptors_for_target(retained, rel_path) if retained is not None else []
        changed_fields = (
            ["script"] if previous_scripts != normalize_script_descriptors(current_scripts) else []
        )
        invalidate_payload_approval(candidate, "payload-changed", changed_fields=changed_fields)
    if findings:
        apply_quarantine(candidate, findings)
    candidate.status = "staged" if staged else "verified"
    if check_script:
        script_snapshot = [
            script_descriptor(script_identity_for_rel(rel_path), redact_secrets(str(check_script)))
        ]
    elif retained is not None:
        script_snapshot = descriptors_for_target(retained, rel_path)
    else:
        script_snapshot = None
    if script_snapshot:
        set_script_snapshot(candidate, script_snapshot)
    record = store.upsert_record(candidate)
    skill_md = Path(store.scope_dir) / rel_path
    _write_atomic(skill_md, _render_skill_md(record, title))
    record.rel_path = rel_path
    store._replace_file_index_row(record, skill_md)
    if check_script:
        check_sh = skill_md.parent / "check.sh"
        _write_atomic(check_sh, redact_secrets(str(check_script)))
        os.chmod(check_sh, 0o755)
    elif retained is not None:
        retain_error = _retain_script(store, retained, rel_path, orphan=orphan_retained)
        if retain_error is not None:
            scan = dict(record.security_scan or {})
            scan["scripts_error"] = retain_error
            record.security_scan = scan
            store.upsert_record(record)
    return record


def _retain_script(
    store: ScopeStore, state: SkillScriptState, rel_path: str, *, orphan: bool
) -> str | None:
    """Place a retained script with the bundle without stealing a live script.

    An unowned leftover from an archived/deleted skill is moved (the orphan
    safeguard). A script that belongs to a still-active predecessor is copied
    so the staged candidate is complete while the active bundle keeps running.
    """
    if orphan:
        return adopt_retained_script(store, state, rel_path)
    if state.redacted is None:
        return None
    if state.identity == script_identity_for_rel(rel_path):
        return None
    descriptor = write_skill_script(store, rel_path, state.raw or state.redacted)
    return None if descriptor is not None else "script-write-failed"


def _fingerprint_match(trigger: dict[str, Any], context: dict[str, Any]) -> int:
    """Count confirmed trigger fingerprint keys; 0 means no fingerprint match.

    A trigger key only counts when the context confirms it: ``os`` falls back
    to the current platform and ``error_class`` also accepts an ``error`` string.
    """
    if not isinstance(trigger, dict):
        return 0
    specified = [key for key in FINGERPRINT_KEYS if _normalize(trigger.get(key) or "")]
    if not specified:
        return 0
    matched = 0
    for key in specified:
        raw = str(trigger[key]).strip()
        if key == "tool":
            ctx = context.get("tool")
            ok = ctx is not None and str(ctx).strip().lower() == raw.lower()
        elif key == "error_class":
            ctx = context.get("error_class") or context.get("error")
            ok = ctx is not None and bool(_normalize(raw)) and _normalize(raw) in _normalize(ctx)
        elif key == "os":
            ctx = context.get("os") or _current_os()
            ok = _norm_os(raw) == _norm_os(str(ctx))
        else:  # path_glob
            ctx = context.get("path") or context.get("file") or context.get("path_glob")
            ok = ctx is not None and (
                fnmatch.fnmatch(str(ctx).lower(), raw.lower())
                or fnmatch.fnmatch(raw.lower(), str(ctx).lower())
                or str(ctx).lower() == raw.lower()
            )
        if not ok:
            return 0
        matched += 1
    return matched


def _keyword_score(query_tokens: list[str], record: MemoryRecord) -> int:
    if not query_tokens:
        return 0
    summary = record.summary.lower()
    trigger_text = " ".join(str(v) for v in (record.trigger or {}).values())
    text = "\n".join(
        [summary, record.body or "", trigger_text, " ".join(record.entities or [])]
    ).lower()
    score = 0
    for token in query_tokens:
        if token in text:
            score += 2 if token in summary else 1
    return score


def _rank_key(item: tuple[int, MemoryRecord]) -> tuple[int, float, int]:
    score, record = item
    return (-score, -(record.success_rate or 0.0), -record.recall_count)


def match_skills(
    query: str,
    stores: list[ScopeStore],
    context: dict[str, Any] | None = None,
    limit: int = 2,
) -> list[MemoryRecord]:
    """Match procedural skills by trigger fingerprint first, keyword fallback second.

    Fingerprint keys are ``tool``/``error_class``/``os``/``path_glob``; a skill
    fingerprint-matches when every key it specifies is confirmed by ``context``.
    The remaining skills compete on keyword overlap with the query over their
    summary/body/trigger/entities. At most ``limit`` records are returned.
    """
    context = context or {}
    query_tokens = _tokenize(query or "")
    fingerprint: list[tuple[int, MemoryRecord]] = []
    keyword: list[tuple[int, MemoryRecord]] = []
    seen: set[str] = set()
    for store in stores:
        if store is None:
            continue
        for record in store.list_records(type="procedural"):
            if record.id in seen or not is_eligible(record):
                # Every staged skill (new capture, pending replacement or
                # quarantine) is review-gated, not just staged replacements.
                continue
            seen.add(record.id)
            fp = _fingerprint_match(record.trigger or {}, context)
            if fp:
                fingerprint.append((fp, record))
                continue
            score = _keyword_score(query_tokens, record)
            if score > 0:
                keyword.append((score, record))
    fingerprint.sort(key=_rank_key)
    keyword.sort(key=_rank_key)
    ordered: list[MemoryRecord] = []
    emitted: set[str] = set()
    for _, record in fingerprint + keyword:
        if record.id not in emitted:
            emitted.add(record.id)
            ordered.append(record)
    return ordered[: max(0, limit)]


def _resolve_skill(store: ScopeStore, skill_id_or_name: str) -> MemoryRecord | None:
    key = str(skill_id_or_name).strip()
    if not key:
        return None
    record = store.get_record(key)
    if record is not None and record.type == "procedural":
        if record.status == "archived" and record.superseded_by:
            successor = store.get_record(record.superseded_by)
            if successor is not None and successor.type == "procedural":
                return successor
        return record
    slug = _slugify(key)
    candidates = sorted(
        store.list_records(type="procedural"),
        key=lambda r: (
            r.status == "staged" and r.supersedes is not None,
            r.superseded_by is not None,
            -int(r.version or 1),
        ),
    )
    for candidate in candidates:
        if candidate.id == key:
            return candidate
        if _slugify(candidate.summary) == slug:
            return candidate
        # Skills are indexed with a `skill:<slug>` entity so they stay
        # resolvable by name even when the record summary is a human title.
        if any(str(entity).lower() == f"skill:{slug}" for entity in (candidate.entities or [])):
            return candidate
        trigger_name = (candidate.trigger or {}).get("name")
        if trigger_name and _slugify(str(trigger_name)) == slug:
            return candidate
    return None


def _skill_slug(record: MemoryRecord) -> str:
    """Canonical slug for a skill record: its ``skill:<slug>`` entity, or the slugified summary."""
    for entity in record.entities or []:
        text = str(entity).strip().lower()
        if text.startswith("skill:"):
            return _slugify(text[len("skill:") :]) or "skill"
    return _slugify(record.summary)


def _skill_md_candidates(store: ScopeStore, record: MemoryRecord) -> list[Path]:
    """All on-disk SKILL.md paths that may hold this skill (existing files only)."""
    scope_dir = Path(store.scope_dir)
    if record.rel_path:
        explicit = scope_dir / record.rel_path
        if explicit.is_file() and explicit.name == "SKILL.md":
            return [explicit]
    slug = _skill_slug(record)
    rels = [_skill_rel_path(slug, staged=False), _skill_rel_path(slug, staged=True)]
    paths: list[Path] = []
    for rel in rels:
        path = scope_dir / rel
        if path.is_file() and path.name == "SKILL.md" and path not in paths:
            paths.append(path)
    if not paths:
        for path in (scope_dir / "memories").rglob("SKILL.md"):
            if slug in path.parent.name and path not in paths:
                paths.append(path)
    return paths


def _skill_script_texts(store: ScopeStore, record: MemoryRecord) -> dict[str, str]:
    """Read every sibling ``check.sh`` for ``record`` so it can be scanned.

    Skill scripts are part of the security-relevant payload: an evolved skill
    keeps the parent's check script, so a suspicious script must block
    activation rather than being silently preserved.
    """
    scripts: dict[str, str] = {}
    scope_dir = Path(store.scope_dir)
    for skill_md in _skill_md_candidates(store, record):
        script = skill_md.parent / "check.sh"
        if not script.is_file():
            continue
        try:
            rel = script.relative_to(scope_dir).as_posix()
            scripts[rel] = script.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return scripts


def _pick_script_text(scripts: dict[str, str], preferred_identity: str) -> str | None:
    """Choose the sibling script content to preserve, redacted for persistence."""
    if not scripts:
        return None
    text = scripts.get(preferred_identity)
    if text is None:
        text = next(iter(scripts.values()))
    if not text:
        return None
    return redact_secrets(text)


def _build_evolved_body(
    parent_body: str,
    pitfall_note: str | None = None,
    updated_steps: str | None = None,
) -> tuple[str, str]:
    raw_steps = (
        updated_steps.strip()
        if (updated_steps and updated_steps.strip())
        else (parent_body or "").strip()
    )
    evolved_body = redact_secrets(raw_steps)
    clean_pitfall = (
        redact_secrets(pitfall_note.strip()) if (pitfall_note and pitfall_note.strip()) else ""
    )
    if clean_pitfall and clean_pitfall not in evolved_body:
        if "## Pitfalls & Edge Cases" in evolved_body:
            evolved_body = f"{evolved_body.rstrip()}\n- {clean_pitfall}"
        elif evolved_body:
            evolved_body = f"{evolved_body}\n\n## Pitfalls & Edge Cases\n- {clean_pitfall}"
        else:
            evolved_body = f"## Pitfalls & Edge Cases\n- {clean_pitfall}"
    return evolved_body, clean_pitfall


def evolve_skill(
    store: ScopeStore,
    skill_id_or_name: str,
    pitfall_note: str | None = None,
    updated_steps: str | None = None,
    trigger_updates: dict[str, Any] | None = None,
    session_id: str = "skill-evolve",
    agent: str = "agent-memory",
    auto_approve: bool = False,
    trust: TrustLevel = "verified_agent",
) -> MemoryRecord | None:
    """Create a versioned self-healing patch (`v+1`) for an existing procedural skill.

    By default (`auto_approve=False`), the evolved skill is staged under
    `memories/staging/skills/<slug>-v<new_version>/SKILL.md` with
    `status="staged"` and `supersedes=parent.id`. When `auto_approve=True`,
    the parent record is archived (`superseded_by=evolved.id`) and the new
    version is promoted directly to `memories/skills/<slug>/SKILL.md` with
    `status="verified"`.

    The evolved body, merged trigger, pitfall note, and any preserved sibling
    ``check.sh`` are scanned before activation. Scanner-positive content is
    always staged with findings: ``auto_approve`` is ignored and the good
    parent is left active and unmodified.
    """
    parent = _resolve_skill(store, skill_id_or_name)
    if parent is None:
        return None

    evolved_body, clean_pitfall = _build_evolved_body(
        parent.body, pitfall_note=pitfall_note, updated_steps=updated_steps
    )
    merged_trigger: dict[str, Any] = {**(parent.trigger or {}), **(trigger_updates or {})}
    new_version = int(parent.version or 1) + 1
    base_slug = _skill_slug(parent)
    entities = list(dict.fromkeys([*(parent.entities or []), f"skill:{base_slug}"]))
    provenance_entry: dict[str, Any] = {
        "evolved_from": parent.id,
        "parent_version": parent.version,
        "pitfall_note": clean_pitfall,
        "evolved_at": utc_now_iso(),
    }
    extra_provenance = [*(parent.extra_provenance or []), provenance_entry]
    scope_dir = Path(store.scope_dir)
    scripts = _skill_script_texts(store, parent)
    preview = MemoryRecord(
        id=generate_memory_id(),
        type="procedural",
        summary=parent.summary,
        body=evolved_body,
        level=parent.level,
        status="staged",
        scope=_store_scope(store),  # type: ignore[arg-type]
        entities=entities,
        source=MemorySource(
            agent=agent,
            session_id=session_id,
            turn=0,
            confidence="agent-inferred",
            trust=trust,
        ),
        supersedes=parent.id,
        version=new_version,
        trigger=merged_trigger,
        extra_provenance=extra_provenance,
    )
    preview_findings = scan_record(preview, scripts=scripts)
    approve = auto_approve and not preview_findings

    if approve:
        evolved = MemoryRecord(
            id=generate_memory_id(),
            type="procedural",
            summary=parent.summary,
            body=evolved_body,
            level=parent.level,
            status="verified",
            scope=_store_scope(store),  # type: ignore[arg-type]
            entities=entities,
            source=MemorySource(
                agent=agent,
                session_id=session_id,
                turn=0,
                confidence="verified",
                trust=trust,
            ),
            supersedes=parent.id,
            version=new_version,
            trigger=merged_trigger,
            success_rate=parent.success_rate if parent.success_rate is not None else 1.0,
            extra_provenance=extra_provenance,
        )
        store.archive_record(parent.id, superseded_by=evolved.id)
        rel_path = _skill_rel_path(base_slug, staged=False)
        script_text = _pick_script_text(scripts, script_identity_for_rel(rel_path))
        if script_text is not None:
            set_script_snapshot(
                evolved,
                [script_descriptor(script_identity_for_rel(rel_path), script_text)],
            )
        evolved = store.upsert_record(evolved)
        skill_md = scope_dir / rel_path
        _write_atomic(skill_md, _render_skill_md(evolved, parent.summary))
        evolved.rel_path = rel_path
        store._replace_db_row(evolved)
        store._replace_fts_row(evolved)
        store._replace_file_index_row(evolved, skill_md)
        if script_text is not None:
            write_skill_script(store, rel_path, script_text)
        return evolved

    default_rel = _skill_rel_path(base_slug, staged=True)
    default_abs = scope_dir / default_rel
    prior_default_text: str | None = None
    if default_abs.is_file():
        try:
            prior_default_text = default_abs.read_text(encoding="utf-8")
        except OSError:
            prior_default_text = None
    prior_owner_id: str | None = None
    owner_row = store.conn.execute(
        "SELECT memory_id FROM file_index WHERE rel_path = ?", (default_rel,)
    ).fetchone()
    if owner_row is not None:
        prior_owner_id = str(owner_row[0])

    versioned_slug = f"{base_slug}-v{new_version}"
    rel_path = _skill_rel_path(versioned_slug, staged=True)
    evolved_id = generate_memory_id()
    existing_staged_row = store.conn.execute(
        "SELECT id FROM memories WHERE rel_path = ? AND status = 'staged'",
        (rel_path,),
    ).fetchone()
    if existing_staged_row is not None:
        prior_staged = store.get_record(str(existing_staged_row[0]))
        if prior_staged is not None:
            evolved_id = prior_staged.id
            evolved_body, _ = _build_evolved_body(
                prior_staged.body, pitfall_note=pitfall_note, updated_steps=updated_steps
            )
            merged_trigger = {
                **(prior_staged.trigger or {}),
                **merged_trigger,
                **(trigger_updates or {}),
            }
            existing_prov = list(prior_staged.extra_provenance or [])
            already_recorded = any(
                isinstance(p, dict)
                and p.get("evolved_from") == provenance_entry["evolved_from"]
                and p.get("parent_version") == provenance_entry["parent_version"]
                and p.get("pitfall_note") == provenance_entry["pitfall_note"]
                for p in existing_prov
            )
            extra_provenance = (
                existing_prov if already_recorded else [*existing_prov, provenance_entry]
            )

    evolved = MemoryRecord(
        id=evolved_id,
        type="procedural",
        summary=parent.summary,
        body=evolved_body,
        level=parent.level,
        status="staged",
        scope=_store_scope(store),  # type: ignore[arg-type]
        entities=entities,
        source=MemorySource(
            agent=agent,
            session_id=session_id,
            turn=0,
            confidence="agent-inferred",
            trust=trust,
        ),
        supersedes=parent.id,
        version=new_version,
        trigger=merged_trigger,
        success_rate=parent.success_rate if parent.success_rate is not None else 1.0,
        extra_provenance=extra_provenance,
    )
    findings = scan_record(evolved, scripts=scripts)
    if findings:
        apply_quarantine(evolved, findings)
    script_text = _pick_script_text(scripts, script_identity_for_rel(rel_path))
    if script_text is not None:
        set_script_snapshot(
            evolved,
            [script_descriptor(script_identity_for_rel(rel_path), script_text)],
        )
    evolved = store.upsert_record(evolved)
    skill_md = scope_dir / rel_path
    _write_atomic(skill_md, _render_skill_md(evolved, parent.summary))
    evolved.rel_path = rel_path
    store._replace_db_row(evolved)
    store._replace_fts_row(evolved)
    store._replace_file_index_row(evolved, skill_md)
    if script_text is not None:
        write_skill_script(store, rel_path, script_text)

    if default_rel != rel_path:
        if prior_default_text is not None:
            _write_atomic(default_abs, prior_default_text)
            if prior_owner_id and prior_owner_id != evolved.id:
                owner_rec = store.get_record(prior_owner_id)
                if owner_rec is not None:
                    store._replace_file_index_row(owner_rec, default_abs)
        elif default_abs.is_file():
            try:
                default_abs.unlink()
            except OSError:
                pass
    return evolved


def record_skill_outcome(
    store: ScopeStore,
    skill_id_or_name: str,
    succeeded: bool,
    pitfall_note: str | None = None,
    updated_steps: str | None = None,
    session_id: str = "skill-outcome",
) -> MemoryRecord | None:
    """Record the outcome of applying a skill and optionally stage a self-healing patch.

    ``success_rate`` is updated with an exponential moving average
    (``EMA_ALPHA``) and ``recall_count`` is bumped; every on-disk SKILL.md for
    the skill is rewritten so the frontmatter success rate stays in sync.
    When ``(not succeeded and pitfall_note)`` or ``updated_steps`` is provided,
    automatically calls :func:`evolve_skill` to stage a ``v+1`` skill patch and
    records ``{"staged_patch_id": patch.id, "patch_version": patch.version}``
    in ``record.extra_provenance``.
    Returns the updated record, or None when the skill is unknown.
    """
    record = _resolve_skill(store, skill_id_or_name)
    if record is None:
        return None
    previous = record.success_rate if record.success_rate is not None else 1.0
    target = 1.0 if succeeded else 0.0
    record.success_rate = round(min(1.0, max(0.0, previous + EMA_ALPHA * (target - previous))), 4)
    record.recall_count += 1
    record.last_recalled_at = utc_now_iso()
    record = store.upsert_record(record)

    has_pitfall = bool(pitfall_note and pitfall_note.strip())
    has_steps = bool(updated_steps and updated_steps.strip())
    if (not succeeded and has_pitfall) or has_steps:
        patch = evolve_skill(
            store,
            record.id,
            pitfall_note=pitfall_note,
            updated_steps=updated_steps,
            session_id=session_id,
        )
        if patch is not None:
            record.extra_provenance = [
                *(record.extra_provenance or []),
                {"staged_patch_id": patch.id, "patch_version": patch.version},
            ]
            record = store.upsert_record(record)

    scope_dir = Path(store.scope_dir)
    allowed_rels = {rel for rel in (record.rel_path, store.target_rel_path(record)) if rel}
    for skill_md in _skill_md_candidates(store, record):
        try:
            rel = skill_md.relative_to(scope_dir).as_posix()
        except ValueError:
            continue
        if rel not in allowed_rels:
            # A quarantined or staged patch must never rewrite the active
            # skill artifact just because it shares the skill slug.
            continue
        _write_atomic(skill_md, _render_skill_md(record, record.summary))
        if record.rel_path and skill_md == scope_dir / record.rel_path:
            store._replace_file_index_row(record, skill_md)
    return record


def _turn_exit_code(turn: dict[str, Any]) -> int | None:
    for key in ("exit_code", "returncode", "status_code"):
        val = turn.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, int):
            return val
        if isinstance(val, str) and val.strip().lstrip("-").isdigit():
            return int(val.strip())
    for call in turn.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        for key in ("exit_code", "returncode", "status_code"):
            val = call.get(key)
            if isinstance(val, bool):
                continue
            if isinstance(val, int):
                return val
            if isinstance(val, str) and val.strip().lstrip("-").isdigit():
                return int(val.strip())
    return None


def _turn_strings(turn: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    for key in (
        "command",
        "cmd",
        "content",
        "text",
        "observation",
        "output",
        "error",
        "error_class",
    ):
        val = turn.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    parts.append(item.strip())
                elif isinstance(item, dict):
                    for subkey in ("text", "content", "command", "output", "observation", "error"):
                        subval = item.get(subkey)
                        if isinstance(subval, str) and subval.strip():
                            parts.append(subval.strip())
    for call in turn.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        for key in (
            "tool",
            "name",
            "command",
            "cmd",
            "observation",
            "output",
            "result",
            "content",
            "error",
            "error_class",
        ):
            val = call.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
    return parts


def _turn_context(turn: dict[str, Any]) -> dict[str, Any]:
    raw_ctx = turn.get("context")
    ctx: dict[str, Any] = dict(raw_ctx) if isinstance(raw_ctx, dict) else {}
    for key in ("tool", "error_class", "error", "os", "path", "file", "path_glob"):
        val = turn.get(key)
        if isinstance(val, str) and val.strip() and key not in ctx:
            ctx[key] = val.strip()
    for call in turn.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        tool_name = call.get("tool") or call.get("name")
        if isinstance(tool_name, str) and tool_name.strip() and "tool" not in ctx:
            ctx["tool"] = tool_name.strip()
        for key in ("error_class", "error", "os", "path", "file", "path_glob"):
            val = call.get(key)
            if isinstance(val, str) and val.strip() and key not in ctx:
                ctx[key] = val.strip()
    joined = " ".join(_turn_strings(turn))
    if joined and "error" not in ctx:
        ctx["error"] = joined
    return ctx


def _is_failed_turn(turn: dict[str, Any]) -> bool:
    for key in ("succeeded", "success", "ok"):
        if turn.get(key) is False:
            return True
        if turn.get(key) is True:
            return False
    for call in turn.get("tool_calls") or []:
        if isinstance(call, dict):
            for key in ("succeeded", "success", "ok"):
                if call.get(key) is False:
                    return True
    exit_code = _turn_exit_code(turn)
    if exit_code is not None:
        return exit_code != 0
    for key in ("error", "error_class"):
        val = turn.get(key)
        if isinstance(val, str) and val.strip():
            return True
    for call in turn.get("tool_calls") or []:
        if isinstance(call, dict):
            for key in ("error", "error_class"):
                val = call.get(key)
                if isinstance(val, str) and val.strip():
                    return True
    joined = "\n".join(_turn_strings(turn))
    return bool(_FAILURE_TEXT_RE.search(joined))


def _is_explicit_success_turn(turn: dict[str, Any]) -> bool:
    for key in ("succeeded", "success", "ok"):
        if turn.get(key) is True:
            return True
    for call in turn.get("tool_calls") or []:
        if isinstance(call, dict):
            for key in ("succeeded", "success", "ok"):
                if call.get(key) is True:
                    return True
    exit_code = _turn_exit_code(turn)
    return exit_code == 0


def _extract_recovery_note(recovery_turns: list[dict[str, Any]]) -> str:
    commands: list[str] = []
    observations: list[str] = []
    for turn in recovery_turns:
        for key in ("command", "cmd"):
            val = turn.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in commands:
                commands.append(val.strip())
        for call in turn.get("tool_calls") or []:
            if isinstance(call, dict):
                for key in ("command", "cmd"):
                    val = call.get(key)
                    if isinstance(val, str) and val.strip() and val.strip() not in commands:
                        commands.append(val.strip())
        for key in ("observation", "output", "content", "text"):
            val = turn.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in observations:
                observations.append(val.strip())
        for call in turn.get("tool_calls") or []:
            if isinstance(call, dict):
                for key in ("observation", "output", "result", "content"):
                    val = call.get(key)
                    if isinstance(val, str) and val.strip() and val.strip() not in observations:
                        observations.append(val.strip())
    cmd_part = "; ".join(commands)
    obs_part = "; ".join(obs for obs in observations if obs not in commands)
    if cmd_part and obs_part:
        return f"{cmd_part}: {obs_part}"
    return cmd_part or obs_part


def auto_evolve_skills_from_turns(
    store: ScopeStore,
    turns: list[dict[str, Any]],
    session_id: str = "default",
) -> list[MemoryRecord]:
    """Scan session transcript ``turns`` for failure -> retry -> success sequences and stage skill patches.

    When an existing procedural skill in ``store`` matches a failed turn
    (``exit_code != 0`` or error text) followed by a recovery turn in the same
    session, calls :func:`evolve_skill` with the recovery turn's
    command/observation as ``pitfall_note``, staging a ``v+1`` skill patch.
    Returns the list of newly staged patch :class:`MemoryRecord` objects.
    """
    staged_patches: list[MemoryRecord] = []
    evolved_skill_ids: set[str] = set()
    clean_turns = [t for t in (turns or []) if isinstance(t, dict)]
    n = len(clean_turns)
    i = 0

    while i < n:
        fail_turn = clean_turns[i]
        if not _is_failed_turn(fail_turn):
            i += 1
            continue

        recovery_turns: list[dict[str, Any]] = []
        next_index = i + 1
        for j in range(i + 1, min(n, i + 4)):
            cand = clean_turns[j]
            if _is_failed_turn(cand):
                continue
            recovery_turns.append(cand)
            next_index = j + 1
            if _is_explicit_success_turn(cand):
                break
            if j + 1 < min(n, i + 4) and not _is_failed_turn(clean_turns[j + 1]):
                if _is_explicit_success_turn(clean_turns[j + 1]):
                    recovery_turns.append(clean_turns[j + 1])
                    next_index = j + 2
            break

        if not recovery_turns:
            i += 1
            continue

        pitfall_note = _extract_recovery_note(recovery_turns)
        if not pitfall_note:
            i = next_index
            continue

        fail_query = " ".join(_turn_strings(fail_turn))
        fail_ctx = _turn_context(fail_turn)
        matched = match_skills(fail_query, [store], context=fail_ctx, limit=1)
        if not matched:
            rec_query = " ".join(s for t in recovery_turns for s in _turn_strings(t))
            merged_ctx: dict[str, Any] = {}
            for t in recovery_turns:
                merged_ctx.update(_turn_context(t))
            merged_ctx.update(fail_ctx)
            matched = match_skills(
                f"{fail_query} {rec_query}".strip(), [store], context=merged_ctx, limit=1
            )

        if matched:
            target_skill = matched[0]
            if target_skill.id not in evolved_skill_ids:
                patch = evolve_skill(
                    store,
                    target_skill.id,
                    pitfall_note=pitfall_note,
                    session_id=session_id,
                    agent="skill-recovery",
                    trust="transcript",
                )
                if patch is not None:
                    staged_patches.append(patch)
                    evolved_skill_ids.add(target_skill.id)

        i = next_index

    return staged_patches
