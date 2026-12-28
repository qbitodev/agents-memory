"""Cross-platform IO guarantees — the canonical store must not depend on the OS.

Python writes text with ``os.linesep`` as the newline, so the same record used
to land as LF on Linux and CRLF on Windows. Different bytes mean a different
``file_index.sha256``, so a store shared through git (``remote_sync``) churned
on every pass between a Windows and a POSIX machine.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_memory import _fsio
from agent_memory._fsio import LINE_ENDING, atomic_write_text, replace_atomic, write_text_lf
from agent_memory.models import (
    MemoryRecord,
    MemorySource,
    generate_memory_id,
    utc_now_iso,
)
from agent_memory.skills import create_skill
from agent_memory.store import ScopeStore

CRLF = bytes([13, 10])
MULTILINE = "first line\nsecond line\nthird line"


@pytest.fixture()
def store(tmp_path: Path):
    scope = tmp_path / ".agent-memory"
    scope.mkdir(parents=True, exist_ok=True)
    instance = ScopeStore(scope, scope="project", is_project=True)
    try:
        yield instance
    finally:
        instance.close()


def _record(body: str = MULTILINE) -> MemoryRecord:
    return MemoryRecord(
        id=generate_memory_id(),
        type="semantic",
        summary="portable io",
        body=body,
        status="provisional",
        entities=[],
        source=MemorySource(agent="test", session_id="ses_io", turn=1, confidence="user-stated"),
        created_at=utc_now_iso(),
    )


def test_canonical_record_markdown_uses_lf_everywhere(store: ScopeStore) -> None:
    record = store.upsert_record(_record())
    store.sync()
    assert record.rel_path is not None
    path = store.scope_dir / record.rel_path
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    assert raw.count(b"\n") >= 3


def test_scope_layout_files_use_lf_everywhere(store: ScopeStore) -> None:
    for relative in ("config.yaml", ".gitignore", "memories/core.md"):
        raw = (store.scope_dir / relative).read_bytes()
        assert b"\r\n" not in raw, relative


def test_skill_files_use_lf_everywhere(store: ScopeStore) -> None:
    record = create_skill(
        store,
        name="portable-skill",
        steps_markdown="# portable-skill\n1. One step.\n2. Another step.",
        trigger={"tool": "bash"},
        confidence="verified",
        check_script="#!/bin/sh\necho ok\n",
    )
    store.sync()
    assert record.rel_path is not None
    skill_dir = store.scope_dir / Path(record.rel_path).parent
    written = [p for p in skill_dir.rglob("*") if p.is_file()]
    assert written
    for path in written:
        assert b"\r\n" not in path.read_bytes(), path.name


def test_crlf_markdown_on_disk_still_indexes(store: ScopeStore) -> None:
    """A record written by another tool (CRLF) must round-trip like an LF one."""
    record = _record()
    store.upsert_record(record)
    store.sync()
    assert record.rel_path is not None
    path = store.scope_dir / record.rel_path
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))

    store.sync()
    reloaded = store.get_record(record.id)
    assert reloaded is not None
    assert reloaded.summary == "portable io"
    assert "\r" not in reloaded.body


def test_write_text_lf_ignores_platform_newline(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "file.md"
    write_text_lf(target, MULTILINE)
    raw = target.read_bytes()
    assert raw == MULTILINE.encode("utf-8")
    assert LINE_ENDING == "\n"


def test_atomic_write_replaces_content_and_leaves_no_temp_files(tmp_path: Path) -> None:
    target = tmp_path / "record.md"
    atomic_write_text(target, "one\ntwo\n")
    atomic_write_text(target, "three\nfour\n")
    assert target.read_bytes() == b"three\nfour\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["record.md"]


def test_atomic_write_is_utf8_regardless_of_locale(tmp_path: Path) -> None:
    target = tmp_path / "unicode.md"
    atomic_write_text(target, "café — naïve ✅\n")
    assert target.read_bytes() == "café — naïve ✅\n".encode()


def test_atomic_write_mode_is_applied_on_posix(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("Windows only carries the read-only bit, not POSIX permission bits")
    target = tmp_path / "script.sh"
    atomic_write_text(target, "#!/bin/sh\n", mode=0o755)
    assert target.stat().st_mode & 0o777 == 0o755


def test_replace_atomic_retries_when_the_target_is_held_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows raises PermissionError while another process holds the target."""
    source = tmp_path / "source.tmp"
    target = tmp_path / "target.md"
    source.write_bytes(b"payload")
    target.write_bytes(b"old")

    real_replace = os.replace
    calls: list[int] = []

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise PermissionError(13, "held open by another process")
        real_replace(src, dst)

    monkeypatch.setattr(_fsio.os, "replace", flaky_replace)
    monkeypatch.setattr(_fsio, "_REPLACE_DELAY_SECONDS", 0.0)
    replace_atomic(source, target)

    assert len(calls) == 2
    assert target.read_bytes() == b"payload"
    assert not source.exists()


def test_replace_atomic_gives_up_after_the_last_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.tmp"
    target = tmp_path / "target.md"
    source.write_bytes(b"payload")

    def always_busy(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise PermissionError(13, "still held open")

    monkeypatch.setattr(_fsio.os, "replace", always_busy)
    monkeypatch.setattr(_fsio, "_REPLACE_DELAY_SECONDS", 0.0)
    with pytest.raises(PermissionError):
        replace_atomic(source, target)


def test_hook_wrappers_exist_for_every_shell_and_event() -> None:
    """Each hook event ships a POSIX and a Windows wrapper, and they call the CLI."""
    hooks = Path(__file__).resolve().parents[1] / "examples" / "hooks"
    events = {
        "session_start": "session-start",
        "pre_prompt": "pre-prompt",
        "post_response": "post-response",
        "stop": "stop",
    }
    for stem, cli_event in events.items():
        posix = hooks / f"{stem}.sh"
        windows = hooks / f"{stem}.cmd"
        assert posix.is_file(), posix.name
        assert windows.is_file(), windows.name
        assert f"hook {cli_event}" in posix.read_text(encoding="utf-8")
        assert f"hook {cli_event}" in windows.read_text(encoding="utf-8")
        # The POSIX wrapper must not carry CRLF: a bash script with CRLF fails
        # with "bad interpreter" on Linux and macOS.
        assert posix.read_bytes().count(CRLF) == 0, posix.name
