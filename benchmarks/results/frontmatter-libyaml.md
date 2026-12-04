# libyaml frontmatter parsing

`MemoryRecord.from_markdown` and `parse_canonical_text` now load frontmatter
through `models.load_frontmatter`, which prefers PyYAML's `CSafeLoader` (libyaml)
and falls back to `yaml.safe_load` for the inputs where the two loaders are
known to diverge: bare tags, embedded BOMs, tabs, `?` beside flow collections
and attached block-scalar comments.

Ran `benchmarks/bench_frontmatter.py` on the same host (Windows, Python 3.12.16,
PyYAML 6.0.4 with libyaml) against a disposable 1003-file vault: 1000 generated
semantic records plus three authored files exercising flow mappings, anchors and
an invalid document. Five timed `run_doctor` passes per configuration, median
reported.

| Configuration | Median `run_doctor` | Delta |
|---|---:|---:|
| Pure-Python `SafeLoader` (pre-change behaviour) | 2031 ms | — |
| `CSafeLoader` (libyaml) | 633 ms | -1398 ms (3.2x faster) |

The control run uses `--python-loader`, which removes `yaml.CSafeLoader` in
process and therefore executes the same `yaml.safe_load` path the pre-change
code used. A separate checkout of the pre-change revision measured 2450 ms,
consistent with the control.

Output is unchanged: both configurations produced the same `doctor_sha256` and
the same `parsers_sha256` over every file, so reports, diagnostics and
round-tripped records are identical. A differential check of
`models.load_frontmatter` against `yaml.safe_load` over 4033 generated documents
and 47 real frontmatter blocks from a populated scope found no differences.

The speedup requires a PyYAML build with libyaml, which the published wheels on
mainstream platforms include. Without it `load_frontmatter` calls
`yaml.safe_load` and behaves exactly as before.
