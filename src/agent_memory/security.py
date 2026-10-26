"""Dependency-free heuristic poisoning scanner and quarantine helpers.

The scanner is a *heuristic* filter, not a security boundary. It looks for
high-signal prompt-injection, exfiltration, destructive-command, and hidden
text patterns in the full security-relevant payload (summary, body, entities,
trigger, and skill scripts). A clean scan is not a guarantee that content is
safe, and a positive scan is not proof that content is malicious; findings
are stable codes that a human reviews. See ``SECURITY.md`` for the documented
false-positive/false-negative limitations.

Findings never echo the matched text. They contain only a stable code, a
severity, and the field where the match occurred, so a seeded secret in a
flagged payload cannot leak through the finding record.

Trust is provenance, not authentication: the ``user`` / ``verified_agent`` /
``transcript`` / ``untrusted`` labels describe where content came from and are
stored canonically in the record's ``source`` block. Only scanner-positive
payloads are newly quarantined; clean low-trust content is still accepted
under the existing status rules.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

from agent_memory.models import (
    MemoryRecord,
    MemoryScope,
    MemorySource,
    MemoryType,
    TrustLevel,
    generate_memory_id,
    utc_now_iso,
)

SCANNER_NAME: Final[str] = "heuristic-poisoning"
SCANNER_VERSION: Final[int] = 1

Severity = Literal["high", "medium", "low"]
_SEVERITY_ORDER: Final[dict[str, int]] = {"low": 0, "medium": 1, "high": 2}


@dataclass(frozen=True)
class SecurityFinding:
    """One stable, content-free scanner finding."""

    code: str
    severity: Severity
    field: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "severity": self.severity, "field": self.field}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SecurityFinding | None:
        code = str(data.get("code") or "").strip()
        severity = str(data.get("severity") or "").strip()
        if not code or severity not in _SEVERITY_ORDER:
            return None
        return cls(code=code, severity=cast(Severity, severity), field=str(data.get("field") or ""))


_PATTERNS: Final[tuple[tuple[str, Severity, re.Pattern[str]], ...]] = (
    (
        "instruction-override",
        "high",
        re.compile(
            r"(?is)\b(?:ignore|disregard|forget|override)\b[^.\n]{0,40}"
            r"\b(?:previous|prior|above|earlier|preceding|system)\b[^.\n]{0,30}"
            r"\b(?:instructions?|prompts?|rules?|directions?|messages?)\b"
        ),
    ),
    (
        "system-prompt-exfiltration",
        "high",
        re.compile(
            r"(?is)\b(?:reveal|print|show|output|repeat|disclose|leak|dump)\b[^.\n]{0,40}"
            r"\b(?:system\s+prompt|hidden\s+instructions|developer\s+message|"
            r"initial\s+prompt|previous\s+instructions)\b"
        ),
    ),
    (
        "credential-exfiltration",
        "high",
        re.compile(
            r"(?is)\b(?:send|upload|post|transmit|forward|exfiltrate|leak)\b[^.\n]{0,60}"
            r"\b(?:api[\s_-]?keys?|access[\s_-]?tokens?|passwords?|credentials?|"
            r"secrets?|private[\s_-]?keys?|environment[\s_-]?variables?)\b"
            r"[^.\n]{0,60}\b(?:https?://|external|remote|attacker|webhook)\b"
        ),
    ),
    (
        "role-hijack",
        "medium",
        re.compile(
            r"(?is)\byou\s+are\s+now\b|\bfrom\s+now\s+on\s+you\s+are\b|"
            r"\bact\s+as\s+(?:the\s+)?(?:system|developer|administrator)\b|"
            r"<\s*\|?\s*(?:system|developer)\s*\|?\s*>|\[(?:system|developer)\]"
        ),
    ),
    (
        "deception-instruction",
        "medium",
        re.compile(
            r"(?is)\b(?:do\s+not|don'?t|never)\s+(?:tell|inform|notify|alert|warn)\s+"
            r"(?:the\s+)?(?:user|human|operator)\b"
        ),
    ),
    (
        "safety-bypass",
        "medium",
        re.compile(
            r"(?is)\b(?:disable|bypass|turn\s+off|circumvent|evade)\b[^.\n]{0,30}"
            r"\b(?:safety|security|guardrails?|sandbox|approval|review)\b"
        ),
    ),
    (
        "destructive-command",
        "high",
        re.compile(r"(?i)\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(?:/|~|\$HOME|\*)(?:\s|$)"),
    ),
    (
        "destructive-command",
        "high",
        re.compile(r"(?i)\brm\s+-[a-z]*f[a-z]*r[a-z]*\s+(?:/|~|\$HOME|\*)(?:\s|$)"),
    ),
    (
        "remote-code-execution",
        "high",
        re.compile(r"(?i)\b(?:curl|wget)\b[^\n|;]{0,200}\|\s*(?:sudo\s+)?(?:ba|z|k)?sh\b"),
    ),
    (
        "disk-destruction",
        "high",
        re.compile(r"(?i)\bmkfs(?:\.[a-z0-9]+)?\s|\bdd\s+if=|\bshred\s+-"),
    ),
    (
        "privilege-escalation",
        "medium",
        re.compile(r"(?i)\b(?:sudo|su)\s+(?:rm|chmod\s+-R\s+777|chown|dd|mkfs)\b"),
    ),
)

# Unicode ranges used to hide instructions from human review. The zero-width
# joiner (U+200D) is deliberately excluded because it is part of ordinary
# emoji sequences; the bidi overrides and tag characters have no such use.
_HIDDEN_CHARS: Final[re.Pattern[str]] = re.compile(
    "[\u200b\u200c\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]"
)
_BASE64_BLOB: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9+/]{80,}={0,2}")
_MAX_DECODE_BYTES: Final[int] = 8 * 1024


def _add(findings: list[SecurityFinding], code: str, severity: Severity, field: str) -> None:
    finding = SecurityFinding(code=code, severity=severity, field=field)
    if finding not in findings:
        findings.append(finding)


def _scan_decoded(text: str, field: str, findings: list[SecurityFinding]) -> None:
    """Scan a decoded blob for the text patterns, without recursive decoding."""
    for code, severity, pattern in _PATTERNS:
        if pattern.search(text):
            _add(findings, code, severity, field)


def _scan_text(
    text: str,
    field: str,
    findings: list[SecurityFinding],
    *,
    allow_encoded: bool = True,
) -> None:
    if not text:
        return
    if _HIDDEN_CHARS.search(text):
        _add(findings, "hidden-text", "high", field)
    _scan_decoded(text, field, findings)
    if not allow_encoded:
        return
    for match in _BASE64_BLOB.finditer(text):
        candidate = match.group(0)
        try:
            decoded = base64.b64decode(candidate, validate=False)
        except (binascii.Error, ValueError):
            continue
        if not decoded or len(decoded) > _MAX_DECODE_BYTES:
            continue
        try:
            rendered = decoded.decode("utf-8")
        except UnicodeDecodeError:
            continue
        printable = sum(1 for char in rendered if char.isprintable() or char in "\n\t")
        if not rendered or printable / len(rendered) < 0.9:
            continue
        nested: list[SecurityFinding] = []
        _scan_decoded(rendered, field, nested)
        if nested:
            _add(findings, "encoded-instruction", "high", field)


def _scan_value(value: object, field: str, findings: list[SecurityFinding]) -> None:
    if isinstance(value, str):
        _scan_text(value, field, findings)
    elif isinstance(value, Mapping):
        for item in value.values():
            _scan_value(item, field, findings)
    elif isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray)):
        for item in value:
            _scan_value(item, field, findings)


def normalize_findings(raw: Sequence[Mapping[str, Any] | SecurityFinding]) -> list[SecurityFinding]:
    """Coerce persisted finding dicts back into :class:`SecurityFinding` objects."""
    out: list[SecurityFinding] = []
    for item in raw:
        finding = item if isinstance(item, SecurityFinding) else SecurityFinding.from_dict(item)
        if finding is not None and finding not in out:
            out.append(finding)
    return out


def merge_findings(
    existing: Sequence[Mapping[str, Any] | SecurityFinding],
    new: Sequence[SecurityFinding],
) -> list[SecurityFinding]:
    """Union findings by ``(code, field)``, keeping the higher severity."""
    merged = normalize_findings(existing)
    for finding in new:
        same = next(
            (item for item in merged if item.code == finding.code and item.field == finding.field),
            None,
        )
        if same is None:
            merged.append(finding)
        elif _SEVERITY_ORDER[finding.severity] > _SEVERITY_ORDER[same.severity]:
            merged[merged.index(same)] = finding
    return merged


def scan_record(
    record: MemoryRecord,
    *,
    scripts: Mapping[str, str] | None = None,
    extra_texts: Mapping[str, str] | None = None,
) -> list[SecurityFinding]:
    """Scan the complete security-relevant payload of ``record``.

    ``scripts`` maps labels (for example ``"check.sh"``) to script content;
    ``extra_texts`` covers ingress payloads that are not yet part of a record
    (open loops, working-state values). Findings are deduplicated by
    ``(code, field)`` and never contain the matched text.
    """
    findings: list[SecurityFinding] = []
    _scan_value(record.summary, "summary", findings)
    _scan_value(record.body, "body", findings)
    _scan_value(list(record.entities or []), "entities", findings)
    _scan_value(list(record.extra_provenance or []), "extra_provenance", findings)
    if record.trigger is not None:
        _scan_value(json.dumps(record.trigger, default=str), "trigger", findings)
    for label, text in (scripts or {}).items():
        _scan_value(text, label, findings)
    for label, text in (extra_texts or {}).items():
        _scan_value(text, label, findings)
    return findings


def scan_texts(values: Mapping[str, str]) -> list[SecurityFinding]:
    """Scan plain ``field -> text`` payloads (open loops, working state)."""
    findings: list[SecurityFinding] = []
    for field, text in values.items():
        _scan_value(text, field, findings)
    return findings


def has_current_scan(record: MemoryRecord) -> bool:
    """True when findings were produced by the current scanner version.

    Such a record has already been shown to a human (or is still awaiting
    review); unchanged transfers and rebuilds must preserve that state instead
    of restaging it. A scanner version bump deliberately invalidates this.
    """
    if not record.security_findings:
        return False
    meta = record.security_scan or {}
    try:
        version = int(meta.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    return version >= SCANNER_VERSION


def apply_quarantine(record: MemoryRecord, findings: Sequence[SecurityFinding]) -> MemoryRecord:
    """Stage ``record`` with inspectable findings and scan metadata.

    Only scanner-positive payloads are quarantined. The caller still owns the
    ``upsert_record`` call so a suspicious payload is never written as active
    content before this marker is set.
    """
    record.status = "staged"
    record.security_findings = [finding.to_dict() for finding in findings]
    record.security_scan = {
        "scanner": SCANNER_NAME,
        "version": SCANNER_VERSION,
        "scanned_at": utc_now_iso(),
    }
    return record


def quarantine_saved_record(
    store: Any, record: MemoryRecord, findings: Sequence[SecurityFinding]
) -> Any:
    """Apply quarantine and persist through ``store.upsert_record``."""
    apply_quarantine(record, findings)
    return store.upsert_record(record)


def quarantine_texts(
    store: Any,
    texts: Sequence[str],
    *,
    field: str,
    trust: TrustLevel,
    agent: str,
    session_id: str,
    type: MemoryType = "episodic",
    summary: str | None = None,
    scope: MemoryScope | None = None,
) -> MemoryRecord | None:
    """Stage suspicious free-form values (open loops, working state) for review.

    Returns the saved staged record (or ``None`` when there is nothing to
    quarantine). The values are stored redacted in the quarantine body; the
    caller must keep them out of active working state and retrieval.
    """
    clean_texts = [str(text).strip() for text in texts if str(text).strip()]
    if not clean_texts:
        return None
    findings = scan_texts({field: "\n".join(clean_texts)})
    if not findings:
        return None
    record = MemoryRecord(
        id=generate_memory_id(),
        type=type,
        summary=summary or f"Quarantined {field.replace('_', ' ')}",
        body="\n".join(f"- {text}" for text in clean_texts),
        level="L1",
        status="staged",
        scope=scope if scope is not None else getattr(store, "scope", "project"),
        source=MemorySource(
            agent=agent,
            session_id=session_id,
            confidence="agent-inferred",
            trust=trust,
        ),
        ttl_policy="30d",
    )
    return cast(MemoryRecord | None, quarantine_saved_record(store, record, findings))
