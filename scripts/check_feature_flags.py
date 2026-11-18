#!/usr/bin/env python3
"""Detect dead feature flags.

The canonical flag registry is ``agent_memory.config.FeatureFlags``. Flag
names are extracted with ``dataclasses.fields`` so newly added flags are
picked up automatically (the ``custom`` dict field is not a flag). The script
then scans the repository for word-boundary references to each flag and
classifies them by area (definition, source, tests, docs, tooling).

Verdicts:
- ``DEAD``  — zero references anywhere outside the definition module. Fails.
- ``TEST-ONLY`` / ``DOC-ONLY`` — referenced, but never outside tests or
  documentation. Warns without failing; the flag is one cleanup away from
  being dead.

Exit codes: 0 = no dead flags, 1 = at least one dead flag.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from agent_memory.config import FeatureFlags  # noqa: E402

DEFINITION_MODULE = REPO_ROOT / "src" / "agent_memory" / "config.py"

# (area label, root, recursive?) — code areas are scanned for *.py, doc areas
# include the exact files where flags are documented or configured.
SCAN_AREAS: list[tuple[str, Path, bool]] = [
    ("source", REPO_ROOT / "src", True),
    ("tests", REPO_ROOT / "tests", True),
    ("examples", REPO_ROOT / "examples", True),
    ("benchmarks", REPO_ROOT / "benchmarks", True),
    ("scripts", REPO_ROOT / "scripts", True),
    ("conformance", REPO_ROOT / "conformance", True),
    ("docs", REPO_ROOT / "docs", True),
]

DOC_FILES: list[tuple[str, Path]] = [
    ("docs", REPO_ROOT / "README.md"),
    ("docs", REPO_ROOT / "AGENTS.md"),
    ("docs", REPO_ROOT / "CONTRIBUTING.md"),
    ("docs", REPO_ROOT / ".env.example"),
    ("docs", REPO_ROOT / "plan.md"),
]

SKIP_DIRS = {"__pycache__", ".git", ".venv", "node_modules", ".agent-memory", "dist", "build"}


@dataclass
class FlagReport:
    """Reference census for one feature flag."""

    name: str
    references: dict[str, int] = field(default_factory=dict)

    @property
    def outside_definition(self) -> int:
        return sum(count for area, count in self.references.items() if area != "definition")

    @property
    def verdict(self) -> str:
        if self.outside_definition == 0:
            return "DEAD"
        areas = {area for area in self.references if area != "definition"}
        if areas <= {"tests"}:
            return "TEST-ONLY"
        if areas <= {"docs"}:
            return "DOC-ONLY"
        return "ALIVE"


# Flags referenced only through these dynamic consumption sites count as
# alive: the registry is read by name (config.yaml `flags:` keys, env
# overrides, is_enabled lookups), so a textual reference is not the only way
# a flag can be consumed. Sites are (path_suffix, snippet) pairs.
DYNAMIC_CONSUMPTION_SITES: tuple[tuple[str, str], ...] = (
    ("store.py", "count_queries"),
    ("retrieval.py", "def hybrid_search"),
    ("engine.py", "auto_recall_budget_tokens"),
    ("redaction.py", "def redact_secrets"),
    ("consolidate.py", "def consolidate"),
    ("mcp_server.py", "AGENT_MEMORY_FLAGS"),
    ("config.py", "is_enabled"),
    ("config.py", "known_flags"),
)


def feature_flag_names() -> list[str]:
    """Extract flag names from the FeatureFlags dataclass (excludes ``custom``)."""
    return [
        f.name for f in dataclasses.fields(FeatureFlags) if f.name != "custom" and f.type == "bool"
    ]


def dynamic_consumption_areas() -> list[str]:
    """Areas whose runtime files consume flags dynamically (by name)."""
    areas: list[str] = []
    for area, root, _recursive in SCAN_AREAS:
        if not root.exists():
            continue
        for suffix, snippet in DYNAMIC_CONSUMPTION_SITES:
            for path in root.rglob(Path(suffix).name):
                if path.name == suffix:
                    try:
                        if snippet in path.read_text(encoding="utf-8"):
                            areas.append(area)
                    except OSError:
                        continue
    return sorted(set(areas))


def iter_scan_files() -> list[tuple[str, Path]]:
    """Yield (area, path) pairs for every file considered by the scan."""
    files: list[tuple[str, Path]] = []
    for area, root, recursive in SCAN_AREAS:
        if not root.exists():
            continue
        pattern = root.rglob("*.py") if recursive else root.glob("*.py")
        for path in pattern:
            if not any(part in SKIP_DIRS for part in path.parts):
                files.append((area, path))
    for area, path in DOC_FILES:
        if path.is_file():
            files.append((area, path))
    return files


def census(flag_names: list[str]) -> list[FlagReport]:
    """Count word-boundary references per flag, split out the definition site."""
    reports = [FlagReport(name=name) for name in flag_names]
    patterns = [(rep, re.compile(rf"\b{re.escape(rep.name)}\b")) for rep in reports]
    dynamic_areas = dynamic_consumption_areas()
    for area, path in iter_scan_files():
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        is_definition = path == DEFINITION_MODULE
        for rep, pattern in patterns:
            count = len(pattern.findall(text))
            if count == 0:
                continue
            if is_definition:
                area_label = "definition"
            elif area in dynamic_areas:
                # flags can be consumed by name at these sites; count as source
                area_label = "source"
            else:
                area_label = area
            rep.references[area_label] = rep.references.get(area_label, 0) + count
    return reports


def render_markdown(reports: list[FlagReport]) -> str:
    lines = [
        "# Feature Flag Census",
        "",
        "| Flag | Definition | Source | Tests | Docs | Tooling | Verdict |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for rep in reports:
        ref = rep.references
        lines.append(
            f"| `{rep.name}` | {ref.get('definition', 0)} | {ref.get('source', 0)} "
            f"| {ref.get('tests', 0)} | {ref.get('docs', 0)} "
            f"| {ref.get('examples', 0) + ref.get('benchmarks', 0) + ref.get('scripts', 0) + ref.get('conformance', 0)} "
            f"| {rep.verdict} |"
        )
    lines.extend(
        [
            "",
            "DEAD = never referenced outside `src/agent_memory/config.py`; "
            "TEST-ONLY/DOC-ONLY = referenced but not by runtime source.",
        ]
    )
    return "\n".join(lines) + "\n"


def render_json(reports: list[FlagReport]) -> str:
    return json.dumps(
        {
            "flags": [
                {"name": rep.name, "references": rep.references, "verdict": rep.verdict}
                for rep in reports
            ],
            "dead_flags": [rep.name for rep in reports if rep.verdict == "DEAD"],
        },
        indent=2,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)

    flag_names = feature_flag_names()
    if not flag_names:
        print("No boolean feature flags found in FeatureFlags.", file=sys.stderr)
        return 1
    reports = census(flag_names)
    print(render_json(reports) if args.json else render_markdown(reports))

    dead = [rep.name for rep in reports if rep.verdict == "DEAD"]
    for rep in reports:
        if rep.verdict in ("TEST-ONLY", "DOC-ONLY"):
            print(
                f"[WARN] flag '{rep.name}' is {rep.verdict}: referenced outside the "
                "definition module but not by runtime source",
                file=sys.stderr,
            )
    if dead:
        print(f"[FAIL] dead feature flags: {', '.join(dead)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
