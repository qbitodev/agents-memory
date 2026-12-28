# Agent Memory Benchmark Scorecard

| Metric | Target | Actual | Status |
|---|---|---|---|
| Recall@5 (semantic) | >= 0.85 | 0.94 | PASS |
| Recall@5 (episodic) | >= 0.75 | 1.00 | PASS |
| Recall@5 (procedural) | >= 0.8 | 1.00 | PASS |
| Precision@5 | >= 0.7 | 0.77 | PASS |
| p95 latency (ms) | < 75 | 69.82 | PASS |

- provenance: `89f18d1` on Python 3.12.16 (Windows-11-10.0.26300-SP0), 2026-12-28T19:21:16+00:00
- fixtures evaluated: 71 (default 11 + pack 60)
- default suite passed: True; pack suite passed: true
- pack MRR@5 (reported only): 0.77

## Pack Recall@5 by tag (n >= 3, reported only)

| Tag | n | Recall@5 |
|---|---|---|
| architecture | 7 | 1.00 |
| bug | 3 | 1.00 |
| convention | 4 | 1.00 |
| deploy | 3 | 1.00 |
| hard | 12 | 0.92 |
| migration | 4 | 1.00 |
| open-loop | 3 | 1.00 |
| paraphrase | 13 | 1.00 |
| playbook | 6 | 1.00 |
| pr-decision | 3 | 1.00 |
| preference | 3 | 1.00 |
| terse | 4 | 1.00 |
| vocabulary | 7 | 0.86 |
| workflow | 3 | 1.00 |

## Abstention sweep (pack, reported only)

| --min-coverage | Mean Recall@5 | Precision@5 | Abstained on unanswerable |
|---|---|---|---|
| off | 0.98 | 0.77 | 0.00 of 8 |
| 0.4 | 0.94 | 0.77 | 0.75 of 8 |
| 0.5 | 0.94 | 0.87 | 0.88 of 8 |
| 0.6 | 0.85 | 0.92 | 0.88 of 8 |
| 0.7 | 0.66 | 0.97 | 0.88 of 8 |

