---
name: release-checklist
description: Cut an agent-memory release with scripts/release.py — verify version parity across pyproject.toml, __init__.py, cli.py, uv.lock, CHANGELOG.md and installed metadata, generate release notes, create the annotated tag and update the changelog.
---

# Release Checklist

Releases are cut locally with `scripts/release.py`; there is no CI release
pipeline. The script verifies version parity, writes a release-notes bundle to
`dist/`, and (optionally) creates the annotated git tag.

## 1. Precondition: the quality gate is green

```bash
./scripts/check_all.sh
```

Do not cut a release from a red gate. The gate itself runs
`release.py --check`, so version parity is already exercised.

## 2. Bump the version everywhere it lives

The version must be identical in all of these places — `release.py --check`
verifies each pair:

1. `pyproject.toml` → `[project] version` (the source of truth).
2. `src/agent_memory/__init__.py` → `__version__ = "X.Y.Z"`.
3. `src/agent_memory/cli.py` → `version="%(prog)s X.Y.Z"` (parsed by the regex
   `version="%\(prog\)s\s+([^"]+)"`).
4. `uv.lock` → the `agent-memory` package entry (`uv lock` refreshes it after
   the `pyproject.toml` bump; do not hand-edit the lock).
5. Installed distribution metadata → `importlib.metadata.version("agent-memory")`.
   After bumping, reinstall so metadata matches:
   `uv pip install --no-deps -e .`
6. `CHANGELOG.md` → a populated `## [X.Y.Z] - YYYY-MM-DD` section must exist
   for the new version (Keep a Changelog format, ≥ 3 body lines).

Bump parity fails hard with per-location errors, e.g. `src/agent_memory/
__init__.py __version__ is '0.2.9', expected '0.3.1'`, or
`agent-memory installed distribution metadata is missing; run
uv pip install --no-deps -e .`.

## 3. Write the changelog section

Add the new section at the top of `CHANGELOG.md` (below the header, above
`## [Unreleased]` content when cutting from it):

```markdown
## [0.4.0] - 2026-07-15

### Added
- ...

### Fixed
- ...
```

Section headings follow Keep a Changelog: `Added`, `Fixed`, `Changed`,
`Documentation`, `Testing & Quality`. Move relevant bullets out of
`## [Unreleased]` into the new section rather than duplicating them.

## 4. Generate release notes and verify parity

```bash
.venv/bin/python scripts/release.py --check
.venv/bin/python scripts/release.py --output-dir dist
```

`--check` exits 0 and prints `Release parity verified for vX.Y.Z (...)` when
all six locations agree. Without `--check`, the script requires parity, then
writes `dist/release-notes-vX.Y.Z.md` containing:

- the curated `## [X.Y.Z]` section extracted from `CHANGELOG.md`, and
- an "Automated Commit Log Summary" rendered from conventional commits since
  the previous git tag (`generate_release_notes.py` buckets `feat:` → Added,
  `fix:` → Fixed, `refactor:`/`perf:` → Changed, `docs:` → Documentation,
  `test:`/`chore:`/`build:` → Testing & Quality; non-conventional subjects
  land under Changed with their short SHA).

To preview the commit-log rendering alone (no files written):

```bash
.venv/bin/python scripts/generate_release_notes.py --from-ref v0.3.0 --to-ref HEAD
```

## 5. Tag the release

```bash
.venv/bin/python scripts/release.py --tag              # creates annotated tag vX.Y.Z
.venv/bin/python scripts/release.py --tag --dry-run    # preview only, no tag created
```

The tag message is the generated release-notes file
(`git tag -a vX.Y.Z -F dist/release-notes-vX.Y.Z.md`). The tag is created
locally; push it explicitly when ready (`git push origin vX.Y.Z`). Review the
diff and staged files before committing the version bump, changelog and
regenerated `uv.lock` / `docs/CLI_AND_MCP_REFERENCE.md` together.

## 6. Post-release checks

```bash
.venv/bin/python scripts/release.py --check          # still green after tagging
.venv/bin/memory --version                            # prints the new version
git tag --sort=-creatordate | head -3                 # newest tag on top
```

Confirm the next development cycle: move remaining items into a fresh
`## [Unreleased]` section, and remember that `release.py --check` will now
expect the *new* version in the changelog — the old section stays as history.

## Common failure modes

- **`CHANGELOG.md has no release notes section for [X.Y.Z]`** — add the
  `## [X.Y.Z]` section before running with `--check`.
- **Installed metadata missing or stale** — run `uv pip install --no-deps -e .`
  after the version bump; an editable install without a rebuild keeps the old
  metadata.
- **`uv.lock agent-memory version is None/old`** — run `uv lock` (or
  `uv pip install -e ".[dev]"`, which re-locks) after bumping `pyproject.toml`.
- **`--tag` fails on an existing tag** — the version was already released;
  either the bump was not applied or you are re-cutting. Fix the version
  rather than force-moving the tag.
- **`collect_git_commits` picks the wrong range** — it starts from the newest
  existing tag; if the tag for the previous release is missing locally, fetch
  tags first (`git fetch --tags`).
