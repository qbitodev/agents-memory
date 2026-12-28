# RRF k sweep (roadmap M5)

> Provenance: this run recorded no commit, host or invocation. The numbers describe the pack corpus as it was at the time; today the pack is 38 records / 60 turns (52 answerable, 8 abstention) in `benchmarks/fixtures/coding_agent_eval.yaml`, so re-running the command may not reproduce these exact values.

Reproduce: `.venv/bin/python benchmarks/rrf_k_sweep.py`. Reported only; the
shipped default stays `rrf_k = 60`.

| rrf_k | Pack MRR@5 | Pack P@5 | Default MRR@5 | Default P@5 |
|---|---|---|---|---|
| 10 | 0.988 | 0.645 | 1.000 | 0.818 |
| 20 | 0.950 | 0.700 | 1.000 | 0.909 |
| 30 | 0.950 | 0.755 | 1.000 | 0.927 |
| 45 | 0.931 | 0.795 | 1.000 | 0.927 |
| 60 | 0.900 | 0.815 | 1.000 | 0.927 |
| 100 | 0.755 | 0.840 | 1.000 | 0.909 |

Recall@5 is 1.00 at every k, so the trade-off is ranking versus top-5 purity.
A lower k puts the expected memory first more often (higher MRR@5) but lets
more off-intent results into the top 5 (lower Precision@5). k = 10 breaks the
0.70 Precision@5 target. k = 30 gains 0.05 MRR@5 for 0.06 Precision@5.

Decision: keep k = 60. The pack had 40 records at the time of this run, which is too few to justify a
default change that costs precision.

## Query-length adaptive k (checked, not pursued)

Per query-length bucket on the pack (non-abstain turns):

| Query tokens | n | k=30 MRR@5 | k=30 P@5 | k=60 MRR@5 | k=60 P@5 |
|---|---|---|---|---|---|
| 7-9 | 22 | 0.932 | 0.682 | 0.864 | 0.736 |
| 10+ | 17 | 0.971 | 0.835 | 0.941 | 0.906 |

The same trade-off appears in every bucket: no query length makes the lower k
better on both metrics. Query-length-adaptive k would therefore only move the
trade-off point, so it is not worth a config knob. A rerank leg (M4) that
removes off-intent results from the top 5 is the more promising route to
keep k = 30's MRR@5 without losing Precision@5.
