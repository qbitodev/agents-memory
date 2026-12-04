"""L1 extraction prompt, configured extractors and deterministic fallback."""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from agent_memory._consolidation_capture import _turn_text
from agent_memory.config import ExtractorConfig
from agent_memory.models import (
    CandidateAtom,
    TelemetryItem,
)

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
        # Shell composition is only safe when the command was selected from
        # trusted global/operator config, never project-local config.yaml.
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


def _trusted_api_url(base: str) -> str | None:
    """Return a safe completion URL, rejecting non-HTTPS and non-loopback HTTP."""
    try:
        parsed = urllib.parse.urlsplit(base)
        host = parsed.hostname
    except ValueError:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if not host:
        return None
    is_loopback = host.lower() in ("localhost", "127.0.0.1", "::1")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and is_loopback):
        return None
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path.rstrip("/") + "/chat/completions", "", "")
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never replay a transcript-bearing POST or credentials to a new target."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        del req, fp, code, msg, headers, newurl
        return None


def _extract_api(config: ExtractorConfig, prompt: str) -> dict[str, Any] | None:
    base = config.api_base_url
    if not base:
        return None
    url = _trusted_api_url(base)
    if url is None:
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
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
        },
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(_NoRedirectHandler())
        with opener.open(request, timeout=120) as response:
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
    if not cfg.trusted:
        # In-process callers can explicitly supply an operator configuration;
        # a default/project-derived config must never execute a command or send
        # the transcript to an endpoint merely because those fields are set.
        cfg = ExtractorConfig(trusted=False)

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
