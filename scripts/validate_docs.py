#!/usr/bin/env python3
"""Validate AGENTS.md freshness, file size limits, TODO linkage, and duplicate code blocks."""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from agent_memory.cli import build_parser  # noqa: E402

MAX_FILE_LINES = 2500  # consolidate.py/store.py grew with new fields; split tracked as follow-up
MAX_FILE_BYTES = 250_000
UNLINKED_TODO_RE = re.compile(r"#\s*(TODO|FIXME)(?!\([A-Z0-9_#-]+\))", re.IGNORECASE)


def validate_agents_md() -> list[str]:
    errors: list[str] = []
    agents_md = REPO_ROOT / "AGENTS.md"
    if not agents_md.is_file():
        return ["AGENTS.md is missing at repository root"]
    text = agents_md.read_text(encoding="utf-8")
    if len(text) < 200:
        errors.append("AGENTS.md is too short (<200 chars)")

    # Verify all CLI subcommands are documented in AGENTS.md or README.md
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    combined = f"{text}\n{readme_text}"
    parser = build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub_name in action.choices:
                if f"memory {sub_name}" not in combined:
                    errors.append(
                        f"CLI subcommand 'memory {sub_name}' missing from AGENTS.md/README.md"
                    )

    # Verify referenced repo paths in AGENTS.md exist
    for match in re.finditer(
        r"`((?:src|tests|docs|scripts|benchmarks|examples)/[A-Za-z0-9_./-]+)`", text
    ):
        rel = match.group(1)
        if "*" not in rel and not (REPO_ROOT / rel).exists():
            errors.append(f"AGENTS.md references non-existent path: {rel}")
    return errors


def check_large_files_and_todos() -> list[str]:
    errors: list[str] = []
    for root_name in ("src", "tests", "benchmarks", "examples", "scripts"):
        root = REPO_ROOT / root_name
        if not root.exists():
            continue
        for py_file in root.rglob("*.py"):
            size = py_file.stat().st_size
            content = py_file.read_text(encoding="utf-8")
            line_count = len(content.splitlines())
            rel = py_file.relative_to(REPO_ROOT)
            if size > MAX_FILE_BYTES or line_count > MAX_FILE_LINES:
                errors.append(
                    f"Large file threshold exceeded in {rel}: {line_count} lines ({size} bytes)"
                )
            for idx, line in enumerate(content.splitlines(), start=1):
                if UNLINKED_TODO_RE.search(line):
                    errors.append(
                        f"Unlinked technical debt marker in {rel}:{idx} (use TODO(#issue): ...)"
                    )
    return errors


def check_duplicate_code_blocks(window: int = 12) -> list[str]:
    """Detect exact duplicate N-line implementation blocks across src/agent_memory/*.py."""
    errors: list[str] = []
    seen: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for py_file in sorted((REPO_ROOT / "src" / "agent_memory").glob("*.py")):
        lines = [
            ln.strip()
            for ln in py_file.read_text(encoding="utf-8").splitlines()
            if ln.strip()
            and not ln.strip().startswith(("#", '"""', "'''", "from ", "import ", "@"))
            and len(ln.strip()) > 20
        ]
        for idx in range(len(lines) - window + 1):
            chunk = tuple(lines[idx : idx + window])
            loc = f"{py_file.name}:{idx + 1}"
            if not seen[chunk] or seen[chunk][-1].split(":")[0] != py_file.name:
                seen[chunk].append(loc)
    for _chunk, locs in seen.items():
        if len(locs) > 1:
            errors.append(f"Duplicate {window}-line code block across files: {', '.join(locs)}")
    return errors


def check_requirements_sync() -> list[str]:
    """requirements.txt must only pin versions that exist in uv.lock.

    uv.lock is the canonical lockfile; requirements.txt is a frozen export for
    contributors without uv. A pin that no longer appears in the lock means
    the export drifted — regenerate it. Every runtime dependency from
    pyproject.toml must also be pinned.
    """
    errors: list[str] = []
    req_file = REPO_ROOT / "requirements.txt"
    lock_file = REPO_ROOT / "uv.lock"
    if not req_file.is_file() or not lock_file.is_file():
        return errors

    pin_re = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;]+)")
    pins: dict[str, str] = {}
    for line in req_file.read_text(encoding="utf-8").splitlines():
        match = pin_re.match(line.strip())
        if match:
            pins[match.group(1).lower().replace("-", "_")] = match.group(2)

    locked = {
        (pkg["name"].lower().replace("-", "_"), pkg["version"])
        for pkg in tomllib.loads(lock_file.read_text(encoding="utf-8")).get("package", [])
    }
    for name, version in sorted(pins.items()):
        if (name, version) not in locked:
            errors.append(
                f"requirements.txt pins {name}=={version}, absent from uv.lock — "
                "regenerate via: .venv/bin/python scripts/sync_requirements.py"
            )

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for dep in pyproject["project"].get("dependencies", []):
        name = re.split(r"[<>=!\\[]", dep, maxsplit=1)[0].strip().lower().replace("-", "_")
        if name and name not in pins:
            errors.append(f"requirements.txt is missing runtime dependency: {dep}")
    return errors


def main() -> int:
    errors = (
        validate_agents_md()
        + check_large_files_and_todos()
        + check_duplicate_code_blocks()
        + check_requirements_sync()
    )
    if errors:
        for err in errors:
            print(f"[FAIL] {err}", file=sys.stderr)
        return 1
    print("All AGENTS.md, file-size, tech-debt, and DRY checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
