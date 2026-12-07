"""Regression tests for audited filesystem, redaction, and watcher boundaries."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from agent_memory._consolidation_capture import append_transcript
from agent_memory.adapters import TranscriptWatcher
from agent_memory.consolidate import import_transcripts
from agent_memory.models import MemoryRecord, MemorySource, SessionWorkingState
from agent_memory.retrieval import check_record_staleness
from agent_memory.store import ScopeStore
from agent_memory.validation import ValidationError


def _store(tmp_path: Path) -> ScopeStore:
    return ScopeStore(tmp_path / "scope", scope="project", is_project=True)


def _record(memory_id: str = "mem_safe", **changes: object) -> MemoryRecord:
    base = MemoryRecord(
        id=memory_id,
        type="semantic",
        summary="Audited record",
        body="safe body",
        source=MemorySource(agent="test", session_id="seed"),
    )
    return replace(base, **changes)


def test_memory_id_cannot_escape_canonical_directory(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValidationError, match="memory_id"):
        store.upsert_record(_record("../../escaped"))
    assert not (tmp_path / "escaped.md").exists()


def test_transcript_session_id_cannot_escape_transcript_directory(tmp_path: Path) -> None:
    scope = tmp_path / "scope"
    scope.mkdir()
    with pytest.raises(ValidationError, match="session_id"):
        append_transcript(scope, "../../outside/transcript-victim", 1, "user", "text")
    assert not (tmp_path / "outside" / "transcript-victim.jsonl").exists()


def test_working_state_session_id_cannot_overwrite_outside_file(tmp_path: Path) -> None:
    store = _store(tmp_path)
    victim = tmp_path / "victim.json"
    victim.write_text("keep me", encoding="utf-8")
    with pytest.raises(ValidationError, match="session_id"):
        store.save_working_state(SessionWorkingState(session_id="../victim"))
    assert victim.read_text(encoding="utf-8") == "keep me"


def test_structured_tool_call_credentials_are_redacted(tmp_path: Path) -> None:
    scope = tmp_path / "scope"
    secret = "Bearer synthetic-secret-value"
    path = append_transcript(
        scope,
        "session-safe",
        1,
        "assistant",
        "running tool",
        [
            {
                "name": "fetch",
                "arguments": {
                    "Authorization": secret,
                    "value": "opaque-tool-result-1234567890",
                    "ordinary": "readable command text",
                    "basic_value": "Basic dXNlcjpwYXNz",
                    "opaque_header": "opaque-tool-result-1234567890",
                },
            }
        ],
    )
    serialized = path.read_text(encoding="utf-8")
    assert secret not in serialized
    assert "opaque-tool-result-1234567890" not in serialized
    assert "dXNlcjpwYXNz" not in serialized
    assert "readable command text" in serialized
    assert "[REDACTED]" in serialized


def test_import_rejects_symlinked_transcript_source(tmp_path: Path) -> None:
    store = _store(tmp_path)
    outside = tmp_path / "outside.jsonl"
    outside.write_text(
        json.dumps({"session_id": "safe", "role": "user", "content": "private data"}) + "\n",
        encoding="utf-8",
    )
    linked = tmp_path / "linked.jsonl"
    try:
        linked.symlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")
    result = import_transcripts(store, [linked])
    assert result["sessions_scanned"] == 0
    assert not (store.scope_dir / "transcripts" / "import_linked.jsonl").exists()


def test_record_rel_path_cannot_probe_outside_repository(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("private", encoding="utf-8")
    old = time.time() - 10_000
    import os

    os.utime(outside, (old, old))
    record = _record(
        rel_path="../outside.md",
        created_at="2000-01-01T00:00:00Z",
        entities=["path:outside.md"],
    )
    result = check_record_staleness(record, root)
    assert result["modified_paths"] == []
    # The legitimate in-repository path reference is still checked normally.
    missing = check_record_staleness(
        _record(entities=["path:missing.md"], created_at="2000-01-01T00:00:00Z"), root
    )
    assert missing["missing_paths"] == ["missing.md"]


def test_watcher_defers_partial_lines_and_keeps_byte_offsets(tmp_path: Path) -> None:
    store = _store(tmp_path)
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    transcript = watch_dir / "session.jsonl"
    first = json.dumps({"session_id": "session", "role": "user", "content": "first"}).encode()
    second = json.dumps({"session_id": "session", "role": "user", "content": "caf\u00e9"}).encode()
    transcript.write_bytes(first + b"\n" + second[:10])

    watcher = TranscriptWatcher(watch_dir, project_store=store)
    first_result = watcher.poll_once()
    assert first_result["ingested_turns"] == 1
    assert watcher._state[transcript.name]["offset"] == len(first) + 1

    with transcript.open("ab") as handle:
        handle.write(second[10:] + b"\n")
    second_result = watcher.poll_once()
    assert second_result["ingested_turns"] == 1
    assert watcher._state[transcript.name]["offset"] == transcript.stat().st_size
    assert (
        len(
            (store.scope_dir / "transcripts" / "session.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        == 2
    )


def test_watcher_rejects_traversal_identity_without_fallback(tmp_path: Path) -> None:
    store = _store(tmp_path)
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    transcript = watch_dir / "watch.jsonl"
    transcript.write_text(
        json.dumps({"session_id": "../../victim", "role": "user", "content": "text"}) + "\n",
        encoding="utf-8",
    )
    watcher = TranscriptWatcher(watch_dir, project_store=store)
    result = watcher.poll_once()
    assert result["ingested_turns"] == 0
    assert watcher._state[transcript.name].get("offset", 0) == 0
    assert not (tmp_path / "victim.jsonl").exists()
    assert not (store.scope_dir / "transcripts" / "watch.jsonl").exists()
