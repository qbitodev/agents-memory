# External & Mode/Scale Benchmark Report

- Generated: `2026-11-18T00:33:10+00:00`

## LoCoMo-Protocol (5-Category Multi-Session)

| Category | Queries | Hit@1 | Hit@5 | Recall@5 | MRR@10 | nDCG@10 |
|---|---:|---:|---:|---:|---:|---:|
| adversarial | 2 | 0.000 | 0.000 | 0.000 | 0.000 | 0.000 |
| multi_hop | 2 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| open_domain | 2 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| single_hop | 2 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| temporal | 2 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| **overall (answerable)** | **8** | **1.000** | **1.000** | **1.000** | **1.000** | **1.000** |

- Unanswerable empty-result rate: `0.500`

## LongMemEval-Protocol (5-Competency Longitudinal)

| Category | Queries | Hit@1 | Hit@5 | Recall@5 | MRR@10 | nDCG@10 |
|---|---:|---:|---:|---:|---:|---:|
| abstention | 2 | 0.000 | 0.000 | 0.000 | 0.000 | 0.000 |
| information_extraction | 1 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| knowledge_updates | 2 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| multi_session_reasoning | 1 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| temporal_reasoning | 2 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| **overall (answerable)** | **6** | **1.000** | **1.000** | **1.000** | **1.000** | **1.000** |

- Unanswerable empty-result rate: `1.000`
- Competency checks: `{"temporal_as_of_passed": true, "amend_update_passed": true, "supersede_invalidation_passed": true, "abstention_empty_rate": 1.0}`

## Mode Comparison (`memory_comparison.json`)

| Mode | Hit@1 | Hit@5 | Recall@5 | MRR@10 | nDCG@10 | Warm p50 (ms) | Warm p95 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| native-no-vectors | 0.950 | 1.000 | 0.925 | 0.975 | 0.946 | 17.71 | 23.35 |
| native-hybrid-hash | 0.850 | 1.000 | 0.908 | 0.904 | 0.888 | 30.81 | 44.34 |

## Scale Curve

| Records | Write Time (s) | Throughput (rec/s) | Rebuild (ms) | Search p50 (ms) | Search p95 (ms) | DB Size (KB) |
|---:|---:|---:|---:|---:|---:|---:|
| 50 | 0.681 | 73.4 | 274.4 | 22.85 | 27.56 | 188.0 |
| 200 | 3.728 | 53.6 | 1314.4 | 83.42 | 101.38 | 388.0 |
