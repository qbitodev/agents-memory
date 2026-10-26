#!/usr/bin/env python3
"""Regenerate or verify requirements.txt from the canonical uv.lock lockfile."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

HEADER = """\
# Frozen development environment for contributors without `uv`
# (canonical lockfile: uv.lock). Install with: pip install -r requirements.txt
-e .
"""


def _evaluate_marker(marker_expr: str | None) -> bool:
    """Evaluate a PEP 508 environment marker against a canonical Linux/POSIX target."""
    if not marker_expr:
        return True
    try:
        from packaging.markers import Marker

        env = {
            "implementation_name": "cpython",
            "os_name": "posix",
            "platform_machine": "x86_64",
            "platform_python_implementation": "CPython",
            "platform_system": "Linux",
            "sys_platform": "linux",
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
            "python_full_version": (
                f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
            ),
            "extra": "",
        }
        return bool(Marker(marker_expr).evaluate(env))
    except Exception:
        lowered = marker_expr.lower()
        return not any(
            tok in lowered for tok in ("win32", "cygwin", "emscripten", "os_name == 'nt'")
        )


def render_requirements(
    lock_path: Path = REPO_ROOT / "uv.lock",
    extras: tuple[str, ...] = ("dev",),
) -> str:
    """Compute the sorted canonical requirements.txt content from uv.lock."""
    data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages: dict[str, dict[str, Any]] = {pkg["name"]: pkg for pkg in data.get("package", [])}
    root = packages.get("agent-memory")
    if root is None:
        raise ValueError("Package 'agent-memory' not found in uv.lock")

    queue: list[tuple[str, tuple[str, ...]]] = []
    for dep in root.get("dependencies", []):
        if _evaluate_marker(dep.get("marker")):
            queue.append((dep["name"], tuple(dep.get("extra", []))))
    opt_deps = root.get("optional-dependencies", {})
    for extra_name in extras:
        for dep in opt_deps.get(extra_name, []):
            if _evaluate_marker(dep.get("marker")):
                queue.append((dep["name"], tuple(dep.get("extra", []))))

    seen_packages: set[str] = set()
    seen_pairs: set[tuple[str, tuple[str, ...]]] = set()
    while queue:
        pkg_name, pkg_extras = queue.pop(0)
        if (pkg_name, pkg_extras) in seen_pairs or pkg_name not in packages:
            continue
        seen_pairs.add((pkg_name, pkg_extras))
        seen_packages.add(pkg_name)
        pkg = packages[pkg_name]
        next_deps = list(pkg.get("dependencies", []))
        pkg_opt = pkg.get("optional-dependencies", {})
        for ex in pkg_extras:
            next_deps.extend(pkg_opt.get(ex, []))
        for dep in next_deps:
            if not _evaluate_marker(dep.get("marker")):
                continue
            pair = (dep["name"], tuple(dep.get("extra", [])))
            if pair not in seen_pairs:
                queue.append(pair)

    lines = [
        f"{name}=={packages[name]['version']}"
        for name in sorted(seen_packages, key=lambda s: s.lower())
        if name != "agent-memory"
    ]
    return HEADER + "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify requirements.txt matches uv.lock without writing",
    )
    parser.add_argument(
        "--lockfile",
        type=Path,
        default=REPO_ROOT / "uv.lock",
        help="Path to uv.lock (default: <repo>/uv.lock)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "requirements.txt",
        help="Path to requirements.txt (default: <repo>/requirements.txt)",
    )
    args = parser.parse_args(argv)

    rendered = render_requirements(lock_path=args.lockfile)
    if args.check:
        current = args.output.read_text(encoding="utf-8") if args.output.is_file() else ""
        if current != rendered:
            print(
                "requirements.txt is out of date with uv.lock. "
                "Run: .venv/bin/python scripts/sync_requirements.py",
                file=sys.stderr,
            )
            return 1
        print("requirements.txt is in sync with uv.lock.")
        return 0

    args.output.write_text(rendered, encoding="utf-8")
    print(
        f"Wrote {args.output.relative_to(REPO_ROOT) if args.output.is_relative_to(REPO_ROOT) else args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
