# Local Fixture & Mode/Scale Benchmark Report

- Generated: `2026-12-28T15:52:12+00:00`
- Revision: `e42c6fa` on Windows-11-10.0.26300-SP0 (Python 3.12.16)
- The first two suites are **local fixtures shaped like** the LoCoMo and LongMemEval evaluations: 6 records each, 2 queries per category, written inline in `benchmarks/external_benchmarks.py`. They are **not** those datasets and no number here is comparable to a published LoCoMo or LongMemEval result.
- The scale curve is a single-machine curve over generated records; treat its upper bound as the largest size actually measured.

## LoCoMo-shaped local fixture (5 categories, n = 2 per category)

| Category | Queries | Hit@1 | Hit@5 | Recall@5 | MRR@10 | nDCG@10 |
|---|---:|---:|---:|---:|---:|---:|
| adversarial (unanswerable only) | 2 | — | — | — | — | — |
| multi_hop | 2 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| open_domain | 2 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| single_hop | 2 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| temporal | 2 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |
| **overall (answerable)** | **8** | **1.000** | **1.000** | **1.000** | **1.000** | **1.000** |

- Unanswerable empty-result rate: `0.500`

## LongMemEval-shaped local fixture (5 competencies, n = 2 per category)

| Category | Queries | Hit@1 | Hit@5 | Recall@5 | MRR@10 | nDCG@10 |
|---|---:|---:|---:|---:|---:|---:|
| abstention (unanswerable only) | 2 | — | — | — | — | — |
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
| native-no-vectors | 0.950 | 1.000 | 0.925 | 0.975 | 0.946 | 45.96 | 65.37 |
| native-hybrid-hash | 0.850 | 1.000 | 0.908 | 0.904 | 0.888 | 48.27 | 60.28 |
| native-hybrid-fastembed | 0.900 | 1.000 | 0.950 | 0.950 | 0.929 | 81.79 | 121.67 |

## Scale Curve

| Records | Write Time (s) | Throughput (rec/s) | Rebuild (ms) | Search p50 (ms) | Search p95 (ms) | DB Size (KB) |
|---:|---:|---:|---:|---:|---:|---:|
| 50 | 1.033 | 48.4 | 248.8 | 65.97 | 86.55 | 216.0 |
| 200 | 4.426 | 45.2 | 741.9 | 218.44 | 253.48 | 420.0 |
