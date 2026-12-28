"""Text file writes that produce the same bytes on every operating system.

Python opens text files in "universal newlines" mode: reads accept ``\\n``,
``\\r\\n`` and ``\\r``, but *writes* translate ``\\n`` to ``os.linesep``. On
Windows that silently turned every canonical Markdown record, ``core.md`` and
skill file into CRLF, so the same memory had different bytes — and therefore a
different ``file_index.sha256`` — depending on which machine wrote it. A store
shared through git (``remote_sync``) then churned: Linux wrote LF, Windows
wrote CRLF, and each pass re-indexed the other's files.

Every text write in the package goes through this module so the canonical
store is byte-identical across Linux, macOS and Windows.
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

TEXT_ENCODING = "utf-8"
#: The one line ending the canonical store uses, on every platform.
LINE_ENDING = "\n"

#: ``os.replace`` on Windows fails with ``PermissionError`` while another
#: process (an editor, a virus scanner, a search indexer) holds the target
#: open. POSIX renames never fail that way, so only Windows needs the retry.
_REPLACE_ATTEMPTS = 5
_REPLACE_DELAY_SECONDS = 0.02


def write_text_lf(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` as UTF-8 with LF line endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding=TEXT_ENCODING, newline=LINE_ENDING) as handle:
        handle.write(content)


def replace_atomic(tmp_path: str | Path, path: Path) -> None:
    """``os.replace`` with a bounded retry for Windows file-lock contention."""
    last: OSError | None = None
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError as exc:  # pragma: no cover - Windows contention
            last = exc
            if attempt + 1 < _REPLACE_ATTEMPTS:
                time.sleep(_REPLACE_DELAY_SECONDS * (attempt + 1))
    if last is not None:  # pragma: no cover - only reached on persistent contention
        raise last


def atomic_write_text(
    path: Path,
    content: str,
    *,
    mode: int | None = None,
    fsync: bool = False,
) -> None:
    """Write ``content`` to ``path`` atomically, as UTF-8 with LF line endings.

    The temporary file lives in the destination directory so the final rename
    stays on one filesystem, and a half-written file is never visible at
    ``path``. ``fsync`` is opt-in: canonical records want it, derived caches
    (skill sidecars, exported reports) do not pay for it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=TEXT_ENCODING, newline=LINE_ENDING) as handle:
            handle.write(content)
            if fsync:
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    # Some filesystems and some Windows setups do not support
                    # fsync on a regular file; the rename is still atomic.
                    pass
        if mode is not None:
            try:
                os.chmod(tmp_name, mode)
            except OSError:  # pragma: no cover - Windows only flips the read-only bit
                pass
        replace_atomic(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
