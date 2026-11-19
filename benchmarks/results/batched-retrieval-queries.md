# Batched retrieval and memory link queries (#4)

Ran `.venv/bin/python benchmarks/run_benchmark.py` before and after the change
on the same host (Python 3.12.16, SQLite 3.37.2, hash embeddings). The baseline
was `760b46d`; both runs evaluated 51 fixtures (11 default + 40 coding-agent).

| Scorecard metric | Before | After | Delta |
|---|---:|---:|---:|
| Recall@5 (semantic) | 1.00 | 1.00 | 0.00 |
| Recall@5 (episodic) | 1.00 | 1.00 | 0.00 |
| Recall@5 (procedural) | 1.00 | 1.00 | 0.00 |
| Precision@5 | 0.81 | 0.81 | 0.00 |
| p95 latency | 14.86 ms | 15.47 ms | +0.61 ms |

Both runs met every scorecard target, including p95 < 75 ms. The single-run
latency measurement does not show a speedup.

For statement counts, a separate `store.count_queries()` probe populated one
project scope with 24 semantic records across six distinct `topic:batchN`
entities, synced it, and called `hybrid_search` with all six tags and
`limit=24`. It then added 220 explicit links to one record and measured
`replace_explicit_links` for the same scope. The retrieval count excludes
SQLite's FTS5 internal trace statements; the number excludes transaction
control statements as well, as in `count_queries`.

| Operation | Before | After | Delta | Output (unchanged) |
|---|---:|---:|---:|---|
| `hybrid_search` top-level SQL statements | 19 | 14 | -5 | 24 results |
| `replace_explicit_links` SQL statements | 5 | 3 | -2 | 220 explicit links |
| Memory link `INSERT` statements (included above) | 3 | 1 | -2 | 220 inserted rows |
