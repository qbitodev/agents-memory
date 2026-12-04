#!/usr/bin/env python3
"""Time read-only doctor and fingerprint both parsers on a disposable vault.

Run as a script with PYTHONPATH pointing at the revision's src directory.
Pass --python-loader for the control with libyaml unavailable.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import statistics
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import yaml

from agent_memory.canonical_files import iter_canonical_paths, parse_canonical_text
from agent_memory.config import MemoryConfig
from agent_memory.doctor import run_doctor
from agent_memory.models import MemoryRecord

STAMP = "2026-02-02T12:34:56Z"
AUTHORED = {
    "flow": "metadata: {number: 1, enabled: yes, missing: null, label: 'Mémoire'}",
    "block": (
        "superseded_by: !\nsuccess_rate: !\n"
        "metadata:\n  base: &value |\n    First line\n    Second line\n  copy: *value"
    ),
    "invalid": "metadata: {label: unquoted?}",
}


def write_corpus(root: Path, size: int) -> None:
    folder = root / "memories" / "semantic"
    folder.mkdir(parents=True)
    for index in range(size):
        record = MemoryRecord(
            id=f"mem_bench_{index:06d}",
            type="semantic",
            level="L2",
            status="verified",
            summary=f"Cache policy for component {index}",
            body=f"Use bounded cache storage for component {index}.",
            entities=[f"topic:component{index}"],
            categories=["architecture/cache"],
            created_at=STAMP,
            metadata={"limit": index + 1, "labels": ["memory", "cache"]},
        )
        (folder / f"{record.id}.md").write_text(record.to_markdown(), encoding="utf-8")
    for name, fields in AUTHORED.items():
        text = f"---\nid: {name}\ncreated_at: {STAMP}\n{fields}\n---\n# {name}\n"
        (folder / f"{name}.md").write_text(text, encoding="utf-8")


def parse_digest(project: Path) -> str:
    digest = hashlib.sha256()
    for path, rel_path in iter_canonical_paths(project):
        text = path.read_text(encoding="utf-8")
        parsed = parse_canonical_text(text, rel_path=rel_path)
        try:
            standalone: MemoryRecord | str = MemoryRecord.from_markdown(text, rel_path=rel_path)
        except yaml.YAMLError as exc:
            standalone = type(exc).__name__
        # repr retains scalar types such as date vs. str and stable mapping order.
        outcome = (rel_path, parsed.meta, parsed.record, parsed.problem, standalone)
        digest.update(repr(outcome).encode("utf-8") + b"\n")
    return digest.hexdigest()


def benchmark(size: int, runs: int) -> None:
    with tempfile.TemporaryDirectory(prefix="bench-frontmatter-") as directory:
        root = Path(directory)
        project, global_dir = root / "project", root / "global"
        write_corpus(project, size)
        config = MemoryConfig(global_dir=global_dir, project_dir=project, project_name="benchmark")
        samples: list[float] = []
        reports: set[str] = set()
        with patch.dict(
            os.environ,
            {"AGENT_MEMORY_PROJECT_DIR": str(project), "AGENT_MEMORY_GLOBAL_DIR": str(global_dir)},
        ):
            for _ in range(runs):
                start = time.perf_counter()
                report = run_doctor(config=config)
                samples.append(time.perf_counter() - start)
                del report["scope_dir"]
                reports.add(hashlib.sha256(repr(report).encode("utf-8")).hexdigest())
            if len(reports) != 1:
                raise RuntimeError("doctor returned different reports between runs")
            print(
                f"{size + len(AUTHORED):5d} files | doctor {statistics.median(samples) * 1000:8.1f} ms"
                f" | doctor_sha256={reports.pop()} | parsers_sha256={parse_digest(project)}",
                flush=True,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 5000])
    parser.add_argument("--python-loader", action="store_true")
    args = parser.parse_args()
    if args.runs < 1 or any(size < 1 for size in args.sizes):
        parser.error("--runs and --sizes must be positive")
    if args.python_loader and hasattr(yaml, "CSafeLoader"):
        del yaml.CSafeLoader
    print(
        f"runs={args.runs} pyyaml={yaml.__version__} libyaml_available={hasattr(yaml, 'CSafeLoader')}",
        flush=True,
    )
    for size in args.sizes:
        benchmark(size, args.runs)


if __name__ == "__main__":
    main()
