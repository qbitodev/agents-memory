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
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .models import (
    ConfidenceType,
    MemoryRecord,
    MemorySource,
    MemoryStatus,
    generate_memory_id,
    utc_now_iso,
)

if TYPE_CHECKING:
    from .store import ScopeStore

FINGERPRINT_KEYS = ("tool", "error_class", "os", "path_glob")
EMA_ALPHA = 0.3

_WORD_RE = re.compile(r"[a-z0-9]+")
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


def _slugify(name: str) -> str:
    """Canonical skill slug: lowercase, non-alphanumeric runs collapsed to dashes."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).strip().lower()).strip("-")
    return slug or "skill"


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
    if " " not in candidate and candidate == _slugify(candidate):
        # Pure slug name: use it only when no better title exists or when the
        # slug clearly is the title hyphenated ("use-pnpm" vs "Always use pnpm"
        # differs, but "fix-docker-port-conflict" vs the numbered steps is not).
        if not body_first:
            return candidate
        if _slugify(body_first) == candidate:
            return candidate
        if candidate.endswith("-agen") or len(candidate) < 12:
            # Truncated slug ("...-agen") or short slug: prefer the body title.
            return body_first
        return candidate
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
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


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
    frontmatter.update(record.to_frontmatter_dict())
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
) -> MemoryRecord:
    """Create a procedural skill, index it in ``store``, and return its record.

    The record id is a standard ``mem_*`` id (or ``record_id`` when a caller
    passes one), while the markdown still lands at ``memories/skills/<slug>/SKILL.md``
    (or ``memories/staging/skills/<slug>/SKILL.md`` when the skill is
    agent-inferred and not yet verified). ``record.summary`` carries the clean
    human-readable title rather than the slug.
    """
    slug = _slugify(name)
    title = _human_title(name, steps_markdown)
    staged = (not verified) and (confidence == "agent-inferred")
    status: MemoryStatus = "staged" if staged else "verified"
    record = MemoryRecord(
        id=record_id if (record_id and str(record_id).startswith("mem_")) else generate_memory_id(),
        type="procedural",
        summary=title,
        body=str(steps_markdown).strip(),
        status=status,
        scope=_store_scope(store),  # type: ignore[arg-type]
        entities=[f"skill:{slug}"],
        source=MemorySource(agent=agent, session_id=session_id, turn=0, confidence=confidence),
        trigger=dict(trigger or {}),
        success_rate=1.0,
        version=1,
    )
    record = store.upsert_record(record)
    rel_path = _skill_rel_path(slug, staged)
    skill_md = Path(store.scope_dir) / rel_path
    _write_atomic(skill_md, _render_skill_md(record, name))
    record.rel_path = rel_path
    if check_script:
        check_sh = skill_md.parent / "check.sh"
        _write_atomic(check_sh, str(check_script))
        os.chmod(check_sh, 0o755)
    return record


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
            if record.id in seen or record.superseded_by is not None:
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
        return record
    slug = _slugify(key)
    for candidate in store.list_records(type="procedural"):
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
    slug = _skill_slug(record)
    rels = [_skill_rel_path(slug, staged=False), _skill_rel_path(slug, staged=True)]
    if record.rel_path:
        rels.insert(0, record.rel_path)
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


def record_skill_outcome(
    store: ScopeStore,
    skill_id_or_name: str,
    succeeded: bool,
) -> MemoryRecord | None:
    """Record the outcome of applying a skill.

    ``success_rate`` is updated with an exponential moving average
    (``EMA_ALPHA``) and ``recall_count`` is bumped; every on-disk SKILL.md for
    the skill is rewritten so the frontmatter success rate stays in sync.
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
    for skill_md in _skill_md_candidates(store, record):
        _write_atomic(skill_md, _render_skill_md(record, record.summary))
    return record
