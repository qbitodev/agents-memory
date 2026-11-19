"""Transcript-driven memory consolidation and lifecycle management (Tier 1/2/3 extraction, L0-L3 gating)."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from agent_memory.config import ExtractorConfig, RetrievalConfig, load_config
from agent_memory.core_ownership import append_core_bullet, summary_in_core_md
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

MergeThresholds = tuple[float, float]


def _redaction_module() -> Any:
    from agent_memory import redaction as redaction_module

    return redaction_module


def _redact(text: str) -> str:
    try:
        return str(_redaction_module().redact_secrets(text))
    except Exception:
        return text


def _redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return _redact(value)
    if isinstance(value, list):
        return [_redact_obj(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _redact_obj(v) for k, v in value.items()}
    return value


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


def _turn_text(turn: dict[str, Any]) -> str:
    """Flatten a transcript turn into comparable text."""
    role = str(turn.get("role", ""))
    content = turn.get("content")
    if isinstance(content, list):
        parts = [
            item["text"]
            if isinstance(item, dict) and isinstance(item.get("text"), str)
            else item["content"]
            if isinstance(item, dict) and isinstance(item.get("content"), str)
            else item
            if isinstance(item, str)
            else ""
            for item in content
        ]
        content = "\n".join(p for p in parts if p)
    elif not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, sort_keys=True)
    text = f"{role}: {content}"
    for call in turn.get("tool_calls") or []:
        if isinstance(call, dict):
            text += "\n" + json.dumps(call, ensure_ascii=False, sort_keys=True)
    return text


# ---------------------------------------------------------------------------
# Transcript capture (Tier 0)
# ---------------------------------------------------------------------------


def append_transcript(
    scope_dir: Path,
    session_id: str,
    turn: int,
    role: str,
    content: str,
    tool_calls: list[dict[str, Any]] | None = None,
) -> Path:
    """Append a redacted JSONL turn to ``transcripts/<session_id>.jsonl``."""
    scope_dir = Path(scope_dir)
    transcripts_dir = scope_dir / "transcripts"
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    path = transcripts_dir / f"{session_id}.jsonl"
    entry: dict[str, Any] = {
        "session_id": session_id,
        "turn": int(turn),
        "role": role,
        "content": _redact(content),
        "created_at": utc_now_iso(),
    }
    if tool_calls:
        entry["tool_calls"] = [
            _redact(json.dumps(call, ensure_ascii=False)) if not isinstance(call, dict) else call
            for call in tool_calls
        ]
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return path


append_transcript_turn = append_transcript


def _read_jsonl_file(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    turns: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                turns.append(parsed)
    turns.sort(key=lambda t: (t.get("turn") is None, t.get("turn")))
    return turns


def read_transcript(scope_dir: Path, session_id: str) -> list[dict[str, Any]]:
    """Read all turns of a session transcript (missing file -> empty list)."""
    return _read_jsonl_file(Path(scope_dir) / "transcripts" / f"{session_id}.jsonl")


def _parse_anchor_range(anchor: str | None, turn: int, max_turn: int) -> tuple[int, int]:
    nums = [int(x) for x in re.findall(r"\d+", str(anchor or ""))]
    if len(nums) >= 2:
        return min(nums[0], nums[1]), max(nums[0], nums[1])
    if len(nums) == 1:
        return nums[0], nums[0]
    if turn > 0:
        return turn, turn
    return 0, max_turn


def drill_down_transcript(
    store: Any, memory_id: str, context_turns: int = 2
) -> dict[str, Any] | None:
    """Resolve an L1-L3 memory back to its redacted L0 transcript turns and context window."""
    record = _get_active(store, memory_id)
    if record is None:
        return None
    scope_dir = Path(store.scope_dir)
    primary_sid = str(getattr(record.source, "session_id", "") or "manual")
    primary_turn = int(getattr(record.source, "turn", 0) or 0)
    primary_path = getattr(record.source, "transcript_path", None)
    primary_anchor = getattr(record.source, "transcript_anchor", None)

    candidates: list[tuple[str, str | None, str | None]] = [
        (primary_sid, str(primary_anchor) if primary_anchor else None, primary_path)
    ]
    for prov in record.extra_provenance or []:
        if not isinstance(prov, dict):
            continue
        p_sid = prov.get("session_id") or prov.get("merged_session_id")
        p_anchor = prov.get("transcript_anchor")
        p_path = prov.get("transcript_path")
        if p_anchor and not primary_anchor:
            primary_anchor = str(p_anchor)
        if p_path and not primary_path:
            primary_path = str(p_path)
        if p_sid:
            candidates.append(
                (str(p_sid), str(p_anchor) if p_anchor else None, str(p_path) if p_path else None)
            )

    chosen_sid = primary_sid
    chosen_anchor: str | None = str(primary_anchor) if primary_anchor else None
    all_turns: list[dict[str, Any]] = []
    for sid, cand_anchor, cand_path in candidates:
        turns = read_transcript(scope_dir, sid)
        if not turns:
            turns = _read_jsonl_file(scope_dir / "transcripts" / "archive" / f"{sid}.jsonl")
        if not turns and (cand_path or primary_path):
            raw_p = Path(str(cand_path or primary_path))
            turns = _read_jsonl_file(raw_p if raw_p.is_file() else (scope_dir / raw_p))
        if turns:
            chosen_sid = sid
            chosen_anchor = cand_anchor or chosen_anchor
            all_turns = turns
            break

    has_zero_anchor = bool(chosen_anchor and re.search(r"(?:^|\D)0(?:\D|$)", chosen_anchor))
    base_idx = 0 if has_zero_anchor else 1
    normalized_turns: list[dict[str, Any]] = []
    for idx, t in enumerate(all_turns):
        if isinstance(t.get("turn"), (int, float)):
            normalized_turns.append(t)
        else:
            normalized_turns.append({"turn": idx + base_idx, **t})
    all_turns = normalized_turns

    max_turn = max((int(t.get("turn", idx)) for idx, t in enumerate(all_turns)), default=0)
    start, end = _parse_anchor_range(chosen_anchor, primary_turn, max_turn)
    ctx = max(0, int(context_turns))
    win_start, win_end = max(0, start - ctx), end + ctx
    matched = [
        t
        for t in all_turns
        if isinstance(t.get("turn"), (int, float)) and win_start <= int(t["turn"]) <= win_end
    ]
    if not matched:
        matched = all_turns[:20]
    return {
        "memory_id": record.id,
        "summary": record.summary,
        "level": record.level,
        "session_id": chosen_sid,
        "transcript_anchor": chosen_anchor,
        "turn_range": [win_start, win_end],
        "turns": [_redact_obj(t) for t in matched],
        "total_session_turns": len(all_turns),
    }


# ---------------------------------------------------------------------------
# Tier 1: agent-driven MCP extraction prompt + schema
# ---------------------------------------------------------------------------


_EXTRACTION_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "agent-memory-extraction",
    "type": "object",
    "required": ["atoms", "open_loops", "telemetry"],
    "additionalProperties": False,
    "properties": {
        "atoms": {
            "type": "array",
            "maxItems": 10,
            "description": "Durable memory atoms extracted from the session so far (<=10).",
            "items": {
                "type": "object",
                "required": ["type", "summary"],
                "additionalProperties": False,
                "properties": {
                    "type": {"type": "string", "enum": ["semantic", "episodic", "procedural"]},
                    "summary": {"type": "string", "maxLength": 220},
                    "body": {"type": "string"},
                    "confidence": {
                        "type": "string",
                        "enum": ["user-stated", "agent-inferred", "verified"],
                    },
                    "entities": {"type": "array", "items": {"type": "string"}},
                    "scope": {"type": "string", "enum": ["global", "project"]},
                    "trigger": {"type": "object"},
                    "contradicts_id": {"type": ["string", "null"]},
                    "transcript_anchor": {"type": ["string", "null"]},
                },
            },
        },
        "open_loops": {"type": "array", "items": {"type": "string"}},
        "telemetry": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["memory_id", "label"],
                "properties": {
                    "memory_id": {"type": "string"},
                    "label": {"type": "string", "enum": ["used", "ignored", "harmful"]},
                    "reason": {"type": ["string", "null"]},
                },
            },
        },
    },
}


def get_extraction_prompt_and_schema(
    transcript_turns: list[dict[str, Any]],
    injected_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Build the Tier 1 (MCP) extraction prompt + JSON schema for the active agent."""
    rendered_turns = "\n".join(
        f"### turn {index}\n{_turn_text(turn).strip()}"
        for index, turn in enumerate(transcript_turns or [], start=1)
    )
    if not rendered_turns.strip():
        rendered_turns = "(no transcript turns captured yet)"

    instructions = (
        "You are the memory-extraction agent for an agent-memory system.\n"
        "Review the session transcript below and extract DURABLE knowledge that will help future\n"
        "sessions on this repository. Prefer signal over volume: most turns yield 0-3 atoms.\n"
        "\n"
        "Rules:\n"
        "1. Return ONLY a single JSON object matching the provided schema. No prose, no fences.\n"
        "2. Extract at most 10 atoms (`atoms`). Skip ephemeral state (current todo lists,\n"
        "   in-flight diffs, console output) that will not be true next week.\n"
        "3. Atom types: `semantic` (facts/conventions/preferences), `episodic`\n"
        "   (what happened in this session, error/resolution pairs), `procedural`\n"
        "   (repeating how-to that could become a skill; include a `trigger` fingerprint).\n"
        '4. Set `confidence: "user-stated"` only when the human said it directly; use\n'
        '   `"agent-inferred"` otherwise. Never invent `verified`.\n'
        "5. Use structured entities (`repo:<name>`, `path:<path>`, `symbol:<name>`,\n"
        "   `error:<message>`, `tool:<name>`, `topic:<name>`).\n"
        "6. If an atom contradicts a memory that was injected this session, set `contradicts_id`\n"
        "   to that memory's id.\n"
        "7. `open_loops`: unfinished work or open questions worth surfacing at the next\n"
        "   session start (<=5).\n"
        "8. `telemetry`: for each injected memory you actually used, ignored, or found harmful,\n"
        "   emit {memory_id, label, reason}. Omit memories you did not see.\n"
    )
    if injected_ids:
        instructions += (
            f"\nMemories injected into this session (ids): {', '.join(injected_ids)}\n"
            "Reference these ids in `telemetry` and `contradicts_id`.\n"
        )

    return {
        "instructions": instructions,
        "schema": _EXTRACTION_SCHEMA,
        "transcript": rendered_turns,
        "injected_ids": list(injected_ids or []),
    }


# ---------------------------------------------------------------------------
# Tier 2/3 + deterministic fallback extraction
# ---------------------------------------------------------------------------


def _coerce_atoms(parsed: Any) -> list[CandidateAtom]:
    items: Any
    if isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, dict):
        items = parsed.get("atoms")
    else:
        items = None
    if not isinstance(items, list):
        return []
    atoms: list[CandidateAtom] = []
    for item in items[:10]:
        if not isinstance(item, dict):
            continue
        summary = str(item.get("summary", "")).strip()
        if not summary:
            continue
        atom_type = item.get("type", "semantic")
        if atom_type not in ("semantic", "episodic", "procedural"):
            atom_type = "semantic"
        confidence = item.get("confidence", "agent-inferred")
        if confidence not in ("user-stated", "agent-inferred", "verified"):
            confidence = "agent-inferred"
        scope = item.get("scope", "project")
        if scope not in ("global", "project"):
            scope = "project"
        trigger = item.get("trigger")
        if trigger is not None and not isinstance(trigger, dict):
            trigger = None
        raw_anchor = item.get("transcript_anchor")
        transcript_anchor = str(raw_anchor).strip() if raw_anchor else None
        atoms.append(
            CandidateAtom(
                type=atom_type,
                summary=summary,
                body=str(item.get("body", "") or "").strip(),
                confidence=confidence,
                entities=[str(e) for e in (item.get("entities") or [])],
                scope=scope,
                trigger=trigger,
                contradicts_id=item.get("contradicts_id"),
                transcript_anchor=transcript_anchor,
            )
        )
    return atoms


def _extract_cli(command: str, prompt: str) -> dict[str, Any] | None:
    try:
        # security: allow SHELL_TRUE -- command comes from operator-controlled
        # config.yaml (cli_command, e.g. "claude -p --model haiku") and is
        # intentionally a shell string so users can compose pipes/args.
        completed = subprocess.run(
            command,
            shell=True,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return _safe_json(completed.stdout)


def _extract_api(config: ExtractorConfig, prompt: str) -> dict[str, Any] | None:
    base = config.api_base_url
    if not base:
        return None
    api_key = os.environ.get(config.api_key_env, "") if config.api_key_env else ""
    payload = json.dumps(
        {
            "model": config.api_model,
            "messages": [
                {
                    "role": "system",
                    "content": "You are a memory extraction assistant. Reply with JSON only.",
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, TimeoutError):
        return None
    outer = _safe_json(raw)
    if outer is None:
        return None
    if isinstance(outer, dict):
        choices = outer.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, dict):
                message = first.get("message")
                if isinstance(message, dict):
                    content = message.get("content")
                    if isinstance(content, str):
                        return _safe_json(content)
    return outer


def _safe_json(text: str) -> dict[str, Any] | None:
    candidate = text.strip()
    if not candidate:
        return None
    try:
        loaded = json.loads(candidate)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", candidate, flags=re.DOTALL)
        if not match:
            return None
        try:
            loaded = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return loaded if isinstance(loaded, dict) else None


_PREFERENCE_RE = re.compile(
    r"(?:(?:i|we)\s+(?:prefer|always|never|usually|like|hate|want|use)\b|"
    r"(?:please\s+)?\b(?:always|never|prefer|use)\s+[A-Za-z0-9_`.\-/]{2,})",
    flags=re.IGNORECASE,
)
_NEGATED_PREFERENCE_RE = re.compile(
    r"\b(?:i\s+don'?t\s+know|not\s+sure\s+whether)\b", flags=re.IGNORECASE
)
_TODO_RE = re.compile(r"\b(TODO|FIXME|XXX|HACK)\b[:\s(]", flags=re.IGNORECASE)
_ERROR_RE = re.compile(
    r"(?:(?:^|\n|\s)(?:[A-Za-z0-9_]*error|traceback|exception|failure)[:\s][^\n]{3,200})",
    flags=re.IGNORECASE,
)
_DECISION_RE = re.compile(
    r"\b(?:decided|decision|we\s+(?:should|will|agreed)|let'?s\s+go\s+with|"
    r"going\s+with|ruling\s+out|settled\s+on)\b",
    flags=re.IGNORECASE,
)
_CODE_ENTITY_RE = re.compile(
    r"(?:^|[\s(\"'`])(repo:[A-Za-z0-9_.\-/]+|path:[A-Za-z0-9_./\-]+|symbol:[A-Za-z0-9_.\-]+|error:[A-Za-z0-9_.\- ]{1,80}|tool:[A-Za-z0-9_.\-]+|topic:[A-Za-z0-9_.\- ]{1,60})",
    flags=re.IGNORECASE,
)
_COMMAND_ENTITY_RE = re.compile(r"`([a-z][a-z0-9_\-]{1,30}(?:\s+[a-z0-9_\-]{1,20})?)`")


def _entities_from_text(text: str) -> list[str]:
    found = [m.strip().lower() for m in _CODE_ENTITY_RE.findall(text)]
    for match in _COMMAND_ENTITY_RE.finditer(text):
        found.append(f"cmd:{match.group(1).split()[0]}")
    return list(dict.fromkeys(found))


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text.strip())
    return [part.strip() for part in parts if part.strip()]


def _heuristic_atoms(transcript_turns: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic fallback: user preferences, resolved errors, decisions, open TODOs."""
    atoms: list[CandidateAtom] = []
    open_loops: list[str] = []
    turns_list = [t for t in (transcript_turns or []) if isinstance(t, dict)]

    for idx, turn in enumerate(turns_list):
        if isinstance(turn.get("atom"), dict):
            atoms.extend(_coerce_atoms([turn["atom"]]))
        elif isinstance(turn.get("atoms"), list):
            atoms.extend(_coerce_atoms(turn["atoms"]))
        role = str(turn.get("role", ""))
        text = _turn_text(turn)
        if not text.strip():
            continue

        is_user = role.lower() in ("user", "human")
        if is_user or role.lower() == "assistant":
            for sentence in _split_sentences(text):
                clean = re.sub(
                    r"^(?:user|human|assistant|tool|system):\s*", "", sentence, flags=re.I
                )
                if _PREFERENCE_RE.search(clean) and not _NEGATED_PREFERENCE_RE.search(clean):
                    summary = re.sub(r"\s+", " ", clean if not is_user else sentence).strip()[:200]
                    if not any(a.summary.lower() == summary.lower() for a in atoms):
                        atoms.append(
                            CandidateAtom(
                                type="semantic",
                                summary=summary,
                                body="Extracted from statement in transcript.",
                                confidence="user-stated" if is_user else "agent-inferred",
                                entities=_entities_from_text(summary),
                            )
                        )

        for match in _TODO_RE.finditer(text):
            start = max(0, match.start() - 80)
            snippet = re.sub(r"\s+", " ", text[start : match.end() + 140]).strip()
            if snippet and snippet not in open_loops:
                open_loops.append(snippet[:250])
        if role.lower() == "assistant":
            stripped = text.strip()
            if (
                stripped.endswith("?")
                and "question" not in stripped.lower()
                and len(stripped) < 200
            ):
                proposal = re.sub(r"\s+", " ", stripped).strip()
                if proposal not in open_loops:
                    open_loops.append(proposal)

        lowered = text.lower()
        next_text = _turn_text(turns_list[idx + 1]) if idx + 1 < len(turns_list) else ""
        if (
            "error" in lowered
            or "traceback" in lowered
            or "failed" in lowered
            or "exception" in lowered
        ):
            for error_match in _ERROR_RE.finditer(text):
                error_text = re.sub(r"\s+", " ", error_match.group(0)).strip()[:220]
                if not error_text:
                    continue
                window = (
                    text[max(0, error_match.end()) : error_match.end() + 400]
                    + "\n"
                    + next_text[:400]
                )
                resolutions = re.findall(
                    r"(?:(?:fix(?:ed)?|resolved?|solved?|solution|workaround|root\s+cause)[:\s]+|->\s*)([^\n]{5,200})",
                    window,
                    flags=re.IGNORECASE,
                )
                if not resolutions:
                    continue
                resolution = re.sub(r"\s+", " ", resolutions[0]).strip()
                summary = f"Resolved error: {error_text}"
                if any(a.summary.lower() == summary.lower() for a in atoms):
                    continue
                atoms.append(
                    CandidateAtom(
                        type="episodic",
                        summary=summary,
                        body=f"Resolution: {resolution}",
                        confidence="agent-inferred",
                        entities=[e for e in _entities_from_text(error_text + " " + resolution)],
                    )
                )

        if _DECISION_RE.search(text):
            for sentence in _split_sentences(text):
                if not _DECISION_RE.search(sentence):
                    continue
                summary = re.sub(r"\s+", " ", sentence).strip()[:200]
                if not summary or any(a.summary.lower() == summary.lower() for a in atoms):
                    continue
                atoms.append(
                    CandidateAtom(
                        type="semantic",
                        summary=f"Decision: {summary}",
                        body=f"Decided during session. Context: {summary}",
                        confidence="agent-inferred",
                        entities=_entities_from_text(sentence),
                    )
                )

    return {
        "atoms": atoms,
        "open_loops": open_loops[:5],
        "telemetry": [],
        "mode": "heuristic",
    }


_fallback_extract = _heuristic_atoms


def _prompt_from_config(config: ExtractorConfig, transcript_turns: list[dict[str, Any]]) -> str:
    bundle = get_extraction_prompt_and_schema(transcript_turns)
    return (
        f"{bundle['instructions']}\n\n"
        "Reply with a single JSON object matching this schema:\n"
        f"{json.dumps(bundle['schema'], ensure_ascii=False, indent=2)}\n\n"
        "Transcript:\n"
        f"{bundle['transcript']}\n"
    )


def _config_of(config: ExtractorConfig | None) -> ExtractorConfig:
    return config if config is not None else ExtractorConfig()


def extract_atoms_fallback(
    transcript_turns: list[dict[str, Any]],
    config: ExtractorConfig | None = None,
) -> dict[str, Any]:
    """Extract atoms via Tier 2 (CLI subprocess), Tier 3 (HTTP API), or deterministic heuristics.

    Tier selection follows the higher of the two reliability tiers available at call time;
    external tiers are only attempted when configured, and any failure falls through to the
    next tier rather than raising, so consolidation always returns atoms offline.
    """
    cfg = _config_of(config)
    transcript = list(transcript_turns or [])

    if cfg.cli_command:
        prompt = _prompt_from_config(cfg, transcript)
        parsed = _extract_cli(cfg.cli_command, prompt)
        result = _coerce_result(parsed)
        if result is not None:
            result["mode"] = "cli"
            result["fallbacks"] = []
            return result

    if cfg.api_base_url:
        prompt = _prompt_from_config(cfg, transcript)
        parsed = _extract_api(cfg, prompt)
        result = _coerce_result(parsed)
        if result is not None:
            result["mode"] = "api"
            result["fallbacks"] = []
            return result

    heuristic = _heuristic_atoms(transcript)
    heuristic["fallbacks"] = ["heuristic"]
    return heuristic


def _coerce_result(parsed: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize a parsed external response; None if it carries no usable atoms."""
    if not isinstance(parsed, dict):
        return None
    if not isinstance(parsed.get("atoms"), list) and not isinstance(parsed.get("open_loops"), list):
        return None
    open_loops = parsed.get("open_loops")
    if open_loops is None:
        open_loops = []
    if not isinstance(open_loops, list):
        open_loops = []
    telemetry = parsed.get("telemetry")
    if not isinstance(telemetry, list):
        telemetry = []
    return {
        "atoms": _coerce_atoms(parsed.get("atoms")),
        "open_loops": [str(item) for item in open_loops],
        "telemetry": _coerce_telemetry(telemetry),
    }


def _coerce_telemetry(items: list[Any]) -> list[TelemetryItem]:
    out: list[TelemetryItem] = []
    for item in items:
        if isinstance(item, TelemetryItem):
            out.append(item)
            continue
        if not isinstance(item, dict):
            continue
        memory_id = str(item.get("memory_id") or item.get("id") or "").strip()
        if not memory_id:
            continue
        label = item.get("label") or item.get("outcome")
        if label not in ("used", "ignored", "harmful"):
            continue
        out.append(TelemetryItem(memory_id=memory_id, label=label, reason=item.get("reason")))
    return out


# ---------------------------------------------------------------------------
# Ingestion: L0 -> L1 -> L2 -> L3 gates
# ---------------------------------------------------------------------------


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
) -> dict[str, Any]:
    """Apply the L0 -> L1 -> L2 -> L3 gate rules to extracted atoms.

    Every atom is scanned before it can merge into a good record, supersede a
    predecessor, or append to ``core.md``. Scanner-positive atoms are written
    as staged quarantine records with stable finding codes; they are reported
    in both ``staged`` (so existing callers see them pending) and
    ``quarantined``. ``trust`` describes the extraction origin and defaults to
    ``transcript`` because atoms come from session text, never direct input.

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

    normalized_atoms: list[CandidateAtom] = []
    for atom in atoms or []:
        if isinstance(atom, CandidateAtom):
            normalized_atoms.append(atom)
            continue
        if isinstance(atom, dict):
            normalized_atoms.extend(_coerce_atoms([atom]))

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
) -> dict[str, Any]:
    """Apply session-end recall feedback: used / ignored / harmful."""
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


# ---------------------------------------------------------------------------
# Dispute / review / GC / import
# ---------------------------------------------------------------------------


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
                store.archive_record(record.id)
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
    by_type: dict[str, list[MemoryRecord]] = {}
    for record in records:
        if record.status not in ("archived", "staged") and not record.superseded_by:
            by_type.setdefault(record.type, []).append(record)
    for group in by_type.values():
        for index, record in enumerate(group):
            if record.superseded_by or record.status == "archived":
                continue
            for other in group[index + 1 :]:
                if other.superseded_by or other.status == "archived":
                    continue
                findings = scan_record(record) or scan_record(other)
                if findings:
                    victim = other if scan_record(other) else record
                    apply_quarantine(victim, findings)
                    try:
                        store.upsert_record(victim)
                        quarantined += 1
                    except Exception:
                        pass
                    continue
                try:
                    jaccard = embeddings.jaccard_similarity(
                        record.content, list(record.entities), other.content, list(other.entities)
                    )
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
                    if (victim.body or "").strip() and victim.summary not in (keeper.body or ""):
                        keeper.body = (
                            (keeper.body or "").strip() + "\n" + (victim.body or "").strip()
                        )
                    try:
                        store.upsert_record(keeper)
                        store.archive_record(victim.id, superseded_by=keeper.id)
                        merged += 1
                    except Exception:
                        pass
    return merged, quarantined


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


_IMPORTABLE_DOCS = ("README.md", "CONTRIBUTING.md", "AGENTS.md", "CLAUDE.md")


def import_docs(store: Any, repo_root: Path) -> list[MemoryRecord]:
    """Cold-start importer: seeded memories from canonical repo docs and ADRs."""
    root = Path(repo_root)
    imported: list[MemoryRecord] = []
    if not root.is_dir():
        return imported
    candidates: list[tuple[str, Path]] = [
        (name, root / name) for name in _IMPORTABLE_DOCS if (root / name).is_file()
    ]
    adr_dir = root / "docs" / "adr"
    if adr_dir.is_dir():
        candidates.extend((f"docs/adr/{p.name}", p) for p in sorted(adr_dir.glob("*.md")))
    for rel, path in candidates:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not raw.strip():
            continue
        title, summary, body = _summarize_doc(_strip_frontmatter(raw), rel)
        if not summary:
            continue
        record = MemoryRecord(
            id=generate_memory_id(),
            type="semantic",
            summary=summary,
            body=body,
            level="L1",
            status="verified",
            scope="project",
            entities=[f"path:{rel}"] + _entities_from_text(title + "\n" + body)[:8],
            source=MemorySource(agent="cli", session_id="import", trust="untrusted"),
            ttl_policy="permanent",
            extra_provenance=[
                {
                    "imported_from": str(path),
                    "imported_at": utc_now_iso(),
                    "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                }
            ],
        )
        findings = scan_record(record)
        if findings:
            apply_quarantine(record, findings)
        try:
            imported.append(store.upsert_record(record))
        except Exception:
            continue
    return imported


def _strip_frontmatter(text: str) -> str:
    stripped = text.lstrip()
    if stripped.startswith("---"):
        parts = stripped.split("\n---", 1)
        if len(parts) == 2:
            return parts[1].lstrip("\n")
    return text


def _summarize_doc(text: str, rel: str) -> tuple[str, str, str]:
    lines = [line for line in text.splitlines() if line.strip()]
    title = next((ln.lstrip("#").strip() for ln in lines if ln.strip().startswith("#")), "")
    if not title:
        title = Path(rel).stem.replace("_", " ").replace("-", " ").strip() or rel
    summary = f"Project doc ({rel}): {title}".strip()
    h_idx = next((idx for idx, ln in enumerate(lines) if ln.strip().startswith("#")), 0)
    body = "\n".join(ln for ln in lines[h_idx + 1 :] if not ln.strip().startswith("<!--")).strip()
    return title, summary[:220], (body or title)[:2000]


def _extract_block_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict):
                btype = blk.get("type", "")
                if btype in ("text", "input_text", "output_text") or "text" in blk:
                    parts.append(str(blk.get("text", "")))
                elif btype == "tool_use":
                    parts.append(
                        f"tool_use:{blk.get('name', '')} {json.dumps(blk.get('input', {}))}"
                    )
                elif btype == "tool_result":
                    parts.append(f"tool_result:{_extract_block_text(blk.get('content', ''))}")
        return "\n".join(p for p in parts if p)
    return str(content or "")


def _normalize_transcript_line(entry: dict[str, Any], next_turn: int) -> list[dict[str, Any]]:
    tags: dict[str, Any] = {k: entry[k] for k in ("atom", "atoms") if k in entry}
    msg = entry.get("message") if isinstance(entry.get("message"), dict) else None
    if msg is not None:
        role = str(msg.get("role") or entry.get("type") or "user")
        text = _extract_block_text(msg.get("content", ""))
        return (
            [{"turn": int(entry.get("turn", next_turn)), "role": role, "content": text, **tags}]
            if text
            else []
        )
    if "tool" in entry and ("command" in entry or "output" in entry):
        text = f"tool:{entry.get('tool', '')} cmd:{entry.get('command', '')} exit:{entry.get('exit_code', '')} {entry.get('output', '')}".strip()
        return [
            {"turn": int(entry.get("turn", next_turn)), "role": "tool", "content": text, **tags}
        ]
    if "role" in entry or "content" in entry:
        return [
            {
                "turn": int(entry.get("turn", next_turn)),
                "role": str(entry.get("role") or entry.get("type") or "user"),
                "content": _extract_block_text(entry.get("content", "")),
                **tags,
            }
        ]
    out: list[dict[str, Any]] = []
    for role_key in ("user", "assistant", "tool"):
        if role_key in entry and entry[role_key]:
            out.append(
                {
                    "turn": int(entry.get("turn", next_turn + len(out))),
                    "role": role_key,
                    "content": _extract_block_text(entry[role_key]),
                    **tags,
                }
            )
    return out


def import_transcripts(
    store: Any,
    source_paths: Sequence[Path | str] | None = None,
    max_sessions: int = 20,
    embedding_provider: Any = None,
    agent: str = "transcript-import",
) -> dict[str, Any]:
    """Cold-start importer: ingest past JSONL session transcripts into L0 -> L1/L2 memory."""
    scope_dir = Path(store.scope_dir)
    l0_dir = (scope_dir / "transcripts").resolve()
    files: list[Path] = []
    for raw in list(source_paths) if source_paths else [l0_dir]:
        p = Path(raw)
        if p.is_file() and p.suffix == ".jsonl":
            files.append(p)
        elif p.is_dir():
            files.extend(f for f in p.rglob("*.jsonl") if f.is_file())
    seen: set[Path] = set()
    unique: list[Path] = []
    for f in sorted(files, key=lambda x: x.stat().st_mtime if x.exists() else 0.0, reverse=True):
        if f.resolve() not in seen:
            seen.add(f.resolve())
            unique.append(f)

    scanned = total_created = total_merged = total_staged = total_quarantined = 0
    imported_ids: list[str] = []
    for fpath in unique[: max(1, int(max_sessions))]:
        scanned += 1
        turns: list[dict[str, Any]] = []
        for entry in _read_jsonl_file(fpath):
            turns.extend(_normalize_transcript_line(entry, len(turns) + 1))
        if not turns:
            continue
        in_l0 = fpath.resolve().parent == l0_dir
        sid = fpath.stem if in_l0 else f"import_{fpath.stem}"
        if not in_l0:
            for idx, t in enumerate(turns, start=1):
                append_transcript_turn(
                    scope_dir,
                    sid,
                    int(t.get("turn", idx)),
                    role=str(t.get("role", "user")),
                    content=str(t.get("content", "")),
                )
        extracted = extract_atoms_fallback(turns)
        ingested = ingest_extracted_atoms(
            store,
            session_id=sid,
            atoms=extracted.get("atoms", []),
            open_loops=extracted.get("open_loops", []),
            embedding_provider=embedding_provider,
            agent=agent,
            trust="transcript",
        )
        total_created += len(ingested.get("created", []))
        total_merged += len(ingested.get("merged", []))
        total_staged += len(ingested.get("staged", []))
        total_quarantined += len(ingested.get("quarantined", []))
        imported_ids.append(sid)

    return {
        "sessions_scanned": scanned,
        "sessions_imported": len(imported_ids),
        "created": total_created,
        "merged": total_merged,
        "staged": total_staged,
        "quarantined": total_quarantined,
        "session_ids": imported_ids,
    }


# ---------------------------------------------------------------------------
# Async consolidation queue (Stop-hook path)
# ---------------------------------------------------------------------------

#: Durable queue directory, relative to the scope directory. The queue lives
#: inside the scope so a project and a global vault never share jobs.
QUEUE_DIRNAME = "queue"
#: Job payload filename for one queued consolidation request.
JOB_SUFFIX = ".json"


def queue_dir(scope_dir: Path | str) -> Path:
    """Return the durable consolidation queue directory for one scope."""
    return Path(scope_dir) / QUEUE_DIRNAME


def _job_path(scope_dir: Path | str, session_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(session_id)) or "session"
    return queue_dir(scope_dir) / f"{safe}{JOB_SUFFIX}"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


def enqueue_consolidation(
    scope_dir: Path | str,
    session_id: str,
    *,
    agent: str = "hook",
    scope: str = "project",
    cwd: Path | str | None = None,
    project_dir: Path | str | None = None,
    global_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Write one durable consolidation job and return its queue descriptor.

    The job is intentionally *durable*: it is a JSON file on disk, so a hook
    process that exits immediately still leaves the request recoverable by the
    detached worker (or by a later session). Writing the job never extracts or
    ingests anything, which is what keeps the Stop hook fast.
    """
    path = _job_path(scope_dir, session_id)
    job = {
        "session_id": str(session_id),
        "agent": str(agent or "hook"),
        "scope": str(scope or "project"),
        "queued_at": utc_now_iso(),
        "status": "queued",
    }
    if cwd is not None:
        job["cwd"] = str(cwd)
    if project_dir is not None:
        job["project_dir"] = str(project_dir)
    if global_dir is not None:
        job["global_dir"] = str(global_dir)
    _atomic_write_json(path, job)
    return {
        "session_id": job["session_id"],
        "status": "queued",
        "queued_at": job["queued_at"],
        "job_path": str(path),
    }


def list_queued_consolidations(scope_dir: Path | str) -> list[dict[str, Any]]:
    """Return the pending consolidation jobs of one scope, oldest first."""
    directory = queue_dir(scope_dir)
    if not directory.is_dir():
        return []
    jobs: list[dict[str, Any]] = []
    for path in sorted(directory.glob(f"*{JOB_SUFFIX}")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict):
            jobs.append(payload)
    jobs.sort(key=lambda item: str(item.get("queued_at") or ""))
    return jobs


def _clear_queued_consolidation(scope_dir: Path | str, session_id: str) -> None:
    """Remove the queue entry for one session (best effort)."""
    path = _job_path(scope_dir, session_id)
    with suppress(OSError):
        path.unlink()


def run_queued_consolidation(
    scope_dir: Path | str,
    session_id: str,
    *,
    agent: str = "hook",
    scope: str = "project",
    embedding_provider: Any = None,
) -> dict[str, Any]:
    """Run one queued consolidation job in the current process.

    Reads the session transcript, extracts atoms with the configured fallback
    tiers and ingests them through the normal L0 -> L1 -> L2 -> L3 gates.
    Returns the ingestion summary; failures are reported, never raised, so a
    detached worker cannot crash the hook that spawned it.
    """
    from agent_memory.store import ScopeStore

    scope_path = Path(scope_dir)
    try:
        store = ScopeStore(
            scope_path,
            scope="global" if scope == "global" else "project",
            is_project=scope != "global",
            embedding_provider=embedding_provider,
        )
        turns = read_transcript(scope_path, session_id)
        if not turns:
            _clear_queued_consolidation(scope_path, session_id)
            return {
                "session_id": session_id,
                "status": "skipped",
                "reason": "no_transcript",
                "created": [],
                "merged": [],
                "staged": [],
            }
        extracted = extract_atoms_fallback(turns)
        ingested = ingest_extracted_atoms(
            store,
            session_id=session_id,
            atoms=extracted.get("atoms") or [],
            open_loops=extracted.get("open_loops") or [],
            embedding_provider=embedding_provider,
            agent=agent,
            trust="transcript",
        )
        _clear_queued_consolidation(scope_path, session_id)
        return {
            "session_id": session_id,
            "status": "consolidated",
            "created": list(ingested.get("created") or []),
            "merged": list(ingested.get("merged") or []),
            "staged": list(ingested.get("staged") or []),
            "quarantined": list(ingested.get("quarantined") or []),
        }
    except Exception as exc:  # pragma: no cover - defensive worker boundary
        return {
            "session_id": session_id,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
        }


def _worker_scope_dir(job: dict[str, Any]) -> Path:
    """Resolve the scope directory a queued job belongs to."""
    scope = str(job.get("scope") or "project")
    if scope == "global":
        raw = job.get("global_dir")
        if raw:
            return Path(str(raw))
        config = load_config(cwd=job.get("cwd"))
        return Path(config.global_dir)
    raw = job.get("project_dir")
    if raw:
        return Path(str(raw))
    config = load_config(cwd=job.get("cwd"))
    if config.project_dir is not None:
        return Path(config.project_dir)
    return Path(config.global_dir)


def process_consolidation_queue(cwd: Path | str | None = None) -> dict[str, Any]:
    """Drain every pending consolidation job of the resolved scopes.

    This is the body of the detached worker. It is intentionally importable so
    the CLI can run it in-process for tests, while the Stop hook spawns it as
    a detached subprocess.
    """
    config = load_config(cwd=cwd)
    scope_dirs: list[Path] = []
    if config.project_dir is not None:
        scope_dirs.append(Path(config.project_dir))
    scope_dirs.append(Path(config.global_dir))

    processed: list[dict[str, Any]] = []
    for scope_path in scope_dirs:
        for job in list_queued_consolidations(scope_path):
            session_id = str(job.get("session_id") or "")
            if not session_id:
                continue
            processed.append(
                run_queued_consolidation(
                    scope_path,
                    session_id,
                    agent=str(job.get("agent") or "hook"),
                    scope=str(job.get("scope") or "project"),
                )
            )
    return {
        "ok": True,
        "processed": len(processed),
        "results": processed,
    }


def _main(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(prog="agent-memory-consolidate-worker")
        parser.add_argument("--cwd", type=str, default=None)
        parser.add_argument("--scope-dir", type=str, default=None)
        parser.add_argument("--session-id", type=str, default=None)
        parser.add_argument("--scope", choices=["project", "global"], default="project")
        args = parser.parse_args(argv)

        if args.scope_dir and args.session_id:
            result = run_queued_consolidation(
                Path(args.scope_dir),
                args.session_id,
                agent="hook-async",
                scope=args.scope,
            )
        else:
            result = process_consolidation_queue(cwd=args.cwd)
        print(json.dumps(result, indent=2, default=str))
        return 0
    except Exception as exc:
        try:
            from agent_memory.logging import capture_exception

            capture_exception(exc, operation="consolidate.worker")
        except Exception:
            pass
        raise


if __name__ == "__main__":
    sys.exit(_main())
