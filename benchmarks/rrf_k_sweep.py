"""Roadmap M5 experiment: sweep RRF ``k`` and report MRR@5 / Precision@5.

Run: ``.venv/bin/python benchmarks/rrf_k_sweep.py [k ...]``. Reported only;
the shipped default stays ``RetrievalConfig.rrf_k``.
"""

from __future__ import annotations

import dataclasses
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agent_memory.config import RetrievalConfig  # noqa: E402
from agent_memory.eval_harness import run_eval  # noqa: E402
from run_benchmark import FIXTURES_PATH, _pack_stores  # noqa: E402

DEFAULT_KS = (10, 20, 30, 45, 60, 100)


def sweep(ks: tuple[int, ...] = DEFAULT_KS) -> list[dict[str, float | int | None]]:
    rows: list[dict[str, float | int | None]] = []
    for k in ks:
        cfg = dataclasses.replace(RetrievalConfig(), rrf_k=k)
        with tempfile.TemporaryDirectory(prefix="agent-memory-rrf-") as tmp:
            pack = run_eval(
                fixtures_path=FIXTURES_PATH,
                stores=_pack_stores(FIXTURES_PATH, Path(tmp)),
                config=cfg,
            )
        default = run_eval(config=cfg)
        rows.append(
            {
                "rrf_k": k,
                "pack_mrr_at_5": pack["mrr_at_5"],
                "pack_precision_at_5": pack["precision_at_5"],
                "default_mrr_at_5": default["mrr_at_5"],
                "default_precision_at_5": default["precision_at_5"],
            }
        )
    return rows


def main(argv: list[str] | None = None) -> int:
    ks = tuple(int(a) for a in (argv if argv is not None else sys.argv[1:])) or DEFAULT_KS
    print("| rrf_k | Pack MRR@5 | Pack P@5 | Default MRR@5 | Default P@5 |")
    print("|---|---|---|---|---|")
    for row in sweep(ks):
        print(
            f"| {row['rrf_k']} | {row['pack_mrr_at_5']:.3f} | {row['pack_precision_at_5']:.3f} "
            f"| {row['default_mrr_at_5']:.3f} | {row['default_precision_at_5']:.3f} |"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
