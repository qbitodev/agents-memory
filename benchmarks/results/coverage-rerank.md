# Coverage rerank (roadmap M4)

> Provenance: this run recorded no commit, host or invocation. The numbers describe the pack corpus as it was at the time; today the pack is 38 records / 60 turns (52 answerable, 8 abstention) in `benchmarks/fixtures/coding_agent_eval.yaml`, so re-running the command may not reproduce these exact values.

`retrieval.coverage_rerank_weight = w` multiplies each fused score by
`1 + w * coverage`, where coverage is the fraction of query terms found in
the record (the same measure as `--min-coverage`). Off by default.

| w | Pack MRR@5 | Pack mean Recall@5 | Pack P@5 | Default MRR@5 | Default P@5 |
|---|---|---|---|---|---|
| 0 (default) | 0.842 | 0.98 | 0.758 | 1.000 | 0.927 |
| 0.25 | 0.939 | 0.98 | 0.742 | 1.000 | 0.927 |
| 0.5 | 0.968 | 1.00 | 0.731 | 1.000 | 0.927 |
| 1.0 | 0.971 | 1.00 | 0.681 | 1.000 | 0.855 |
| 2.0 | 0.981 | 1.00 | 0.631 | 1.000 | 0.800 |

At w = 0.5 the vocabulary-mismatch miss ("move session state off the cache")
is recovered: the FTS channel ranked it first, but weak hash-embedding vector
ranks had pushed it to 11th. Precision@5 drops 0.03 because more on-topic but
off-type records stay in the top 5. That metric counts any same-type result as
relevant, so the drop overstates the cost.

Decision: ship opt-in. The roadmap rule says a default change must hold every
metric, and Precision@5 does not hold. Users who care about first-hit ranking
can set `coverage_rerank_weight: 0.5`.
