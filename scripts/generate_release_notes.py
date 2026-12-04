#!/usr/bin/env python3
"""Generate Keep-a-Changelog release notes from Conventional Commits or verify CHANGELOG.md."""

from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

CONVENTIONAL_RE = re.compile(
    r"^(?P<type>feat|fix|docs|test|refactor|perf|chore|build)"
    r"(?:\((?P<scope>[^)]+)\))?(?P<breaking>!)?: (?P<subject>.+)$"
)

CATEGORY_ORDER: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Added", ("feat",)),
    ("Fixed", ("fix",)),
    ("Changed", ("refactor", "perf")),
    ("Documentation", ("docs",)),
    ("Testing & Quality", ("test", "chore", "build")),
)


def read_project_version(pyproject_path: Path = REPO_ROOT / "pyproject.toml") -> str:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"Missing project.version in {pyproject_path}")
    return version.strip()


def _validate_ref(ref: str, name: str) -> str:
    if not ref or ref.startswith("-") or "\x00" in ref:
        raise ValueError(f"invalid {name}")
    return ref


def collect_git_commits(
    repo_root: Path = REPO_ROOT,
    from_ref: str | None = None,
    to_ref: str = "HEAD",
) -> list[tuple[str, str]]:
    """Return list of (short_sha, subject) commits in range."""
    _validate_ref(to_ref, "to_ref")
    if from_ref is not None:
        _validate_ref(from_ref, "from_ref")
    if from_ref is None:
        tag_proc = subprocess.run(
            ["git", "tag", "--sort=-creatordate"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        tags = [line.strip() for line in tag_proc.stdout.splitlines() if line.strip()]
        for tag in tags:
            if tag != to_ref:
                from_ref = tag
                break

    rev_range = f"{from_ref}..{to_ref}" if from_ref else to_ref
    proc = subprocess.run(
        ["git", "log", "--no-merges", "--pretty=format:%h%x09%s", rev_range],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=True,
    )
    commits: list[tuple[str, str]] = []
    for raw in proc.stdout.splitlines():
        if not raw.strip() or "\t" not in raw:
            continue
        sha, subject = raw.split("\t", 1)
        commits.append((sha.strip(), subject.strip()))
    return commits


def render_release_notes_from_commits(
    commits: list[tuple[str, str]],
    version: str,
    release_date: str | None = None,
) -> str:
    """Format a list of (short_sha, subject) pairs into Keep-a-Changelog Markdown."""
    date_str = release_date or dt.date.today().isoformat()
    buckets: dict[str, list[str]] = {header: [] for header, _ in CATEGORY_ORDER}
    other: list[str] = []

    type_to_header = {
        commit_type: header for header, types in CATEGORY_ORDER for commit_type in types
    }

    for sha, subject in commits:
        match = CONVENTIONAL_RE.match(subject)
        if match:
            commit_type = match.group("type")
            scope = match.group("scope")
            desc = match.group("subject").strip()
            prefix = f"**{scope}**: " if scope else ""
            entry = f"- {prefix}{desc} (`{sha}`)"
            buckets[type_to_header[commit_type]].append(entry)
        else:
            other.append(f"- {subject} (`{sha}`)")

    if other:
        buckets["Changed"].extend(other)

    lines = [f"## [{version}] - {date_str}", ""]
    has_any = False
    for header, _ in CATEGORY_ORDER:
        entries = buckets[header]
        if not entries:
            continue
        has_any = True
        lines.append(f"### {header}")
        lines.extend(entries)
        lines.append("")

    if not has_any:
        lines.append("### Changed")
        lines.append("- Maintenance release.")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def extract_changelog_section(changelog_text: str, version: str) -> str | None:
    """Extract the body of `## [<version>]` from CHANGELOG.md."""
    pattern = re.compile(
        rf"^## \[{re.escape(version)}\][^\n]*\n(?P<body>.*?)(?=^## \[|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(changelog_text)
    if not match:
        return None
    return match.group("body").strip()


def check_changelog(
    pyproject_path: Path = REPO_ROOT / "pyproject.toml",
    changelog_path: Path = REPO_ROOT / "CHANGELOG.md",
) -> list[str]:
    errors: list[str] = []
    version = read_project_version(pyproject_path)
    if not changelog_path.is_file():
        return [f"Missing {changelog_path}"]
    text = changelog_path.read_text(encoding="utf-8")
    body = extract_changelog_section(text, version)
    if body is None:
        errors.append(
            f"CHANGELOG.md is missing section '## [{version}]' for pyproject.toml version {version}"
        )
    elif len(body.splitlines()) < 3:
        errors.append(f"CHANGELOG.md section '## [{version}]' has insufficient release notes")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version",
        default=None,
        help="Version header to render (defaults to pyproject.toml project.version)",
    )
    parser.add_argument(
        "--from-ref",
        default=None,
        help="Starting git ref/tag (defaults to previous git tag or initial commit)",
    )
    parser.add_argument(
        "--to-ref",
        default="HEAD",
        help="Ending git ref (default: HEAD)",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Release date in YYYY-MM-DD format (default: today)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write generated Markdown to file instead of stdout",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify CHANGELOG.md has a populated section matching pyproject.toml version",
    )
    args = parser.parse_args(argv)

    if args.check:
        errors = check_changelog()
        if errors:
            for err in errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        version = read_project_version()
        print(f"CHANGELOG.md release notes verified for v{version}.")
        return 0

    version = args.version or read_project_version()
    commits = collect_git_commits(
        repo_root=REPO_ROOT,
        from_ref=args.from_ref,
        to_ref=args.to_ref,
    )
    markdown = render_release_notes_from_commits(
        commits=commits,
        version=version,
        release_date=args.date,
    )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(markdown, encoding="utf-8")
        print(f"Wrote release notes for v{version} to {args.output}")
    else:
        sys.stdout.write(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
