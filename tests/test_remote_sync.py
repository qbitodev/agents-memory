"""Round-trip Git-backed global memory across isolated scopes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest


def test_remote_sync_git_multi_machine_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Multi-machine git sync via `memory remote-sync`: init, commit, push, pull, and SQLite rebuild."""
    from agent_memory import cli
    from agent_memory.engine import MemoryEngine

    bare_remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", str(bare_remote)],
        check=True,
        capture_output=True,
        text=True,
    )

    proj_a = tmp_path / "proj_a"
    proj_a.mkdir()
    global_a = tmp_path / "global_a"

    eng_a = MemoryEngine(cwd=proj_a, global_dir=global_a, project_dir=proj_a / ".agent-memory")
    # Without --init on a non-git directory, remote_sync returns not_a_git_repo
    not_git = eng_a.remote_sync(scope="global")
    assert not_git["ok"] is False and not_git["error"] == "not_a_git_repo"

    rec_a = eng_a.add(
        "Prefer snake_case across all Python modules",
        type="semantic",
        scope="global",
        confidence="user-stated",
    )
    sync_a = eng_a.remote_sync(
        scope="global",
        init=True,
        remote_url=str(bare_remote),
        branch="main",
        message="feat: initial global memories from machine A",
    )
    assert sync_a["ok"] is True
    assert sync_a["initialized"] is True
    assert sync_a["committed"] is True
    assert sync_a["pushed"] is True
    assert not (global_a / "memory.db").samefile(bare_remote)

    # Machine B starts fresh, adds its own global memory, and syncs with the same bare remote
    proj_b = tmp_path / "proj_b"
    proj_b.mkdir()
    global_b = tmp_path / "global_b"
    eng_b = MemoryEngine(cwd=proj_b, global_dir=global_b, project_dir=proj_b / ".agent-memory")
    rec_b = eng_b.add(
        "Always run ruff check and mypy --strict before pushing",
        type="semantic",
        scope="global",
        confidence="user-stated",
    )

    monkeypatch.setenv("AGENT_MEMORY_CWD", str(proj_b))
    monkeypatch.setenv("AGENT_MEMORY_GLOBAL_DIR", str(global_b))
    monkeypatch.setenv("AGENT_MEMORY_PROJECT_DIR", str(proj_b / ".agent-memory"))
    capsys.readouterr()
    rc = cli.main(
        [
            "--cwd",
            str(proj_b),
            "remote-sync",
            "--scope",
            "global",
            "--init",
            "--remote-url",
            str(bare_remote),
            "--branch",
            "main",
        ]
    )
    assert rc == 0
    sync_b = json.loads(capsys.readouterr().out)
    assert sync_b["ok"] is True
    assert sync_b["pulled"] is True
    assert sync_b["committed"] is True
    assert sync_b["pushed"] is True

    # Machine B's SQLite index now contains both Machine A's and Machine B's memories
    hits_b = [r.record.id for r in eng_b.search("snake_case Python modules", scope="global")]
    assert rec_a.id in hits_b

    # Machine A pulls Machine B's new memory and rebuilds its SQLite index
    sync_a2 = eng_a.remote_sync(scope="global", branch="main")
    assert sync_a2["ok"] is True and sync_a2["pulled"] is True
    hits_a = [r.record.id for r in eng_a.search("ruff check mypy strict", scope="global")]
    assert rec_b.id in hits_a
