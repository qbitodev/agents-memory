"""L0 transcript capture and normalization."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_memory.models import (
    utc_now_iso,
)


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
