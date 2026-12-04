"""Read-only canonical/SQLite diagnostics and conservative derived repair.

``memory doctor [--fix]`` answers one question about a single vault: what is
actually wrong, and which part of that can be rebuilt without touching
meaningful content? It never constructs :class:`MemoryEngine` (which creates
both scopes, their layouts and their databases), never synchronizes an index
before looking, and never falls back from an explicit project scope to the
global one.

Diagnosis reads canonical Markdown with the strict parser in
:mod:`agent_memory.canonical_files` and opens an existing SQLite index in
read-only URI mode. It reports six fixed categories:

``links`` / ``anchors`` / ``duplicates`` / ``queue`` / ``core`` / ``drift``.

Each finding has a stable code, severity and subject. Categories are scored
0-100 with documented penalties (error 60, warning 20, info 0; an unavailable
check scores 0), and the overall 0-100 score is the half-up rounded mean of the
six category scores. Repeated unchanged inputs therefore produce identical
findings and scores.

``--fix`` rebuilds only repairable derived state (the index, vectors and graph
edges) through :meth:`ScopeStore.rebuild_derived_state`. It does not delete,
approve, merge, truncate or rewrite canonical memory, core, configuration or
another scope. Remaining findings and rebuild errors stay explicit.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from agent_memory.canonical_files import CanonicalFile, iter_canonical_paths, parse_canonical_file
from agent_memory.categories import category_key, category_paths, normalize_categories
from agent_memory.config import MemoryConfig, load_config
from agent_memory.core_ownership import CORE_BULLET_MAX_LINES, core_content_lines
from agent_memory.eligibility import is_eligible
from agent_memory.embedding_preparation import coerce_vector, document_fingerprint
from agent_memory.embeddings import EmbeddingProvider, get_embedding_provider
from agent_memory.memory_links import authored_edges
from agent_memory.models import MemoryRecord
from agent_memory.redaction import redact_secrets
from agent_memory.retrieval import estimate_tokens

CATEGORY_ORDER: tuple[str, ...] = ("links", "anchors", "duplicates", "queue", "core", "drift")
SEVERITY_PENALTY: dict[str, int] = {"error": 60, "warning": 20, "info": 0}
UNAVAILABLE_CATEGORY_SCORE = 0
MAX_FINDINGS_PER_CATEGORY = 100
SCORE_POLICY = "six-category-v1"
_READONLY_TIMEOUT = 5.0
_REQUIRED_TABLES = frozenset(
    {
        "memories",
        "file_index",
        "memories_fts",
        "vector_embeddings",
        "memory_links",
        "memory_link_state",
    }
)


class DoctorError(Exception):
    """A doctor command failed before diagnosis could run."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail

    def as_result(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "detail": self.detail}


@dataclass(frozen=True)
class Finding:
    """One deterministic diagnostic result."""

    category: str
    code: str
    severity: str
    subject: str
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "code": self.code,
            "severity": self.severity,
            "subject": self.subject,
            "detail": self.detail,
        }

    def sort_key(self) -> tuple[int, str, str, str]:
        return (
            CATEGORY_ORDER.index(self.category),
            self.code,
            self.subject,
            self.detail or "",
        )


@dataclass(frozen=True)
class _ScopeContext:
    scope: str
    scope_dir: Path
    config: MemoryConfig


# ---------------------------------------------------------------------------
# Scope resolution and report assembly
# ---------------------------------------------------------------------------


def _resolve_scope(
    *,
    scope: str,
    cwd: Path | str | None,
    global_dir: Path | str | None,
    project_dir: Path | str | None,
    config: MemoryConfig | None,
) -> _ScopeContext:
    if scope not in ("project", "global"):
        raise DoctorError("invalid_scope", f"unsupported scope: {scope}")
    if config is not None:
        cfg = config
    else:
        try:
            cfg = load_config(cwd=cwd, global_dir=global_dir, project_dir=project_dir)
        except Exception as exc:
            raise DoctorError(
                "config_invalid",
                f"configuration could not be loaded ({type(exc).__name__})",
            ) from exc
    if scope == "project":
        if cfg.project_dir is None or not Path(cfg.project_dir).is_dir():
            raise DoctorError(
                "project_scope_unavailable",
                "no project vault exists; doctor never initializes one",
            )
        scope_dir = Path(cfg.project_dir)
    else:
        scope_dir = Path(cfg.global_dir)
        if not scope_dir.is_dir():
            raise DoctorError("scope_not_found", "global vault does not exist")
    return _ScopeContext(scope=scope, scope_dir=scope_dir.resolve(), config=cfg)


def _evaluate_category(
    name: str,
    findings: list[Finding],
    unavailable: str | None,
) -> dict[str, Any]:
    ordered = sorted(findings, key=Finding.sort_key)
    if unavailable is not None:
        status = "unavailable"
        score = UNAVAILABLE_CATEGORY_SCORE
    else:
        penalty = min(100, sum(SEVERITY_PENALTY[finding.severity] for finding in ordered))
        score = max(0, 100 - penalty)
        if any(finding.severity == "error" for finding in ordered):
            status = "error"
        elif any(finding.severity == "warning" for finding in ordered):
            status = "warning"
        else:
            status = "ok"
    shown = ordered[:MAX_FINDINGS_PER_CATEGORY]
    return {
        "name": name,
        "status": status,
        "score": score,
        "finding_count": len(ordered),
        "truncated": len(ordered) > len(shown),
        "codes": sorted({finding.code for finding in ordered}),
        "unavailable": unavailable,
        "findings": [finding.to_dict() for finding in shown],
    }


def _diagnose(
    ctx: _ScopeContext, provider: EmbeddingProvider
) -> tuple[dict[str, Any], list[Finding]]:
    """Return the bounded report and every finding behind it, in sort order."""
    files, malformed = _load_canonical_files(ctx.scope_dir)
    records = [item.record for item in files if item.record is not None]

    link_findings = _check_links(records)
    anchor_findings = _check_anchors(ctx.scope_dir, records)
    duplicate_findings = _check_duplicates(records)
    queue_findings = _check_queue(records)
    core_findings, core_unavailable = _check_core(ctx.scope_dir, ctx.config)
    drift_findings, drift_unavailable = _check_drift(ctx.scope_dir, files, malformed, provider)

    checks: dict[str, tuple[list[Finding], str | None]] = {
        "links": (link_findings, None),
        "anchors": (anchor_findings, None),
        "duplicates": (duplicate_findings, None),
        "queue": (queue_findings, None),
        "core": (core_findings, core_unavailable),
        "drift": (drift_findings, drift_unavailable),
    }
    categories = [
        _evaluate_category(name, checks[name][0], checks[name][1]) for name in CATEGORY_ORDER
    ]
    all_findings = sorted(
        (finding for name in CATEGORY_ORDER for finding in checks[name][0]),
        key=Finding.sort_key,
    )
    counts = {
        severity: sum(1 for finding in all_findings if finding.severity == severity)
        for severity in ("error", "warning", "info")
    }
    total = sum(int(category["score"]) for category in categories)
    score = (total + 3) // 6
    if any(category["status"] == "unavailable" for category in categories):
        health = "unavailable"
    elif counts["error"]:
        health = "error"
    elif counts["warning"]:
        health = "warning"
    else:
        health = "ok"

    space = provider.embedding_space()
    report = {
        "ok": True,
        "scope": ctx.scope,
        "scope_dir": str(ctx.scope_dir),
        "score": score,
        "health": health,
        "categories": categories,
        "findings": [
            finding.to_dict()
            for category in categories
            for finding in _bounded_findings(checks[str(category["name"])][0])
        ],
        "finding_count": len(all_findings),
        "truncated": any(bool(category["truncated"]) for category in categories),
        "counts": counts,
        "malformed_files": [{"path": item.rel_path, "reason": item.problem} for item in malformed],
        "indexed_record_ids": sorted({record.id for record in records}),
        "effective_embedding_space": space.to_dict() if space is not None else None,
        "scoring": {
            "policy": SCORE_POLICY,
            "categories": list(CATEGORY_ORDER),
            "severity_penalties": dict(SEVERITY_PENALTY),
            "unavailable_category_score": UNAVAILABLE_CATEGORY_SCORE,
            "overall": "round half up of the mean of the six category scores",
        },
    }
    return report, all_findings


def _bounded_findings(findings: list[Finding]) -> list[Finding]:
    return sorted(findings, key=Finding.sort_key)[:MAX_FINDINGS_PER_CATEGORY]


def _load_canonical_files(scope_dir: Path) -> tuple[list[CanonicalFile], list[CanonicalFile]]:
    valid: list[CanonicalFile] = []
    malformed: list[CanonicalFile] = []
    for path, rel_path in iter_canonical_paths(scope_dir):
        parsed = parse_canonical_file(path, rel_path)
        if parsed.valid:
            valid.append(parsed)
        else:
            malformed.append(parsed)
    valid.sort(key=lambda item: item.rel_path)
    malformed.sort(key=lambda item: item.rel_path)
    return valid, malformed


# ---------------------------------------------------------------------------
# Canonical checks
# ---------------------------------------------------------------------------


def _link_detail(relations: set[str], vias: set[str]) -> str:
    return f"relation={','.join(sorted(relations))};via={','.join(sorted(vias))}"


def _check_links(records: list[MemoryRecord]) -> list[Finding]:
    """Report each unresolved authored target once per source record.

    One reference can be expressed by several edges: a ``supersedes`` target
    yields both the ``supersedes`` and the ``invalidates`` temporal edge, and a
    wikilink can repeat a frontmatter target. Those are distinct graph rows but
    a single diagnostic problem, so relations and ``via`` markers are folded
    into one finding per ``(source, target, code)`` triple instead of one
    finding per edge.
    """
    known_ids = {record.id for record in records}
    grouped: dict[tuple[str, str, str], tuple[set[str], set[str]]] = {}
    for record in sorted(records, key=lambda item: (item.rel_path or "", item.id)):
        correction_targets = {
            str(value).strip()
            for value in (record.supersedes, record.superseded_by)
            if value is not None and str(value).strip()
        }
        for edge in authored_edges(record, known_ids):
            if edge.target_id in known_ids:
                continue
            code = (
                "links.broken_correction"
                if edge.target_id in correction_targets
                else "links.broken_explicit"
            )
            relations, vias = grouped.setdefault((code, record.id, edge.target_id), (set(), set()))
            relations.add(edge.relation)
            vias.add(edge.via)
    findings: list[Finding] = []
    for (code, source_id, target_id), (relations, vias) in sorted(grouped.items()):
        findings.append(
            Finding(
                category="links",
                code=code,
                severity="error" if code == "links.broken_correction" else "warning",
                subject=f"{source_id}->{target_id}",
                detail=_link_detail(relations, vias),
            )
        )
    return findings


def _resolve_transcript_path(
    scope_dir: Path,
    session_id: str,
    transcript_path: str | None,
) -> Path | None:
    candidates: list[Path] = []
    if transcript_path:
        raw = Path(str(transcript_path))
        candidates.append(raw if raw.is_absolute() else scope_dir / raw)
    if session_id:
        candidates.append(scope_dir / "transcripts" / f"{session_id}.jsonl")
        candidates.append(scope_dir / "transcripts" / "archive" / f"{session_id}.jsonl")
    for path in candidates:
        if path.is_file():
            return path
    return None


def _read_transcript_max_turn(path: str) -> int | None:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    max_turn: int | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and isinstance(item.get("turn"), (int, float)):
            turn = int(item["turn"])
            max_turn = turn if max_turn is None else max(max_turn, turn)
    return max_turn if max_turn is not None else 0


def _check_anchors(scope_dir: Path, records: list[MemoryRecord]) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[tuple[str, str, str]] = set()
    read_max_turn = cache(_read_transcript_max_turn)
    for record in sorted(records, key=lambda item: (item.rel_path or "", item.id)):
        anchors: list[tuple[str, str, str | None]] = []
        source = record.source
        if source.transcript_anchor:
            anchors.append(
                (
                    str(source.session_id or ""),
                    str(source.transcript_anchor),
                    source.transcript_path,
                )
            )
        for provenance in record.extra_provenance or []:
            if not isinstance(provenance, dict):
                continue
            anchor = provenance.get("transcript_anchor")
            if not anchor:
                continue
            anchors.append(
                (
                    str(provenance.get("session_id") or source.session_id or ""),
                    str(anchor),
                    provenance.get("transcript_path"),
                )
            )
        for session_id, anchor, transcript_path in anchors:
            key = (record.id, session_id, anchor)
            if key in seen:
                continue
            seen.add(key)
            path = _resolve_transcript_path(scope_dir, session_id, transcript_path)
            max_turn = read_max_turn(str(path)) if path is not None else None
            if max_turn is None:
                code = "anchors.source_missing" if path is None else "anchors.source_unreadable"
                findings.append(
                    Finding("anchors", code, "warning", record.id, f"session={session_id}")
                )
                continue
            numbers = [int(value) for value in re.findall(r"\d+", anchor)]
            if not numbers:
                findings.append(
                    Finding(
                        "anchors",
                        "anchors.anchor_malformed",
                        "warning",
                        record.id,
                        f"session={session_id}",
                    )
                )
                continue
            if max(numbers) > max_turn:
                findings.append(
                    Finding(
                        "anchors",
                        "anchors.range_exceeds_source",
                        "warning",
                        record.id,
                        f"max_turn={max_turn}",
                    )
                )
    return findings


def _content_digest(record: MemoryRecord) -> str:
    normalized = re.sub(r"\s+", " ", redact_secrets(record.content).lower()).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _is_l3_clone_group(group: list[MemoryRecord]) -> bool:
    for source in group:
        others = [record for record in group if record.id != source.id]
        if others and all(
            record.level == "L3" and str(record.supersedes or "") == source.id for record in others
        ):
            return True
    return False


def _check_duplicates(records: list[MemoryRecord]) -> list[Finding]:
    findings: list[Finding] = []
    by_id: dict[str, list[MemoryRecord]] = defaultdict(list)
    for record in sorted(records, key=lambda item: (item.rel_path or "", item.id)):
        by_id[record.id].append(record)

    for memory_id, group in sorted(by_id.items()):
        if len(group) < 2:
            continue
        paths = sorted(str(record.rel_path or "") for record in group)
        digests = {_content_digest(record) for record in group}
        skill_mirror = len(digests) == 1 and any(path.endswith("SKILL.md") for path in paths)
        if skill_mirror:
            findings.append(
                Finding(
                    "duplicates",
                    "duplicates.skill_mirror",
                    "info",
                    memory_id,
                    f"paths={len(paths)}",
                )
            )
        else:
            findings.append(
                Finding(
                    "duplicates",
                    "duplicates.active_id",
                    "error",
                    memory_id,
                    "paths=" + ";".join(paths),
                )
            )

    active_groups: dict[str, list[MemoryRecord]] = defaultdict(list)
    for record in records:
        if is_eligible(record):
            active_groups[_content_digest(record)].append(record)

    for group in sorted(active_groups.values(), key=lambda items: sorted(r.id for r in items)):
        if len(group) < 2:
            continue
        ids = sorted({record.id for record in group})
        if len(ids) == 1:
            continue
        subject = "|".join(ids)
        if _is_l3_clone_group(group):
            findings.append(
                Finding("duplicates", "duplicates.l3_clone", "info", subject, f"count={len(ids)}")
            )
        else:
            findings.append(
                Finding(
                    "duplicates",
                    "duplicates.active_content",
                    "warning",
                    subject,
                    f"count={len(ids)}",
                )
            )
    return findings


def _check_queue(records: list[MemoryRecord]) -> list[Finding]:
    findings: list[Finding] = []
    for record in sorted(records, key=lambda item: (item.rel_path or "", item.id)):
        if record.status == "staged":
            codes = sorted(
                {
                    str(finding.get("code"))
                    for finding in (record.security_findings or [])
                    if isinstance(finding, dict) and finding.get("code")
                }
            )
            if codes:
                findings.append(
                    Finding(
                        "queue",
                        "queue.quarantined",
                        "warning",
                        record.id,
                        "findings=" + ",".join(codes),
                    )
                )
            else:
                findings.append(
                    Finding("queue", "queue.staged", "info", record.id, str(record.rel_path or ""))
                )
        if record.pending_amendment:
            proposal = record.pending_amendment.get("proposal_id")
            detail = f"proposal={proposal}" if proposal else "pending"
            findings.append(Finding("queue", "queue.pending_amendment", "info", record.id, detail))
    return findings


def _check_core(scope_dir: Path, config: MemoryConfig) -> tuple[list[Finding], str | None]:
    core_path = scope_dir / "memories" / "core.md"
    if not core_path.is_file():
        return (
            [Finding("core", "core.unavailable", "error", "memories/core.md", "missing")],
            "missing",
        )
    try:
        content = core_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return (
            [Finding("core", "core.unavailable", "error", "memories/core.md", "unreadable")],
            "unreadable",
        )
    lines = core_content_lines(content)
    findings: list[Finding] = []
    if len(lines) > CORE_BULLET_MAX_LINES:
        findings.append(
            Finding(
                "core",
                "core.line_budget",
                "warning",
                "memories/core.md",
                f"lines={len(lines)};limit={CORE_BULLET_MAX_LINES}",
            )
        )
    budget = int(config.retrieval.core_token_budget)
    if budget > 0:
        tokens = estimate_tokens("\n".join(lines))
        if tokens > budget:
            findings.append(
                Finding(
                    "core",
                    "core.token_budget",
                    "warning",
                    "memories/core.md",
                    f"tokens={tokens};limit={budget}",
                )
            )
    return findings, None


# ---------------------------------------------------------------------------
# Derived drift (read-only SQLite)
# ---------------------------------------------------------------------------


def _readonly_uri(db_path: Path) -> str:
    return db_path.resolve().as_uri() + "?mode=ro"


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _row_value(row: sqlite3.Row, key: str, default: Any = None) -> Any:
    """Read an optional column so older additive schemas diagnose accurately."""
    return row[key] if key in row.keys() else default


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _check_drift(
    scope_dir: Path,
    files: list[CanonicalFile],
    malformed: list[CanonicalFile],
    provider: EmbeddingProvider,
) -> tuple[list[Finding], str | None]:
    findings = [
        Finding("drift", "drift.canonical_malformed", "error", item.rel_path, item.problem)
        for item in malformed
    ]
    db_path = scope_dir / "memory.db"
    if not db_path.is_file():
        findings.append(
            Finding("drift", "drift.index_unavailable", "error", "memory.db", "database_missing")
        )
        return findings, "database_missing"

    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(_readonly_uri(db_path), uri=True, timeout=_READONLY_TIMEOUT)
        connection.row_factory = sqlite3.Row
        tables = {
            str(row["name"])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        missing_tables = sorted(_REQUIRED_TABLES - tables)
        if missing_tables:
            findings.append(
                Finding(
                    "drift",
                    "drift.index_unavailable",
                    "error",
                    "memory.db",
                    "schema_missing:" + ",".join(missing_tables),
                )
            )
            return findings, "schema_missing"

        records = [item.record for item in files if item.record is not None]
        findings.extend(_check_index_rows(connection, files))
        findings.extend(_check_category_rows(connection, records))
        findings.extend(_check_vectors(connection, records, provider))
        findings.extend(_check_link_rows(connection, records, provider))
        return findings, None
    except sqlite3.Error:
        findings.append(
            Finding("drift", "drift.index_unavailable", "error", "memory.db", "database_unreadable")
        )
        return findings, "database_unreadable"
    finally:
        if connection is not None:
            connection.close()


def _check_index_rows(connection: sqlite3.Connection, files: list[CanonicalFile]) -> list[Finding]:
    findings: list[Finding] = []
    rows = {
        str(row["rel_path"]): row
        for row in connection.execute("SELECT rel_path, sha256, memory_id FROM file_index")
    }
    memory_ids = {str(row["id"]) for row in connection.execute("SELECT id FROM memories")}
    indexed_ids = {str(row["memory_id"]) for row in rows.values()}
    on_disk = {item.rel_path for item in files}

    for item in files:
        record = item.record
        if record is None:
            continue
        row = rows.get(item.rel_path)
        if row is None:
            if record.id in indexed_ids:
                # An intentional skill mirror may share one record with a
                # canonical path that owns the file_index row.
                continue
            findings.append(
                Finding("drift", "drift.index_missing", "warning", item.rel_path, f"id={record.id}")
            )
            continue
        if str(row["memory_id"]) != record.id:
            findings.append(
                Finding(
                    "drift",
                    "drift.index_identity",
                    "warning",
                    item.rel_path,
                    f"indexed={row['memory_id']};canonical={record.id}",
                )
            )
        try:
            digest = _sha256_file(item.path)
        except OSError:
            findings.append(
                Finding("drift", "drift.index_stale", "warning", item.rel_path, "unreadable")
            )
            continue
        if digest != str(row["sha256"]):
            findings.append(Finding("drift", "drift.index_stale", "warning", item.rel_path))
        if record.id not in memory_ids:
            findings.append(
                Finding("drift", "drift.index_missing", "warning", item.rel_path, f"id={record.id}")
            )

    for rel_path in sorted(rows):
        if rel_path not in on_disk:
            findings.append(Finding("drift", "drift.index_orphan", "warning", rel_path))
    return findings


def _check_category_rows(
    connection: sqlite3.Connection,
    records: list[MemoryRecord],
) -> list[Finding]:
    """Compare the derived category index against canonical frontmatter.

    The index is a bijection of what each record authored, expanded with its
    ancestor paths: a missing row hides a record from its own subtree, a stale
    row answers for a record that no longer claims the path, and a wrong leaf
    flag misreports what is filed directly at a node. The same expectation the
    invariant oracle derives, so a scope the oracle would reject is a scope the
    doctor reports and ``--fix`` repairs.
    """
    findings: list[Finding] = []
    tables = {
        str(row["name"])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "memory_categories" not in tables:
        findings.append(
            Finding(
                "drift",
                "drift.index_unavailable",
                "error",
                "memory.db",
                "schema_missing:memory_categories",
            )
        )
        return findings

    indexed: dict[str, dict[str, int]] = {}
    for row in connection.execute("SELECT memory_id, path, leaf FROM memory_categories"):
        indexed.setdefault(str(row["memory_id"]), {})[str(row["path"])] = int(row["leaf"])
    known_ids = {record.id for record in records}

    for record in sorted(records, key=lambda item: item.id):
        expected = {path: 0 for path in category_paths(normalize_categories(record.categories))}
        for category in normalize_categories(record.categories):
            expected[category_key(category)] = 1
        actual = indexed.get(record.id, {})
        if actual == expected:
            continue
        missing = sorted(set(expected) - set(actual))
        stale = sorted(set(actual) - set(expected))
        flags = sorted(
            path for path in set(expected) & set(actual) if actual[path] != expected[path]
        )
        if missing:
            findings.append(
                Finding(
                    "drift",
                    "drift.category_missing",
                    "warning",
                    record.id,
                    "paths=" + ",".join(missing),
                )
            )
        if stale:
            findings.append(
                Finding(
                    "drift",
                    "drift.category_stale",
                    "warning",
                    record.id,
                    "paths=" + ",".join(stale),
                )
            )
        if flags:
            findings.append(
                Finding(
                    "drift",
                    "drift.category_leaf",
                    "warning",
                    record.id,
                    "paths=" + ",".join(flags),
                )
            )

    for memory_id in sorted(set(indexed) - known_ids):
        findings.append(
            Finding(
                "drift",
                "drift.category_orphan",
                "warning",
                memory_id,
                "paths=" + ",".join(sorted(indexed[memory_id])),
            )
        )
    return findings


def _check_vectors(
    connection: sqlite3.Connection,
    records: list[MemoryRecord],
    provider: EmbeddingProvider,
) -> list[Finding]:
    findings: list[Finding] = []
    space = provider.embedding_space()
    if space is None:
        findings.append(
            Finding("drift", "drift.vector_disabled", "info", "vector_embeddings", "disabled")
        )
        return findings

    rows = {
        str(row["memory_id"]): row for row in connection.execute("SELECT * FROM vector_embeddings")
    }
    record_ids = {record.id for record in records}
    for record in sorted(records, key=lambda item: item.id):
        row = rows.get(record.id)
        if row is None:
            findings.append(Finding("drift", "drift.vector_missing", "warning", record.id))
            continue
        space_key = _row_value(row, "space_key")
        dimensions = _as_int(_row_value(row, "dim"), -1)
        fingerprint = _row_value(row, "content_fingerprint")
        if str(space_key or "") != space.key or dimensions != int(space.dimensions):
            findings.append(
                Finding(
                    "drift",
                    "drift.vector_foreign_space",
                    "warning",
                    record.id,
                    f"space={space_key or 'unknown'}",
                )
            )
            continue
        if str(fingerprint or "") != document_fingerprint(record):
            findings.append(Finding("drift", "drift.vector_stale", "warning", record.id))
            continue
        try:
            vector = coerce_vector(json.loads(str(_row_value(row, "vector_json"))))
        except (TypeError, ValueError):
            vector = None
        if vector is None or not any(value != 0.0 for value in vector):
            findings.append(Finding("drift", "drift.vector_invalid", "warning", record.id))

    for memory_id in sorted(set(rows) - record_ids):
        findings.append(Finding("drift", "drift.vector_orphan", "warning", memory_id))
    return findings


def _check_link_rows(
    connection: sqlite3.Connection,
    records: list[MemoryRecord],
    provider: EmbeddingProvider,
) -> list[Finding]:
    findings: list[Finding] = []
    known_ids = {record.id for record in records}
    space = provider.embedding_space()
    current_key = space.key if space is not None else None

    state = connection.execute(
        "SELECT pending, space_key FROM memory_link_state WHERE id = 1"
    ).fetchone()
    if state is None or _as_int(state["pending"], 1) or (state["space_key"] or None) != current_key:
        findings.append(
            Finding(
                "drift",
                "drift.links_pending",
                "warning",
                "memory_link_state",
                "missing" if state is None else "stale",
            )
        )

    expected = {
        (edge.source_id, edge.target_id, edge.relation)
        for record in records
        for edge in authored_edges(record, known_ids)
    }
    rows = connection.execute(
        "SELECT source_id, target_id, relation, origin, space_key, dangling FROM memory_links"
    ).fetchall()
    explicit = {
        (str(row["source_id"]), str(row["target_id"]), str(row["relation"]))
        for row in rows
        if str(row["origin"]) == "explicit"
    }
    for source_id, target_id, relation in sorted(expected - explicit):
        findings.append(
            Finding(
                "drift",
                "drift.links_missing",
                "warning",
                f"{source_id}->{target_id}",
                f"relation={relation}",
            )
        )
    for row in rows:
        if str(row["origin"]) != "explicit":
            continue
        key = (str(row["source_id"]), str(row["target_id"]), str(row["relation"]))
        if key in expected or bool(row["dangling"]):
            continue
        findings.append(
            Finding(
                "drift",
                "drift.links_extra",
                "warning",
                f"{key[0]}->{key[1]}",
                f"relation={key[2]}",
            )
        )

    for row in rows:
        if str(row["origin"]) != "automatic":
            continue
        source_id = str(row["source_id"])
        target_id = str(row["target_id"])
        if source_id not in known_ids or target_id not in known_ids:
            findings.append(
                Finding(
                    "drift",
                    "drift.links_stale_endpoint",
                    "warning",
                    f"{source_id}->{target_id}",
                )
            )
        elif current_key is not None and (row["space_key"] or None) != current_key:
            findings.append(
                Finding(
                    "drift",
                    "drift.links_foreign_space",
                    "warning",
                    f"{source_id}->{target_id}",
                    f"space={row['space_key'] or 'unknown'}",
                )
            )
    return findings


# ---------------------------------------------------------------------------
# Conservative repair
# ---------------------------------------------------------------------------


def _rebuild_derived(ctx: _ScopeContext, provider: EmbeddingProvider) -> dict[str, Any]:
    from agent_memory.store import ScopeStore

    store = ScopeStore(
        ctx.scope_dir,
        scope=ctx.scope,  # type: ignore[arg-type]
        is_project=(ctx.scope == "project"),
        embedding_provider=provider,
        initialize_layout=False,
    )
    try:
        return store.rebuild_derived_state()
    finally:
        store.conn.close()


def _bounded_error(exc: BaseException) -> str:
    detail = redact_secrets(str(exc)).strip()
    if len(detail) > 200:
        detail = detail[:200]
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def _is_repairable_drift(finding: Finding) -> bool:
    return finding.category == "drift" and finding.code != "drift.canonical_malformed"


def _unrepairable_codes(findings: list[Finding]) -> list[str]:
    return sorted({finding.code for finding in findings if not _is_repairable_drift(finding)})


def _apply_fix(
    ctx: _ScopeContext,
    provider: EmbeddingProvider,
    baseline: dict[str, Any],
    baseline_findings: list[Finding],
) -> dict[str, Any]:
    drift_findings = [
        finding
        for finding in baseline_findings
        if _is_repairable_drift(finding) and finding.severity != "info"
    ]
    before_codes = sorted({finding.code for finding in drift_findings})
    fix: dict[str, Any] = {
        "requested": True,
        "performed": False,
        "repaired": False,
        "before": {"score": baseline["score"], "drift_codes": before_codes},
        "after": None,
        "errors": [],
        "unresolved": [],
        "unrepairable_codes": [],
        "safety_held": 0,
        "sync": None,
    }
    if not drift_findings:
        fix["reason"] = "no_derived_drift"
        after, after_findings = _diagnose(ctx, provider)
        remaining = [
            finding
            for finding in after_findings
            if _is_repairable_drift(finding) and finding.severity != "info"
        ]
        fix["after"] = {
            "score": after["score"],
            "drift_codes": sorted({finding.code for finding in remaining}),
        }
        fix["repaired"] = not remaining
        fix["unresolved"] = [dict(item) for item in after["findings"]]
        fix["unrepairable_codes"] = _unrepairable_codes(after_findings)
        after["fix"] = fix
        return after

    fix["performed"] = True
    try:
        stats = _rebuild_derived(ctx, provider)
    except Exception as exc:
        fix["errors"] = [_bounded_error(exc)]
        baseline["ok"] = False
        baseline["error"] = "fix_failed"
        baseline["detail"] = fix["errors"][0]
        baseline["fix"] = fix
        return baseline

    fix["sync"] = stats
    fix["safety_held"] = int(stats.get("safety_held", 0))
    after, after_findings = _diagnose(ctx, provider)
    remaining_drift = [finding for finding in after_findings if _is_repairable_drift(finding)]
    fix["after"] = {
        "score": after["score"],
        "drift_codes": sorted({finding.code for finding in remaining_drift}),
    }
    fix["repaired"] = not remaining_drift and not fix["errors"]
    fix["unresolved"] = [dict(item) for item in after["findings"]]
    fix["unrepairable_codes"] = _unrepairable_codes(after_findings)
    after["fix"] = fix
    return after


def run_doctor(
    *,
    scope: str = "project",
    fix: bool = False,
    cwd: Path | str | None = None,
    global_dir: Path | str | None = None,
    project_dir: Path | str | None = None,
    config: MemoryConfig | None = None,
) -> dict[str, Any]:
    """Diagnose one vault, optionally repairing only derived drift."""
    ctx = _resolve_scope(
        scope=scope,
        cwd=cwd,
        global_dir=global_dir,
        project_dir=project_dir,
        config=config,
    )
    provider = get_embedding_provider(ctx.config.embedding)
    baseline, baseline_findings = _diagnose(ctx, provider)
    if not fix:
        return baseline
    return _apply_fix(ctx, provider, baseline, baseline_findings)


__all__ = [
    "CATEGORY_ORDER",
    "MAX_FINDINGS_PER_CATEGORY",
    "SCORE_POLICY",
    "SEVERITY_PENALTY",
    "DoctorError",
    "Finding",
    "run_doctor",
]
