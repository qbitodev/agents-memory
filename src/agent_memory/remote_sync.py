"""Git-based multi-machine sync of a scope's canonical Markdown memories."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agent_memory._fsio import write_text_lf
from agent_memory.config import DEFAULT_GITIGNORE, ensure_scope_layout
from agent_memory.store import ScopeStore

#: Identity used for sync commits when the machine has no git user configured.
FALLBACK_GIT_NAME = "agent-memory"
FALLBACK_GIT_EMAIL = "agent-memory@localhost"

#: What git prints when it has no identity to sign a commit with, across
#: versions and platforms.
_GIT_IDENTITY_MARKERS = (
    "author identity unknown",
    "please tell me who you are",
    "unable to auto-detect email address",
    "empty ident name",
)


def _missing_git_identity(stderr: str) -> bool:
    """True when a failed ``git commit`` failed only because of a missing identity."""
    lowered = stderr.lower()
    return any(marker in lowered for marker in _GIT_IDENTITY_MARKERS)


def remote_sync(
    store: ScopeStore,
    remote: str = "origin",
    branch: str | None = None,
    remote_url: str | None = None,
    init: bool = False,
    pull: bool = True,
    push: bool = True,
    message: str | None = None,
) -> dict[str, Any]:
    """Synchronize canonical Markdown memories across machines via Git and rebuild SQLite."""
    scope_dir = store.scope_dir

    def _git(
        *args: str, cwd: Path = scope_dir, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=env,
        )

    top_proc = _git("rev-parse", "--show-toplevel")
    if top_proc.returncode != 0:
        if not init:
            return {
                "ok": False,
                "scope": store.scope,
                "scope_dir": str(scope_dir),
                "error": "not_a_git_repo",
            }
        init_proc = _git("init", "-b", branch or "main")
        if init_proc.returncode != 0:
            init_proc = _git("init")
        if init_proc.returncode != 0:
            return {
                "ok": False,
                "scope": store.scope,
                "scope_dir": str(scope_dir),
                "error": "git_init_failed",
                "detail": init_proc.stderr.strip(),
            }
        initialized = True
        top_proc = _git("rev-parse", "--show-toplevel")
        if top_proc.returncode != 0:
            return {
                "ok": False,
                "scope": store.scope,
                "scope_dir": str(scope_dir),
                "error": "not_a_git_repo",
            }
    else:
        initialized = False
    repo_root = Path(top_proc.stdout.strip()).resolve()

    gitignore = scope_dir / ".gitignore"
    if not gitignore.exists():
        write_text_lf(gitignore, DEFAULT_GITIGNORE)

    if remote_url:
        has_rem = _git("remote", "get-url", "--", remote, cwd=repo_root).returncode == 0
        rem_cmd = ("remote", "set-url" if has_rem else "add", remote, remote_url)
        rem_proc = _git(*rem_cmd, cwd=repo_root)
        if rem_proc.returncode != 0:
            return {
                "ok": False,
                "scope": store.scope,
                "scope_dir": str(scope_dir),
                "error": "remote_config_failed",
                "detail": rem_proc.stderr.strip(),
            }

    has_remote = _git("remote", "get-url", "--", remote, cwd=repo_root).returncode == 0
    branch_name = branch
    if not branch_name:
        sym_proc = _git("symbolic-ref", "--short", "HEAD", cwd=repo_root)
        branch_name = (
            sym_proc.stdout.strip()
            if sym_proc.returncode == 0 and sym_proc.stdout.strip()
            else "main"
        )

    has_head = _git("rev-parse", "--verify", "HEAD", cwd=repo_root).returncode == 0
    stage_paths = [
        str(p)
        for p in (scope_dir / "memories", scope_dir / "config.yaml", scope_dir / ".gitignore")
        if p.exists()
    ]

    def _git_error(error: str, detail: str) -> dict[str, Any]:
        return {
            "ok": False,
            "scope": store.scope,
            "scope_dir": str(scope_dir),
            "error": error,
            "detail": detail.strip(),
        }

    def _first_checkout(target_branch: str) -> dict[str, Any] | None:
        index_proc = _git("rev-parse", "--git-path", "index", cwd=repo_root)
        if index_proc.returncode != 0:
            return _git_error("pull_failed", index_proc.stderr)
        index_path = repo_root / index_proc.stdout.rstrip("\n")
        index_lock = index_path.with_name(index_path.name + ".lock")
        try:
            index_lock.touch(exist_ok=False)
        except OSError as exc:
            return _git_error("stage_failed", str(exc))
        try:
            with TemporaryDirectory(dir=index_path.parent) as temp_dir:
                temp_index = Path(temp_dir) / "index"
                if index_path.exists():
                    shutil.copyfile(index_path, temp_index)
                env = {**os.environ, "GIT_INDEX_FILE": str(temp_index)}

                def _first_git(*args: str) -> subprocess.CompletedProcess[str]:
                    return _git(*args, cwd=repo_root, env=env)

                if stage_paths:
                    unstaged = _first_git("diff", "--name-only", "--", *stage_paths)
                    if unstaged.returncode != 0 or unstaged.stdout:
                        return _git_error(
                            "pull_conflict",
                            unstaged.stderr
                            or f"Local files differ from their staged versions:\n{unstaged.stdout.strip()}",
                        )
                    add_proc = _first_git("add", "--", *stage_paths)
                    if add_proc.returncode != 0:
                        return _git_error("stage_failed", add_proc.stderr)

                defaults = ensure_scope_layout(Path(temp_dir) / "defaults", is_project=True)
                pristine = []
                for rel_path in ("memories/core.md", "config.yaml", ".gitignore"):
                    path = scope_dir / rel_path
                    if (
                        path.is_file()
                        and not path.is_symlink()
                        and not path.stat().st_mode & 0o111
                        and path.read_bytes() == (defaults / rel_path).read_bytes()
                    ):
                        repo_path = path.relative_to(repo_root).as_posix()
                        entry = _first_git("ls-tree", "FETCH_HEAD", "--", repo_path)
                        if entry.stdout.startswith("100644 blob "):
                            pristine.append(repo_path)

                if pristine:
                    # Accept remote versions of generated placeholders in the index,
                    # but update the files only after checkout has checked for conflicts.
                    restore_proc = _first_git(
                        "restore", "--source=FETCH_HEAD", "--staged", "--", *pristine
                    )
                    if restore_proc.returncode != 0:
                        return _git_error("pull_failed", restore_proc.stderr)

                co_proc = _first_git(
                    "checkout",
                    "--no-overwrite-ignore",
                    "-b",
                    target_branch,
                    "FETCH_HEAD",
                )
                checkout_failed = co_proc.returncode != 0
                if (
                    checkout_failed
                    and _first_git("rev-parse", "--verify", "--quiet", "HEAD").returncode != 0
                ):
                    return _git_error("pull_conflict", co_proc.stderr)
                # A post-checkout hook can fail after Git has moved HEAD.
                # Finish installing the matching index before surfacing that error.
                if pristine:
                    restore_proc = _first_git("restore", "--worktree", "--", *pristine)
                    if restore_proc.returncode != 0:
                        return _git_error("pull_failed", restore_proc.stderr)
                ignored = _first_git(
                    "ls-files",
                    "--cached",
                    "--ignored",
                    "--exclude-standard",
                    "-z",
                    "--",
                    *stage_paths,
                )
                if ignored.returncode != 0:
                    return _git_error("stage_failed", ignored.stderr)
                if ignored.stdout:
                    additions = _first_git(
                        "diff",
                        "--cached",
                        "--name-only",
                        "--diff-filter=A",
                        "-z",
                        "--",
                        *stage_paths,
                    )
                    excluded = sorted(
                        set(ignored.stdout.rstrip("\0").split("\0"))
                        & set(additions.stdout.rstrip("\0").split("\0"))
                    )
                    unstaged_ignored = (
                        _first_git(
                            "--literal-pathspecs",
                            "restore",
                            "--staged",
                            "--",
                            *excluded,
                        )
                        if additions.returncode == 0 and excluded
                        else additions
                    )
                    if unstaged_ignored.returncode != 0:
                        return _git_error("stage_failed", unstaged_ignored.stderr)
                temp_index.replace(index_path)
                if checkout_failed:
                    return _git_error("pull_failed", co_proc.stderr)
        finally:
            index_lock.unlink()
        return None

    pulled = False
    if pull and has_remote and not has_head:
        ls_proc = _git("ls-remote", "--heads", "--", remote, branch_name, cwd=repo_root)
        if ls_proc.returncode != 0:
            return {
                "ok": False,
                "scope": store.scope,
                "scope_dir": str(scope_dir),
                "error": "pull_failed",
                "detail": ls_proc.stderr.strip(),
            }
        if ls_proc.stdout.strip():
            fetch_proc = _git("fetch", "--", remote, branch_name, cwd=repo_root)
            if fetch_proc.returncode != 0:
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "pull_failed",
                    "detail": fetch_proc.stderr.strip(),
                }
            checkout_error = _first_checkout(branch_name)
            if checkout_error is not None:
                return checkout_error
            has_head = True
            pulled = True
    elif pull and has_remote:
        # A non-initial pull rebases onto the remote; tracked local changes
        # would be stashed or conflict, so refuse before touching anything.
        status_proc = _git("status", "--porcelain", "--untracked-files=no", cwd=repo_root)
        if status_proc.returncode != 0:
            return {
                "ok": False,
                "scope": store.scope,
                "scope_dir": str(scope_dir),
                "error": "pull_failed",
                "detail": status_proc.stderr.strip(),
            }
        if status_proc.stdout.strip():
            return {
                "ok": False,
                "scope": store.scope,
                "scope_dir": str(scope_dir),
                "error": "dirty_worktree",
                "detail": "Commit or stash tracked changes before remote sync.",
                "changes": status_proc.stdout.splitlines(),
            }

    if stage_paths and not pulled:
        add_proc = _git("add", "--", *stage_paths, cwd=repo_root)
        if add_proc.returncode != 0:
            return _git_error("stage_failed", add_proc.stderr)

    committed = False
    if stage_paths:
        diff_proc = _git("diff", "--cached", "--quiet", "--", *stage_paths, cwd=repo_root)
        if diff_proc.returncode == 1:
            commit_msg = message or f"chore(memory): sync {store.scope} memories"
            commit_proc = _git("commit", "-m", commit_msg, "--", *stage_paths, cwd=repo_root)
            if commit_proc.returncode != 0 and _missing_git_identity(commit_proc.stderr):
                # A fresh machine — a CI runner, a container, a new laptop —
                # has no user.name/user.email, and git refuses to commit. The
                # sync commit is machine-generated either way, so sign it as
                # agent-memory rather than fail the whole sync.
                commit_proc = _git(
                    "-c",
                    f"user.name={FALLBACK_GIT_NAME}",
                    "-c",
                    f"user.email={FALLBACK_GIT_EMAIL}",
                    "commit",
                    "-m",
                    commit_msg,
                    "--",
                    *stage_paths,
                    cwd=repo_root,
                )
            if commit_proc.returncode != 0:
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "commit_failed",
                    "detail": commit_proc.stderr.strip(),
                }
            committed = True
            has_head = True

    if pull and has_remote and not pulled:
        ls_proc = _git("ls-remote", "--heads", "--", remote, branch_name, cwd=repo_root)
        if ls_proc.returncode != 0:
            return {
                "ok": False,
                "scope": store.scope,
                "scope_dir": str(scope_dir),
                "error": "pull_failed",
                "detail": ls_proc.stderr.strip(),
            }
        if ls_proc.stdout.strip():
            pull_proc = _git("pull", "--rebase", "--", remote, branch_name, cwd=repo_root)
            if pull_proc.returncode != 0:
                _git("rebase", "--abort", cwd=repo_root)
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "pull_conflict",
                    "detail": (pull_proc.stderr or pull_proc.stdout).strip(),
                }
            pulled = True

    sync_stats = store.sync(rebuild=True)

    pushed = False
    if push and has_remote and has_head:
        push_proc = _git("push", "-u", "--", remote, f"HEAD:{branch_name}", cwd=repo_root)
        if push_proc.returncode != 0:
            return {
                "ok": False,
                "scope": store.scope,
                "scope_dir": str(scope_dir),
                "error": "push_failed",
                "detail": push_proc.stderr.strip(),
                "sync": sync_stats,
            }
        pushed = True

    return {
        "ok": True,
        "scope": store.scope,
        "scope_dir": str(scope_dir),
        "repo_root": str(repo_root),
        "remote": remote if has_remote else None,
        "branch": branch_name,
        "initialized": initialized,
        "committed": committed,
        "pulled": pulled,
        "pushed": pushed,
        "sync": sync_stats,
    }
