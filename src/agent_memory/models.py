"""Canonical data models and frontmatter serialization for Agent Memory."""

from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import yaml

from .validation import validate_memory_id, validate_session_id

MemoryType = Literal["semantic", "episodic", "procedural"]
MemoryLevel = Literal["L1", "L2", "L3"]
MemoryStatus = Literal["provisional", "verified", "staged", "archived"]
MemoryScope = Literal["global", "project"]
ConfidenceType = Literal["user-stated", "agent-inferred", "verified"]
# Day-based TTL policies are validated at the shared MemoryEngine.add boundary.
TTLPolicy = str
TelemetryLabel = Literal["used", "ignored", "harmful"]
TrustLevel = Literal["user", "verified_agent", "transcript", "untrusted"]

TRUST_LEVELS: tuple[TrustLevel, ...] = ("user", "verified_agent", "transcript", "untrusted")


_ATTACHED_BLOCK_COMMENT = re.compile(r"[|>][+1-9-]{0,2}#")


def load_frontmatter(text: str) -> Any:
    """Load Markdown frontmatter with safe YAML constructors."""
    loader = getattr(yaml, "CSafeLoader", None)
    # Libyaml differs on bare tags, embedded BOMs, tabs, question marks in flow
    # scalars, and unspaced block-scalar comments.
    if (
        loader is not None
        and "!" not in text
        and "\t" not in text
        and "\ufeff" not in text
        and not ("?" in text and ("[" in text or "{" in text))
        and not _ATTACHED_BLOCK_COMMENT.search(text)
    ):
        try:
            return yaml.load(text, Loader=loader)  # security: allow YAML_LOAD_UNSAFE -- CSafeLoader
        except (yaml.YAMLError, UnicodeError):
            # Keep the legacy result or diagnostic if libyaml rejects the input.
            pass
    return yaml.safe_load(text)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format (Z suffix)."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def generate_memory_id(prefix: str = "mem") -> str:
    """Generate a sortable, collision-resistant memory identifier."""
    ts = int(datetime.now(UTC).timestamp() * 1000)
    rand = uuid.uuid4().hex[:8]
    return f"{prefix}_{ts:012x}_{rand}"


def _dict_list(value: Any) -> list[dict[str, Any]]:
    """Defensively normalize a frontmatter value into a list of dicts."""
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _dict_or_none(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, dict) else None


def _link_entries(value: Any) -> list[dict[str, Any]]:
    """Normalize authored link/evolution entries into canonical objects.

    Canonical files may express a bare target as a string for convenience;
    readers treat it as a ``{"target": ...}`` relation so older or hand-written
    notes still round-trip. Anything else is ignored rather than guessed.
    """
    if not isinstance(value, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, str):
            entries.append({"target": item})
        elif isinstance(item, dict):
            entries.append(dict(item))
    return entries


@dataclass
class MemorySource:
    agent: str = "cli"
    session_id: str = "manual"
    turn: int = 0
    confidence: ConfidenceType = "user-stated"
    transcript_path: str | None = None
    transcript_anchor: str | None = None
    trust: TrustLevel = "untrusted"
    """Provenance claim about where this content came from.

    This is *not* authentication and it is deliberately independent of
    ``confidence``: a record written directly through the CLI/MCP ``add``
    surface is caller-claimed ``user`` trust, extraction/transcript input is
    ``transcript``, and unknown/imported Markdown is ``untrusted``. Legacy
    records without the field default conservatively to ``untrusted``.
    """

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "agent": self.agent,
            "session_id": self.session_id,
            "turn": self.turn,
            "confidence": self.confidence,
            "trust": self.trust,
        }
        if self.transcript_path is not None:
            out["transcript_path"] = self.transcript_path
        if self.transcript_anchor is not None:
            out["transcript_anchor"] = self.transcript_anchor
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> MemorySource:
        if not data:
            return cls()
        raw_trust = str(data.get("trust", "")).strip()
        trust: TrustLevel = raw_trust if raw_trust in TRUST_LEVELS else "untrusted"
        return cls(
            agent=str(data.get("agent", "cli")),
            session_id=str(data.get("session_id", "manual")),
            turn=int(data.get("turn", 0)),
            confidence=data.get("confidence", "user-stated"),
            transcript_path=str(data["transcript_path"])
            if data.get("transcript_path") is not None
            else None,
            transcript_anchor=str(data["transcript_anchor"])
            if data.get("transcript_anchor") is not None
            else None,
            trust=trust,
        )

    def __post_init__(self) -> None:
        # Redacted provenance is a supported on-disk/storage value, so do not
        # reject it at the model boundary. Raw path-bearing session IDs are
        # validated at filesystem and ingestion boundaries.
        if self.session_id != "[REDACTED]":
            validate_session_id(self.session_id)


@dataclass
class MemoryRecord:
    id: str
    type: MemoryType
    summary: str
    body: str = ""
    level: MemoryLevel = "L1"
    status: MemoryStatus = "provisional"
    scope: MemoryScope = "project"
    entities: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    expires_at: str | None = None
    source: MemorySource = field(default_factory=MemorySource)
    created_at: str = field(default_factory=utc_now_iso)
    last_recalled_at: str | None = None
    recall_count: int = 0
    ignored_count: int = 0
    supersedes: str | None = None
    superseded_by: str | None = None
    ttl_policy: TTLPolicy = "permanent"
    trigger: dict[str, Any] | None = None
    success_rate: float | None = None
    version: int = 1
    extra_provenance: list[dict[str, Any]] = field(default_factory=list)
    security_findings: list[dict[str, Any]] = field(default_factory=list)
    security_scan: dict[str, Any] | None = None
    rel_path: str | None = None
    # Additive correction fields. Legacy files omit all of them; readers then
    # fall back to ``created_at`` as the validity start and an open end.
    effective_from: str | None = None
    effective_to: str | None = None
    revisions: list[dict[str, Any]] = field(default_factory=list)
    pending_amendment: dict[str, Any] | None = None
    correction_kind: str | None = None
    # Authored graph metadata. ``links`` is this record's explicit outgoing
    # association list; ``evolution`` is authored history about how it came to
    # exist. Both are canonical (the Markdown is authoritative) and only
    # serialized when present, so legacy files round-trip byte-compatibly.
    links: list[dict[str, Any]] = field(default_factory=list)
    evolution: list[dict[str, Any]] = field(default_factory=list)

    @property
    def content(self) -> str:
        """Full text representation combining summary and body."""
        if self.body and self.body.strip():
            return f"{self.summary.strip()}\n\n{self.body.strip()}"
        return self.summary.strip()

    @property
    def is_quarantined(self) -> bool:
        """True when this record was staged because the poisoning scanner flagged it."""
        return bool(self.security_findings)

    @property
    def valid_from(self) -> str:
        """Start of the half-open validity interval (legacy default: ``created_at``)."""
        return self.effective_from or self.created_at

    @property
    def valid_to(self) -> str | None:
        """End of the half-open validity interval; ``None`` means still open."""
        return self.effective_to

    def to_frontmatter_dict(self, *, include_history: bool = False) -> dict[str, Any]:
        """Serialize record metadata.

        ``include_history`` is opt-in because this dictionary also backs the
        public ``recall`` JSON projection. Canonical Markdown and ``SKILL.md``
        pass ``True`` so revision snapshots and pending proposals round-trip
        through a rebuild; public responses keep their legacy shape and do not
        leak unapproved or historical bodies.
        """
        meta: dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "level": self.level,
            "status": self.status,
            "scope": self.scope,
            "entities": list(dict.fromkeys(self.entities)),
            "source": self.source.to_dict(),
            "created_at": self.created_at,
            "last_recalled_at": self.last_recalled_at,
            "recall_count": self.recall_count,
            "ignored_count": self.ignored_count,
            "supersedes": self.supersedes,
            "superseded_by": self.superseded_by,
            "ttl_policy": self.ttl_policy,
            "version": self.version,
        }
        if self.trigger is not None:
            meta["trigger"] = self.trigger
        if self.success_rate is not None:
            meta["success_rate"] = self.success_rate
        if self.extra_provenance:
            meta["extra_provenance"] = self.extra_provenance
        if self.categories:
            meta["categories"] = list(dict.fromkeys(self.categories))
        if self.metadata:
            meta["metadata"] = dict(self.metadata)
        if self.expires_at is not None:
            meta["expires_at"] = self.expires_at
        if self.security_findings:
            meta["security_findings"] = [dict(item) for item in self.security_findings]
        if self.security_scan:
            meta["security_scan"] = dict(self.security_scan)
        if include_history:
            if self.effective_from is not None:
                meta["effective_from"] = self.effective_from
            if self.effective_to is not None:
                meta["effective_to"] = self.effective_to
            if self.revisions:
                meta["revisions"] = [dict(item) for item in self.revisions]
            if self.pending_amendment is not None:
                meta["pending_amendment"] = dict(self.pending_amendment)
            if self.correction_kind is not None:
                meta["correction_kind"] = self.correction_kind
            if self.links:
                meta["links"] = [dict(item) for item in self.links]
            if self.evolution:
                meta["evolution"] = [dict(item) for item in self.evolution]
        return meta

    def to_markdown(self) -> str:
        """Serialize record into canonical Markdown with YAML frontmatter."""
        fm = yaml.safe_dump(
            self.to_frontmatter_dict(include_history=True),
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        ).strip()
        summary_line = self.summary.strip().splitlines()[0] if self.summary.strip() else self.id
        if not summary_line.startswith("#"):
            header = f"# {summary_line}"
        else:
            header = summary_line
        body_part = f"\n\n{self.body.strip()}\n" if self.body.strip() else "\n"
        return f"---\n{fm}\n---\n{header}{body_part}"

    @classmethod
    def from_markdown(
        cls,
        text: str,
        rel_path: str | None = None,
        *,
        frontmatter: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        """Parse a canonical Markdown file with YAML frontmatter into a MemoryRecord."""
        stripped = text.lstrip()
        meta: dict[str, Any] = {}
        markdown_body = stripped

        if stripped.startswith("---\n") or stripped.startswith("---\r\n"):
            parts = stripped.split("\n---", 1)
            if len(parts) == 2:
                raw_yaml = parts[0][4:]
                rest = parts[1]
                if rest.startswith("\n"):
                    rest = rest[1:]
                elif rest.startswith("\r\n"):
                    rest = rest[2:]
                loaded = frontmatter if frontmatter is not None else load_frontmatter(raw_yaml)
                if isinstance(loaded, dict):
                    meta = loaded
                markdown_body = rest

        lines = [line for line in markdown_body.strip().splitlines()]
        summary = ""
        body_lines: list[str] = []
        if lines:
            first = lines[0].strip()
            if first.startswith("#"):
                summary = first.lstrip("#").strip()
                body_lines = lines[1:]
            elif meta.get("summary"):
                summary = str(meta["summary"]).strip()
                body_lines = lines
            else:
                summary = first
                body_lines = lines[1:]
        elif meta.get("summary"):
            summary = str(meta["summary"]).strip()
        body = "\n".join(body_lines).strip()
        if not summary and meta.get("content"):
            raw_content = str(meta["content"]).strip().splitlines()
            summary = raw_content[0] if raw_content else ""
            body = "\n".join(raw_content[1:]).strip()

        rec_id = validate_memory_id(meta.get("id") or generate_memory_id())
        rec_type: MemoryType = meta.get("type", "semantic")
        if rec_type not in ("semantic", "episodic", "procedural"):
            rec_type = "semantic"

        return cls(
            id=rec_id,
            type=rec_type,
            summary=summary or rec_id,
            body=body,
            level=meta.get("level", "L1"),
            status=meta.get("status", "provisional"),
            scope=meta.get("scope", "project"),
            entities=[str(e) for e in (meta.get("entities") or [])],
            categories=(
                [str(c) for c in (meta.get("categories") or [])]
                if isinstance(meta.get("categories"), list)
                else ([str(meta.get("categories"))] if meta.get("categories") is not None else [])
            ),
            metadata=(dict(meta.get("metadata")) if isinstance(meta.get("metadata"), dict) else {}),  # type: ignore[arg-type]
            expires_at=meta.get("expires_at"),
            source=MemorySource.from_dict(meta.get("source")),
            created_at=str(meta.get("created_at") or utc_now_iso()),
            last_recalled_at=meta.get("last_recalled_at"),
            recall_count=int(meta.get("recall_count", 0)),
            ignored_count=int(meta.get("ignored_count", 0)),
            supersedes=meta.get("supersedes"),
            superseded_by=meta.get("superseded_by"),
            ttl_policy=meta.get("ttl_policy", "permanent"),
            trigger=meta.get("trigger"),
            success_rate=float(meta["success_rate"])
            if meta.get("success_rate") is not None
            else None,
            version=int(meta.get("version", 1)),
            extra_provenance=list(meta.get("extra_provenance") or []),
            security_findings=_dict_list(meta.get("security_findings")),
            security_scan=_dict_or_none(meta.get("security_scan")),
            rel_path=rel_path,
            effective_from=str(meta["effective_from"])
            if meta.get("effective_from") is not None
            else None,
            effective_to=str(meta["effective_to"])
            if meta.get("effective_to") is not None
            else None,
            revisions=_dict_list(meta.get("revisions")),
            pending_amendment=_dict_or_none(meta.get("pending_amendment")),
            correction_kind=str(meta["correction_kind"])
            if meta.get("correction_kind") is not None
            else None,
            links=_link_entries(meta.get("links")),
            evolution=_link_entries(meta.get("evolution")),
        )

    def format_for_injection(self, project_name: str | None = None) -> str:
        """Serialize record in the compact injection wire format from Section 8."""
        scope_tag = (
            f"project:{project_name}" if (self.scope == "project" and project_name) else self.scope
        )
        date_str = self.created_at[:10] if self.created_at else "unknown"
        header = (
            f"[memory:{self.type} | status:{self.status} | {scope_tag} | "
            f"recalled {self.recall_count}x | {date_str}]"
        )
        prov = (
            f"(provenance: session {self.source.session_id} turn {self.source.turn} id:{self.id})"
        )
        return f"{header}\n{self.content}\n{prov}"


@dataclass
class CandidateAtom:
    """Schema-validated L1 extraction atom."""

    type: MemoryType
    summary: str
    body: str = ""
    confidence: ConfidenceType = "agent-inferred"
    entities: list[str] = field(default_factory=list)
    scope: MemoryScope = "project"
    trigger: dict[str, Any] | None = None
    contradicts_id: str | None = None
    transcript_anchor: str | None = None


@dataclass
class TelemetryItem:
    """Session-end recall feedback for a single memory ID."""

    memory_id: str
    label: TelemetryLabel
    reason: str | None = None


@dataclass
class SearchResult:
    """Ranked memory search result."""

    record: MemoryRecord
    score: float
    rrf_score: float = 0.0
    matched_channels: list[str] = field(default_factory=list)


@dataclass
class SessionWorkingState:
    """Working memory state mirrored to working/<session_id>.json."""

    session_id: str
    plan: str = ""
    todos: list[str] = field(default_factory=list)
    open_files: list[str] = field(default_factory=list)
    recent_decisions: list[str] = field(default_factory=list)
    open_loops: list[str] = field(default_factory=list)
    injected_memory_ids: list[str] = field(default_factory=list)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionWorkingState:
        return cls(
            session_id=str(data.get("session_id", "default")),
            plan=str(data.get("plan", "")),
            todos=[str(x) for x in data.get("todos", [])],
            open_files=[str(x) for x in data.get("open_files", [])],
            recent_decisions=[str(x) for x in data.get("recent_decisions", [])],
            open_loops=[str(x) for x in data.get("open_loops", [])],
            injected_memory_ids=[str(x) for x in data.get("injected_memory_ids", [])],
            updated_at=str(data.get("updated_at") or utc_now_iso()),
        )
