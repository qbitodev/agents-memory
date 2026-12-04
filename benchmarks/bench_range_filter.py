"""Reproduce the mixed-type range-filter crash with disposable CLI stores.

Run from either revision's repo root with PYTHONPATH=src and its Python.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def main() -> int:
    with TemporaryDirectory(prefix="range-filter-") as directory:
        root = Path(directory)
        env = {
            **os.environ,
            "AGENT_MEMORY_PROJECT_DIR": str(root / "project"),
            "AGENT_MEMORY_GLOBAL_DIR": str(root / "global"),
        }
        cli = [sys.executable, "-m", "agent_memory.cli", "--cwd", directory]
        search = [
            *cli,
            "search",
            "rangefilter",
            "--scope",
            "project",
            "--filter",
            '{"metadata.priority":{"gte":2}}',
            "--json",
        ]
        for summary, priority in (("rangefilter numeric match", 2), ("rangefilter below bound", 1)):
            subprocess.run(
                [*cli, "add", summary, "--metadata", json.dumps({"priority": priority})],
                env=env,
                stdout=subprocess.DEVNULL,
                check=True,
            )
        control_exit = report_search("numeric control", search, env)
        subprocess.run(
            [*cli, "add", "rangefilter textual priority", "--metadata", '{"priority":"high"}'],
            env=env,
            stdout=subprocess.DEVNULL,
            check=True,
        )
        return report_search("mixed priorities", search, env) or control_exit


def report_search(label: str, command: list[str], env: dict[str, str]) -> int:
    result = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
    print(f"{label}: search exit {result.returncode}", flush=True)
    if result.returncode:
        print(result.stderr, end="", file=sys.stderr)
        return result.returncode
    summaries = [hit["summary"] for hit in json.loads(result.stdout)]
    print(f"  matches: {summaries}", flush=True)
    return 0 if summaries == ["rangefilter numeric match"] else 1


if __name__ == "__main__":
    sys.exit(main())
