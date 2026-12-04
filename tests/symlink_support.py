"""Shared skip marker for tests that create symbolic links.

Windows accounts without the symlink privilege (Developer Mode disabled and a
non-elevated shell) cannot create symlinks at all; those hosts skip the
affected cases instead of reporting false failures. Every other platform, and
any privileged Windows run, executes them normally.
"""

from __future__ import annotations

import os
import tempfile

import pytest


def symlinks_supported() -> bool:
    """Report whether this account may create a symbolic link."""
    try:
        with tempfile.TemporaryDirectory(prefix="symlink-support-") as directory:
            os.symlink("target", os.path.join(directory, "link"))
    except (OSError, NotImplementedError):
        return False
    return True


requires_symlinks = pytest.mark.skipif(
    not symlinks_supported(),
    reason="this account cannot create symbolic links (enable Windows Developer Mode)",
)
