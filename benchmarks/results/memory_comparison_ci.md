# Head-to-head confidence intervals

- Source: `benchmarks/results/memory_comparison.json` (run generated 2026-11-19T16:49:06+00:00, fixture sha256 `40e28c362b0f48099c869c9aab7109d65f10ee12310c08038a292c27a9f565b9`)
- Method: bootstrap over the per-query outcomes of the 20 answerable queries, 10000 resamples, seed `20261119`, 95% percentile interval
- One query is worth 0.050 on every macro average, so read the interval, not the point estimate
- Produced by `benchmarks/bootstrap_ci.py`; no engine is re-run

## Per-engine 95% intervals

| Engine | Mode | Hit@1 | Recall@5 | MRR@10 | nDCG@10 |
|---|---|---|---|---|---|
| agents-memory (this repository) | native-no-vectors | 0.950 [0.850, 1.000] | 0.925 [0.833, 1.000] | 0.975 [0.925, 1.000] | 0.946 [0.890, 0.993] |
| Semantica | semantica-in-memory-keyword | 0.450 [0.250, 0.650] | 0.458 [0.250, 0.658] | 0.481 [0.275, 0.688] | 0.465 [0.261, 0.665] |
| agent-memory (Tigerless) | tigerless-lexical-no-vectors | 0.750 [0.550, 0.900] | 0.942 [0.875, 1.000] | 0.839 [0.706, 0.950] | 0.870 [0.762, 0.961] |
| Xerj | xerj-lexical-bm25 | 0.800 [0.600, 0.950] | 0.933 [0.817, 1.000] | 0.863 [0.725, 0.975] | 0.883 [0.761, 0.974] |

## Paired difference against this repository

Positive means this repository scores higher. The interval is over the *paired* difference, so it answers "is the gap bigger than sampling noise on these queries?"

| Engine | Hit@1 | Recall@5 | MRR@10 | nDCG@10 |
|---|---|---|---|---|
| Semantica | +0.500 [+0.300, +0.700] | +0.467 [+0.267, +0.667] | +0.494 [+0.294, +0.694] | +0.481 [+0.290, +0.678] |
| agent-memory (Tigerless) | +0.200 [+0.050, +0.400] | -0.017 [-0.050, +0.000] (spans 0) | +0.136 [+0.037, +0.255] | +0.076 [+0.016, +0.148] |
| Xerj | +0.150 [+0.000, +0.300] (spans 0) | -0.008 [-0.067, +0.058] (spans 0) | +0.113 [+0.000, +0.250] (spans 0) | +0.064 [+0.005, +0.141] |

An interval that spans 0 means the gap on this corpus is inside sampling noise: it is not evidence that either engine retrieves better.
