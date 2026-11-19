#!/usr/bin/env python3
"""Literal grep latency and full-output digests in disposable file-only corpora.

Run: PYTHONPATH=src .venv/bin/python -m benchmarks.bench_grep_literal
Each size runs in a fresh process; no index or per-record upsert is needed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from agent_memory.grep_surface import grep_memories


def build_corpus(root: Path, size: int) -> None:
    folder = root / "memories" / "semantic"
    folder.mkdir(parents=True)
    for index in range(size):
        (folder / f"{index:05d}.md").write_text(
            f'---\nid: bench_{index}\ncreated_at: "2026-02-02T00:00:00Z"\n'
            "status: verified\ncategories: [bench/literal]\n---\n"
            f"# Record {index}\n\nbefore\nneedle {index}\nafter\n",
            encoding="utf-8",
        )
    malformed = {
        "bad-yaml": "---\nid: [\n---\nneedle\n",
        "missing-frontmatter": "needle\n",
        "unterminated": "---\nid: needle\n",
        "missing-id": '---\ncreated_at: "2026-02-02"\n---\nneedle\n',
        "invalid-id": '---\nid: 12\ncreated_at: "2026-02-02"\n---\n',
        "invalid-record": '---\nid: bad\ncreated_at: "2026-02-02"\nversion: nope\n---\n',
        "document-start": (
            '---\n--- # document start\nid: example\ncreated_at: "2026-02-02"\n---\nneedle\n'
        ),
        "quoted-delimiter": (
            '---\nid: example\ncreated_at: "2026-02-02"\nsummary: "first\n'
            '---not-a-delimiter\nlast"\n---\nneedle\n'
        ),
    }
    for name, text in malformed.items():
        (folder / f"{name}.md").write_text(text, encoding="utf-8")


def run(size: int, runs: int, output_dir: Path | None) -> None:
    with tempfile.TemporaryDirectory(prefix="bench-grep-") as directory:
        root = Path(directory)
        scope = root / "project"
        os.environ["AGENT_MEMORY_PROJECT_DIR"] = str(scope)
        os.environ["AGENT_MEMORY_GLOBAL_DIR"] = str(root / "global")
        build_corpus(scope, size)
        for pattern in ("needle", "absent-control"):
            samples = []
            serialized = ""
            for _ in range(runs):
                start = time.perf_counter()
                result = grep_memories(scope, pattern, limit=size + 100, context=1)
                samples.append((time.perf_counter() - start) * 1000)
                current = json.dumps(result, sort_keys=True, ensure_ascii=False)
                if serialized and current != serialized:
                    raise RuntimeError("grep output changed between runs")
                serialized = current
            digest = hashlib.sha256(serialized.encode()).hexdigest()
            print(
                f"records={size} pattern={pattern} runs={runs} "
                f"median_ms={statistics.median(samples):.3f} sha256={digest}",
                flush=True,
            )
            if output_dir is not None:
                output_dir.mkdir(parents=True, exist_ok=True)
                (output_dir / f"{size}-{pattern}.json").write_text(serialized, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--size", type=int, choices=(1000, 5000))
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    if args.size is not None:
        run(args.size, args.runs, args.output_dir)
    else:
        for size in (1000, 5000):
            command = [sys.executable, __file__, "--size", str(size), "--runs", str(args.runs)]
            if args.output_dir is not None:
                command.extend(["--output-dir", str(args.output_dir)])
            subprocess.run(command, check=True)


if __name__ == "__main__":
    main()
