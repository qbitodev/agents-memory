# Per-channel candidate pool

> Provenance: this run recorded no commit, host or invocation. The numbers describe the pack corpus as it was at the time; today the pack is 38 records / 60 turns (52 answerable, 8 abstention) in `benchmarks/fixtures/coding_agent_eval.yaml`, so re-running the command may not reproduce these exact values.

`hybrid_search` takes `max(3 * limit, CANDIDATE_FLOOR)` candidates from each
channel before RRF fusion. At `limit = 5` the old floor of 30 truncated
channels where a relevant record ranked between 31st and 60th, so it lost the
RRF contribution from those channels.

| Floor | Coverage rerank w | Pack MRR@5 | Pack mean Recall@5 | Pack P@5 | Pack p95 ms | Default MRR@5 | Default P@5 |
|---|---|---|---|---|---|---|---|
| 30 (old) | 0 | 0.842 | 0.98 | 0.758 | 14.6 | 1.000 | 0.927 |
| 30 (old) | 0.5 | 0.968 | 1.00 | 0.731 | 18.3 | 1.000 | 0.927 |
| **60 (new)** | 0 | 0.842 | 0.98 | 0.796 | 19.2 | 1.000 | 0.927 |
| **60 (new)** | 0.5 | 0.968 | 1.00 | 0.758 | 21.5 | 1.000 | 0.927 |
| 100 | 0 | 0.842 | 0.98 | 0.796 | 16.0 | 1.000 | 0.927 |
| 100 | 0.5 | 0.968 | 1.00 | 0.758 | 21.5 | 1.000 | 0.927 |

A floor of 60 raises pack Precision@5 by 0.04, leaves MRR@5 and recall
unchanged, and costs about 5 ms of p95 latency (the target is under 75 ms).
Going above 60 adds nothing. Caveat: the pack corpus had about 70 records at the time of this run, so
a floor of 60 nearly covers it; real vaults are larger and the per-channel
cost grows linearly with the floor.

With the new floor, `coverage_rerank_weight = 0.5` matches the old default's
Precision@5 (0.758) while raising MRR@5 from 0.84 to 0.97.
