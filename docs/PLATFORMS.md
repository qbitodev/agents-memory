# Supported platforms

agent-memory runs on **Linux, macOS and Windows**. The store is the same on all
three: Markdown files are UTF-8 with LF endings, the index keys them by
POSIX-style relative paths, and nothing in the package branches on the platform
except where the operating system forces it (locking, process detach, shell
quoting, file names).

## Matrix

| | Linux | macOS | Windows |
|---|---|---|---|
| Python 3.11 / 3.12 / 3.13 | yes | yes | yes |
| `memory` CLI, MCP stdio server | yes | yes | yes |
| Lifecycle hooks (`memory hook <event>`) | yes | yes | yes |
| Quality gate | `./scripts/check_all.sh` | `./scripts/check_all.sh` | `pwsh ./scripts/check_all.ps1` (or the `.sh` under Git Bash) |
| Optional `[vectors]` extra | wheels | wheels | wheels |
| Symlink containment tests | run | run | run when the account may create symlinks |

## Verified

| Date | Host | OS | Python | Result |
|---|---|---|---|---|
| 2026-12-28 | rivendell | Ubuntu 26.04.1 LTS, Linux 7.0.0 x86_64 | 3.11 / 3.12 / 3.13 | self-hosted CI: full gate + pytest on 3.11 and 3.13, all green |
| 2026-12-28 | mac mini | macOS 27.2, Darwin 27.2.0 arm64 | 3.12.16 | `pytest`: 455 passed, 0 skipped, 47 s |
| 2026-12-28 | workstation | Windows 11 (10.0.26300) x86_64 | 3.12.16 | `check_all.ps1` and `check_all.sh` (Git Bash): 443 passed, 9 skipped, 261 s |
| 2026-12-28 | GitHub-hosted | `windows-latest`, `macos-latest` | 3.12 | `platforms.yml`: both jobs green |

The nine Windows skips are the tests that need a symlink (Windows needs
Developer Mode or an elevated account) plus the POSIX permission-bit check;
they run on Linux and macOS.

The per-push gate runs on self-hosted runners
(`.github/workflows/quality-gate.yml`); the cross-platform job set runs on
GitHub-hosted `windows-latest` and `macos-latest` on demand and weekly
(`.github/workflows/platforms.yml`).

## What the package does per platform

| Concern | POSIX (Linux, macOS) | Windows |
|---|---|---|
| Scope mutation lock | `fcntl.flock(LOCK_EX \| LOCK_NB)` | `msvcrt.locking` plus an in-process thread lock |
| Detached consolidation worker | `start_new_session=True` | `DETACHED_PROCESS \| CREATE_NEW_PROCESS_GROUP` |
| Hook command quoting | `shlex.quote` | double quotes (cmd.exe and PowerShell treat `'` literally) |
| Atomic replace | `os.replace` | `os.replace`, retried while another process holds the target open |
| Agent config directory | `~/.config/<agent>` | `%APPDATA%\<agent>` where the agent says so (Devin) |

## Machine prerequisites

- **Python 3.11–3.13** (3.12 is what CI runs) and `pip` or `uv`. SQLite with
  FTS5 ships with Python, so there is no daemon, container or compiler.
- **`git` on `PATH`** only for `memory remote-sync`. A machine with no
  `user.name`/`user.email` still syncs: the commit falls back to
  `agent-memory <agent-memory@localhost>` instead of failing.

## Invariants that make one store portable

1. **Canonical bytes are LF and UTF-8 everywhere.** Python's text mode writes
   `os.linesep` as the newline, which turned every record into CRLF on Windows
   and changed its `file_index.sha256`. All text writes go through
   [`_fsio.py`](../src/agent_memory/_fsio.py), which pins the line ending and
   the encoding. A store shared through git (`memory sync-remote`) therefore
   does not churn when a Windows and a POSIX machine take turns.
2. **Indexed paths are POSIX relative paths** (`memories/semantic/x.md`), never
   `os.sep`-joined, so an index built on one OS reads the same on another.
3. **File names are safe on every filesystem.** Record ids are ASCII
   (`mem_<hex>`); skill slugs are `[a-z0-9-]` and a slug that collides with a
   Windows device name (`CON`, `NUL`, `COM1`, …) gains a `-skill` suffix
   instead of failing to write.
4. **Writes are atomic**: a temp file in the destination directory, then a
   rename. A half-written record is never visible, and a reader on any OS sees
   either the old file or the new one.

## Known limits

- **Windows `MAX_PATH` (260 characters).** A scope nested deeper than that
  needs long-path support enabled in Windows; the engine does not add `\\?\`
  prefixes.
- **Case-insensitive filesystems** (APFS by default, NTFS always): two records
  whose paths differ only by case cannot coexist. The engine never generates
  such a pair (ids are lowercase hex, slugs lowercase), but a hand-created
  `Memories/Semantic/X.md` is indexed under the case on disk.
- **Symlinks on Windows** need Developer Mode or an elevated account. The
  containment tests that create links skip there instead of reporting a false
  failure; they run on POSIX and on privileged Windows hosts.
- **Latency numbers are hardware-bound.** The quality targets in `memory eval`
  are deterministic; the p95 budget in `benchmarks/results/scorecard.md` was
  measured on one machine (see the provenance line in that file).
