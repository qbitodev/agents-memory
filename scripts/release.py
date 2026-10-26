#!/usr/bin/env python3
"""Local release automation helper (version parity check, release notes export, tag creation)."""

from __future__ import annotations

import argparse
import importlib.metadata
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from generate_release_notes import (
    collect_git_commits,
    extract_changelog_section,
    read_project_version,
    render_release_notes_from_commits,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def verify_version_parity(repo_root: Path = REPO_ROOT) -> tuple[str, list[str]]:
    """Verify source, lockfile, changelog and installed distribution metadata agree."""
    errors: list[str] = []
    pyproject_path = repo_root / "pyproject.toml"
    version = read_project_version(pyproject_path)

    init_path = repo_root / "src" / "agent_memory" / "__init__.py"
    init_text = init_path.read_text(encoding="utf-8")
    init_match = re.search(r'__version__\s*=\s*"([^"]+)"', init_text)
    if not init_match or init_match.group(1) != version:
        found = init_match.group(1) if init_match else "<missing>"
        errors.append(
            f"src/agent_memory/__init__.py __version__ is {found!r}, expected {version!r}"
        )

    cli_path = repo_root / "src" / "agent_memory" / "cli.py"
    cli_text = cli_path.read_text(encoding="utf-8")
    cli_match = re.search(r'version="%\(prog\)s\s+([^"]+)"', cli_text)
    if not cli_match or cli_match.group(1) != version:
        found = cli_match.group(1) if cli_match else "<missing>"
        errors.append(f"src/agent_memory/cli.py --version is {found!r}, expected {version!r}")

    lock_path = repo_root / "uv.lock"
    if lock_path.is_file():
        lock_data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
        pkgs = {pkg["name"]: pkg["version"] for pkg in lock_data.get("package", [])}
        lock_ver = pkgs.get("agent-memory")
        if lock_ver != version:
            errors.append(f"uv.lock agent-memory version is {lock_ver!r}, expected {version!r}")

    try:
        installed_version = importlib.metadata.version("agent-memory")
    except importlib.metadata.PackageNotFoundError:
        errors.append(
            "agent-memory installed distribution metadata is missing; run "
            "`uv pip install --no-deps -e .` so package/installed versions agree"
        )
    else:
        if installed_version != version:
            errors.append(
                f"installed agent-memory metadata is {installed_version!r}, expected "
                f"{version!r}; reinstall the editable package"
            )

    changelog_path = repo_root / "CHANGELOG.md"
    if changelog_path.is_file():
        section = extract_changelog_section(changelog_path.read_text(encoding="utf-8"), version)
        if not section:
            errors.append(f"CHANGELOG.md has no release notes section for [{version}]")
    else:
        errors.append("CHANGELOG.md is missing")

    return version, errors


def build_release_bundle(
    repo_root: Path = REPO_ROOT,
    output_dir: Path | None = None,
) -> Path:
    """Write release notes artifact (`dist/release-notes-v<version>.md`) for the current version."""
    version, errors = verify_version_parity(repo_root)
    if errors:
        raise ValueError("; ".join(errors))

    target_dir = output_dir or (repo_root / "dist")
    target_dir.mkdir(parents=True, exist_ok=True)
    changelog_text = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")
    curated_section = extract_changelog_section(changelog_text, version) or ""
    commits = collect_git_commits(repo_root=repo_root)
    auto_commit_log = render_release_notes_from_commits(commits=commits, version=version)

    notes_path = target_dir / f"release-notes-v{version}.md"
    content = (
        f"# agent-memory v{version}\n\n"
        f"{curated_section}\n\n"
        f"---\n\n"
        f"## Automated Commit Log Summary\n\n"
        f"{auto_commit_log}"
    )
    notes_path.write_text(content, encoding="utf-8")
    return notes_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help=(
            "Verify version parity across pyproject.toml, __init__.py, cli.py, uv.lock, "
            "CHANGELOG.md and installed distribution metadata"
        ),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "dist",
        help="Directory for generated release artifacts (default: dist/)",
    )
    parser.add_argument(
        "--tag",
        action="store_true",
        help="Create an annotated git tag v<version> after verification",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview release actions without creating git tags",
    )
    args = parser.parse_args(argv)

    version, errors = verify_version_parity(REPO_ROOT)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if args.check:
        print(
            f"Release parity verified for v{version} (pyproject.toml, __init__.py, cli.py, "
            "uv.lock, CHANGELOG.md, installed metadata)."
        )
        return 0

    notes_path = build_release_bundle(REPO_ROOT, output_dir=args.output_dir)
    print(f"Prepared release notes bundle: {notes_path}")

    tag_name = f"v{version}"
    if args.tag:
        if args.dry_run:
            print(f"[dry-run] git tag -a {tag_name} -F {notes_path}")
        else:
            subprocess.run(
                ["git", "tag", "-a", tag_name, "-F", str(notes_path)],
                cwd=str(REPO_ROOT),
                check=True,
            )
            print(f"Created annotated git tag {tag_name}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
