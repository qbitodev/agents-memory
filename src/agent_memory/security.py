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
import hashlib
import json
import re
from collections import OrderedDict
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


def _record_scan_inputs(record: MemoryRecord) -> dict[str, object]:
    values: dict[str, object] = {
        "summary": record.summary,
        "body": record.body,
        "entities": list(record.entities or []),
        "categories": list(record.categories or []),
        "metadata": record.metadata,
        "extra_provenance": list(record.extra_provenance or []),
    }
    if record.trigger is not None:
        values["trigger"] = json.dumps(record.trigger, default=str)
    return values


_CLEAN_RECORD_SCANS: OrderedDict[str, None] = OrderedDict()
_CLEAN_RECORD_SCAN_LIMIT = 8192


def _json_scan_payload(value: object) -> bool:
    pending = [(value, 0)]
    while pending:
        current, depth = pending.pop()
        if depth > 128:
            return False
        if type(current) in (str, int, float, bool, type(None)):
            continue
        if type(current) is list:
            pending.extend((item, depth + 1) for item in current)
        elif type(current) is dict:
            if any(type(key) is not str for key in current):
                return False
            pending.extend((item, depth + 1) for item in current.values())
        else:
            return False
    return True


def scan_record_memoized(record: MemoryRecord) -> list[SecurityFinding]:
    """Reuse only clean record scans; scripts must be scanned separately."""
    inputs = _record_scan_inputs(record)
    if not _json_scan_payload(inputs):
        return scan_record(record)
    try:
        payload = json.dumps(inputs, ensure_ascii=True)
    except (RecursionError, ValueError):
        return scan_record(record)
    key = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    if key in _CLEAN_RECORD_SCANS:
        _CLEAN_RECORD_SCANS.move_to_end(key)
        return []
    findings = scan_record(record)
    if not findings:
        _CLEAN_RECORD_SCANS[key] = None
        if len(_CLEAN_RECORD_SCANS) > _CLEAN_RECORD_SCAN_LIMIT:
            _CLEAN_RECORD_SCANS.popitem(last=False)
    return findings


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
    for field, value in _record_scan_inputs(record).items():
        _scan_value(value, field, findings)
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

    Any prior explicit approval is moved to ``security_scan.last_approval``
    and cleared: quarantining always means the current payload is not approved.
    Script identity/presence metadata already attached to the record is
    preserved so the reviewed bundle stays inspectable.
    """
    scan = dict(record.security_scan or {})
    approval = scan.pop("approval", None)
    if isinstance(approval, dict):
        scan["last_approval"] = approval
    scan["scanner"] = SCANNER_NAME
    scan["version"] = SCANNER_VERSION
    scan["scanned_at"] = utc_now_iso()
    scan["scripts"] = normalize_script_descriptors(scan.get("scripts"))
    scan.setdefault("review_required", "new-findings")
    record.status = "staged"
    record.security_findings = [finding.to_dict() for finding in findings]
    record.security_scan = scan
    return record


# ---------------------------------------------------------------------------
# Payload-bound review approval
# ---------------------------------------------------------------------------

_APPROVAL_FIELDS: Final[tuple[str, ...]] = (
    "summary",
    "body",
    "entities",
    "categories",
    "metadata",
    "trigger",
    "findings",
    "scanner",
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def normalize_script_descriptors(raw: object) -> list[dict[str, Any]]:
    """Normalize persisted script identity/presence/content metadata.

    Descriptors never contain script bytes: only the scope-relative identity,
    presence, and a SHA-256 of the redacted content. Structural errors (for
    example a symlink escaping the scope) are retained as a stable code.
    """
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        identity = str(item.get("identity") or "").strip()
        if not identity:
            continue
        sha_value = item.get("sha256")
        descriptor: dict[str, Any] = {
            "identity": identity,
            "present": bool(item.get("present", True)),
            "sha256": str(sha_value) if isinstance(sha_value, str) and sha_value else None,
        }
        error = item.get("error")
        if isinstance(error, str) and error:
            descriptor["error"] = error
        out.append(descriptor)
    out.sort(key=lambda item: (item["identity"], item["present"], item["sha256"] or ""))
    return out


def _finding_tuples(findings: Sequence[Mapping[str, Any] | SecurityFinding]) -> list[list[str]]:
    normalized = normalize_findings(findings)
    return sorted([[item.code, item.severity, item.field] for item in normalized])


def _record_field_hashes(record: MemoryRecord) -> dict[str, str]:
    """Stable hashes of the reviewed payload fields (no telemetry, no paths)."""
    return {
        "summary": _sha256_text(_canonical_json(record.summary or "")),
        "body": _sha256_text(_canonical_json(record.body or "")),
        "entities": _sha256_text(
            _canonical_json(sorted({str(entity) for entity in (record.entities or [])}))
        ),
        "categories": _sha256_text(
            _canonical_json(sorted({str(c) for c in (record.categories or [])}))
        ),
        "metadata": _sha256_text(_canonical_json(record.metadata or {})),
        "trigger": _sha256_text(_canonical_json(record.trigger)),
        "findings": _sha256_text(_canonical_json(_finding_tuples(record.security_findings))),
        "scanner": _sha256_text(_canonical_json([SCANNER_NAME, SCANNER_VERSION])),
    }


def record_payload_fingerprint(record: MemoryRecord) -> str:
    """Fingerprint of the record payload a reviewer approved.

    Excludes timestamps, versions, counters, provenance and filesystem
    location, so ordinary telemetry updates, rebuilds and scope relocation do
    not invalidate an approval.
    """
    return _sha256_text(_canonical_json(_record_field_hashes(record)))


def bundle_payload_fingerprint(record: MemoryRecord, scripts: object = None) -> str:
    """Fingerprint of the record payload plus its reviewed script bundle."""
    descriptors = normalize_script_descriptors(
        scripts if scripts is not None else (record.security_scan or {}).get("scripts")
    )
    return _sha256_text(
        _canonical_json(
            {
                "record": record_payload_fingerprint(record),
                "scripts": descriptors,
            }
        )
    )


def bind_payload_approval(record: MemoryRecord, scripts: object = None) -> None:
    """Record an explicit approval bound to the current payload and scripts.

    This is the existing review convention, not proof that a human identity was
    authenticated: the local filesystem owner can always edit these fields.
    """
    scan = dict(record.security_scan or {})
    descriptors = normalize_script_descriptors(
        scripts if scripts is not None else scan.get("scripts")
    )
    field_hashes = _record_field_hashes(record)
    scan["scanner"] = SCANNER_NAME
    scan["version"] = SCANNER_VERSION
    scan["scanned_at"] = utc_now_iso()
    scan["scripts"] = descriptors
    scan["approval"] = {
        "payload_fingerprint": _sha256_text(
            _canonical_json(
                {
                    "record": _sha256_text(_canonical_json(field_hashes)),
                    "scripts": descriptors,
                }
            )
        ),
        "record_fingerprint": _sha256_text(_canonical_json(field_hashes)),
        "field_hashes": field_hashes,
        "scanner": SCANNER_NAME,
        "version": SCANNER_VERSION,
        "approved_at": utc_now_iso(),
        "review": "explicit",
    }
    scan.pop("review_required", None)
    scan.pop("changed_fields", None)
    record.security_scan = scan


def payload_approval_matches(record: MemoryRecord, scripts: object = None) -> bool:
    """True when the record's approval still covers its current payload."""
    approval = (record.security_scan or {}).get("approval")
    if not isinstance(approval, Mapping):
        return False
    if approval.get("scanner") != SCANNER_NAME or approval.get("version") != SCANNER_VERSION:
        return False
    current_record = record_payload_fingerprint(record)
    if approval.get("record_fingerprint") != current_record:
        return False
    expected = approval.get("payload_fingerprint")
    current_bundle = bundle_payload_fingerprint(record, scripts)
    return isinstance(expected, str) and expected == current_bundle


def has_current_payload_approval(record: MemoryRecord, scripts: object = None) -> bool:
    """Public alias used by ingress paths to preserve unchanged approvals."""
    return payload_approval_matches(record, scripts)


def invalidate_payload_approval(
    record: MemoryRecord,
    reason: str = "payload-changed",
    *,
    changed_fields: Sequence[str] | None = None,
) -> list[str]:
    """Clear a stale approval and record why renewed review is required.

    The previous approval is retained under ``last_approval`` for inspection;
    only content-free hashes and finding codes are stored.
    """
    scan = dict(record.security_scan or {})
    approval = scan.pop("approval", None)
    changed: list[str] = []
    if isinstance(approval, Mapping):
        scan["last_approval"] = dict(approval)
        previous_hashes = approval.get("field_hashes")
        if isinstance(previous_hashes, Mapping):
            current = _record_field_hashes(record)
            for field in _APPROVAL_FIELDS:
                if previous_hashes.get(field) != current[field]:
                    changed.append(field)
    for field in changed_fields or ():
        if field not in changed:
            changed.append(field)
    scan["scanner"] = SCANNER_NAME
    scan["version"] = SCANNER_VERSION
    scan["review_required"] = reason
    if changed:
        scan["changed_fields"] = changed
    record.security_scan = scan
    return changed


def set_script_snapshot(record: MemoryRecord, scripts: object) -> None:
    """Attach script identity/presence/content hashes without approving them."""
    scan = dict(record.security_scan or {})
    scan["scanner"] = SCANNER_NAME
    scan["version"] = SCANNER_VERSION
    scan["scanned_at"] = utc_now_iso()
    scan["scripts"] = normalize_script_descriptors(scripts)
    record.security_scan = scan


def enforce_payload_approval(record: MemoryRecord) -> bool:
    """Apply payload-bound review rules before a record is persisted.

    Returns ``True`` when the record was restaged because its previously
    approved payload meaningfully changed. Legacy verified records that carry
    current findings but no payload approval are backfilled so unchanged
    approvals survive this transition.
    """
    approval = (record.security_scan or {}).get("approval")
    if isinstance(approval, Mapping):
        if record.status == "staged":
            invalidate_payload_approval(record, "review-required")
            return False
        if payload_approval_matches(record):
            return False
        invalidate_payload_approval(record, "payload-changed")
        record.status = "staged"
        record.security_findings = [finding.to_dict() for finding in scan_record(record)]
        return True
    if record.security_findings and record.status != "staged" and has_current_scan(record):
        # Pre-existing explicit approval from the earlier ingress milestone:
        # bind it to the current payload once, without restaging unchanged
        # records (otherwise every rebuild would demand a new review).
        bind_payload_approval(record)
    return False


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
