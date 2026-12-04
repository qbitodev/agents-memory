# Automatic link pair screening with math.sumprod

`memory_links._automatic_pair_scorer` screens candidate pairs with
`math.sumprod` and a Cauchy-Schwarz cutoff, then re-scores anything near
`AUTOMATIC_THRESHOLD` with the original sequential dot product. Stored scores,
threshold inclusivity and tie-breaking therefore stay bit-identical.

Ran `benchmarks/bench_cosine_pairs.py` on the same host (Windows, Python 3.12.16,
hash embeddings, 384 dimensions): 1000 records sharing one `topic:shared`
entity, one timed `memory add` per trial, five trials per revision, median
reported. The baseline is `199aec9` (pre-change master).

| Records | Corpus | Before | After | Delta |
|---:|---|---:|---:|---:|
| 1000 | shared | 10.37 s | 6.55 s | -3.82 s (-37%) |

An independent earlier pairing on the same host measured 8.77 s before and
5.78 s after, so the ratio is stable at roughly 1.6x.

The pair network is quadratic: a shared entity makes every record a candidate
of every other, so 1000 records score about 500k pairs at 384 dimensions. Those
dot products dominate `_refresh_touched_memory_links` and `_automatic_edges`,
and replacing the Python-level `sum(map(mul, ...))` loop with the C
implementation removes most of that cost.

Output is unchanged: `links_sha256`, `vector_sha256` and `hybrid_sha256` are
identical across both revisions, and both produced 3003 link rows. On Python
below 3.12, where `math.sumprod` is unavailable, the scorer falls back to the
original dot product and the pre-change score is reproduced exactly.
