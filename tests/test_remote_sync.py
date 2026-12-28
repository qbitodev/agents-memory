"""Round-trip Git-backed global memory across isolated scopes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from tests.invariants import assert_memory_invariants

from agent_memory.config import DEFAULT_GITIGNORE
from agent_memory.engine import MemoryEngine


def test_remote_sync_git_multi_machine_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Multi-machine git sync via `memory remote-sync`: init, commit, push, pull, and SQLite rebuild."""
    from agent_memory import cli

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


def test_first_remote_sync_keeps_checkout_index_when_hook_fails(tmp_path: Path) -> None:
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
    remote = MemoryEngine(cwd=tmp_path, global_dir=tmp_path / "vault-a")
    local = MemoryEngine(cwd=tmp_path, global_dir=tmp_path / "vault-b")
    remote.add("Keep the remote record checked out", type="episodic", scope="global")
    core = remote.global_store.read_core_md() + "- Remote rule\n"
    remote.global_store.write_core_md(core)
    (remote.global_store.scope_dir / ".gitignore").write_text(
        DEFAULT_GITIGNORE + "memories/semantic/*.md\n", encoding="utf-8"
    )
    local.add("Keep the excluded record private", type="semantic", scope="global")
    seeded = remote.remote_sync(init=True, remote_url=str(bare_remote))
    assert seeded["ok"] and seeded["pushed"]

    local_dir = local.global_store.scope_dir
    git = ["git", "-C", str(local_dir)]
    subprocess.run([*git, "init", "-b", "main"], check=True, capture_output=True)
    hook = local_dir / ".git" / "hooks" / "post-checkout"
    (local_dir / "draft.txt").write_text("Already staged by the user\n", encoding="utf-8")
    subprocess.run([*git, "add", "draft.txt"], check=True, capture_output=True)
    hook.write_text(
        '#!/bin/sh\n[ "$3" = 1 ] || exit 0\necho hook-rejected >&2\nexit 1\n', encoding="utf-8"
    )
    hook.chmod(0o755)

    result = local.remote_sync(remote_url=str(bare_remote), push=False)

    assert result["ok"] is False and "hook-rejected" in result["detail"]
    staged = subprocess.run(
        [*git, "diff", "--cached", "--name-status", "HEAD"], check=True, capture_output=True
    )
    assert staged.stdout.splitlines() == [b"A\tdraft.txt"]
    assert local.global_store.read_core_md() == core
    assert result["error"] == "pull_failed"
    local.sync()
    assert_memory_invariants(local)


def test_remote_sync_rejects_dirty_tracked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An initial pull must not overwrite tracked files with incoming remote content."""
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
    eng_a = MemoryEngine(cwd=proj_a, global_dir=tmp_path / "global_a", project_dir=None)
    eng_a.add("Memory from the remote machine", scope="global")
    remote_work = eng_a.global_store.scope_dir / "memories" / "semantic" / "remote-work.md"
    remote_work.write_text("remote semantic memory\n", encoding="utf-8")
    remote_core = eng_a.global_store.scope_dir / "memories" / "core.md"
    remote_core.write_text("remote core memory\n", encoding="utf-8")
    assert (
        eng_a.remote_sync(
            scope="global",
            init=True,
            remote_url=str(bare_remote),
            branch="main",
        )["ok"]
        is True
    )

    global_b = tmp_path / "global_b"
    # Simulate an existing checkout before constructing the engine.
    tracked = global_b / "memories" / "semantic" / "local-work.md"
    tracked.parent.mkdir(parents=True, exist_ok=True)
    tracked.write_text("local uncommitted tracked work\n", encoding="utf-8")
    git = ["git", "-C", str(global_b)]
    subprocess.run([*git, "init", "-b", "main"], check=True, capture_output=True, text=True)
    subprocess.run([*git, "add", "--", str(tracked)], check=True, capture_output=True, text=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "local",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    tracked.write_text("local uncommitted tracked work, edited\n", encoding="utf-8")
    local_core = global_b / "memories" / "core.md"
    local_core.write_text("local uncommitted core memory\n", encoding="utf-8")
    head_before = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout
    original_run = subprocess.run
    git_calls: list[list[str]] = []

    def record_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        command = list(args[0]) if args and isinstance(args[0], list) else []
        if command[:1] == ["git"]:
            git_calls.append(command)
        return original_run(*args, **kwargs)  # type: ignore[arg-type,no-any-return]

    monkeypatch.setattr(subprocess, "run", record_run)
    from agent_memory.engine import MemoryEngine

    eng_b = MemoryEngine(cwd=proj_a, global_dir=global_b, project_dir=None)
    result = eng_b.remote_sync(
        scope="global", remote_url=str(bare_remote), branch="main", init=True
    )

    assert result["ok"] is False
    assert result["error"] == "dirty_worktree"
    assert tracked.read_text(encoding="utf-8") == "local uncommitted tracked work, edited\n"
    assert local_core.read_text(encoding="utf-8") == "local uncommitted core memory\n"
    assert not (global_b / "memories" / "semantic" / "remote-work.md").exists()
    head_after = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout
    assert head_after == head_before
    assert not any(call[1:2] == ["fetch"] for call in git_calls)
    assert not any(call[1:2] in (["checkout"], ["switch"]) for call in git_calls)


@pytest.mark.parametrize("failed_git_command", ["fetch", "checkout"])
def test_remote_sync_restores_local_files_after_initial_checkout_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_git_command: str
) -> None:
    """A failed initial fetch/switch must not strand moved local memories."""
    from agent_memory.engine import MemoryEngine

    bare_remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True, text=True
    )
    remote_source = tmp_path / "remote_source"
    subprocess.run(
        ["git", "init", "-b", "main", str(remote_source)],
        check=True,
        capture_output=True,
        text=True,
    )
    (remote_source / "remote.md").write_text("remote memory\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(remote_source), "add", "--", "remote.md"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(remote_source),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "remote",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "-C", str(remote_source), "push", str(bare_remote), "main"],
        check=True,
        capture_output=True,
        text=True,
    )

    proj = tmp_path / "proj"
    proj.mkdir()
    global_dir = tmp_path / "global"
    engine = MemoryEngine(cwd=proj, global_dir=global_dir, project_dir=None)
    engine.add("Local memory must survive a failed remote checkout", scope="global")
    local_memory = next((global_dir / "memories" / "semantic").glob("*.md"))
    local_contents = local_memory.read_bytes()
    local_config = global_dir / "config.yaml"
    local_config.write_text("retrieval:\n  limit: 17\n", encoding="utf-8")

    original_run = subprocess.run

    def fail_one_git_command(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        command = list(args[0]) if args and isinstance(args[0], list) else []
        if command[:1] == ["git"] and failed_git_command in command:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="injected failure")
        return original_run(*args, **kwargs)  # type: ignore[arg-type,no-any-return]

    monkeypatch.setattr(subprocess, "run", fail_one_git_command)
    result = engine.remote_sync(
        scope="global", init=True, remote_url=str(bare_remote), branch="main"
    )

    assert result["ok"] is False
    # A failed fetch surfaces as pull_failed; a failed checkout that leaves HEAD
    # unborn is reported as a pull conflict (the temp index was never installed).
    assert result["error"] == ("pull_failed" if failed_git_command == "fetch" else "pull_conflict")
    assert "injected failure" in result["detail"]
    assert local_memory.read_bytes() == local_contents
    assert local_config.read_text(encoding="utf-8") == "retrieval:\n  limit: 17\n"
    assert not (global_dir / "remote.md").exists()


def test_remote_sync_commits_on_a_machine_without_git_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CI runner, a container or a new laptop has no git user configured.

    git then refuses to commit ("Author identity unknown"), which failed the
    whole sync on a hosted Windows runner while passing on a developer machine
    that had a global identity. POSIX git can still fall back to the OS user
    name, so this asserts the sync succeeds either way; the Windows-only
    identity failure is covered by the marker test below.
    """
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "no-system-gitconfig"))
    for name in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "EMAIL",
    ):
        monkeypatch.delenv(name, raising=False)

    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
    engine = MemoryEngine(cwd=tmp_path, global_dir=tmp_path / "vault")
    engine.add("Sync commits work without a configured git identity", scope="global")

    result = engine.remote_sync(init=True, remote_url=str(bare_remote), branch="main")
    assert result["ok"] is True, result
    assert result["committed"] is True and result["pushed"] is True


def test_missing_git_identity_markers_are_recognized() -> None:
    """The fallback triggers only on git's identity errors, not on any failure."""
    from agent_memory.remote_sync import _missing_git_identity

    assert _missing_git_identity("Author identity unknown\n\n*** Please tell me who you are.\n")
    assert _missing_git_identity("fatal: unable to auto-detect email address (got 'x@y.(none)')")
    assert _missing_git_identity("fatal: empty ident name (for <x@y>) not allowed")
    assert not _missing_git_identity("error: could not write to .git/index")
