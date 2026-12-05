# RRF k sweep (roadmap M5)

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

Decision: keep k = 60. The pack has 40 records, which is too few to justify a
default change that costs precision. An adaptive k (e.g. lower k for short,
entity-heavy queries) is the follow-up experiment, judged by the same table.
