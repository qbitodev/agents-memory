"""Stateful multi-agent invariant tests (qa-kimi).

Replaces a pile of synthetic ``Test*`` classes with one reusable invariant
oracle (:func:`invariants.assert_memory_invariants`) driven through a
stateful multi-agent workflow. After *every* operation the store must still
satisfy the five system laws: Markdown <-> SQLite bijection (with ``sync()``
a no-op), index parity (FTS / vectors / entity graph), zero secret leakage
on disk or in the index, provenance plus one staged L3 candidate per source,
and retrieval that honours its token budget without leaking filtered rows.
The same oracle also runs against a populated disposable vault that mirrors
the real store's shape, so the laws are checked on canonical data too.
"""

from __future__ import annotations

from pathlib import Path

from agent_memory.engine import MemoryEngine
from agent_memory.models import SessionWorkingState
from invariants import assert_memory_invariants

SECRETS = (
    "sk-" + "proj-" + ("a1b2c3d4" * 3),
    "ghp_" + "abcdefghijklmnopqrstuvwxyz",
    "AKIA" + "IOSFODNN7EXAMPLE",
)

AGENTS = ("droid", "kimi", "omp", "claude")

# Distinct vocabulary per agent. Two atoms that differ only by the agent name
# score ~0.83 Jaccard, above the L2 merge threshold (0.75), so the second
# agent's atom would be merged away and its provenance lost.
# (fact summary, fact entities, event summary, event entities)
AGENT_PAYLOADS = {
    "droid": (
        "ScopeStore writes canonical Markdown documents before indexing them. "
        "Files under memories/ stay the source of truth.",
        ["path:src/agent_memory/store.py", "topic:markdown-layout"],
        "Counted table rows in the crew store during the audit.",
        ["topic:row-audit", "topic:sqlite-tables"],
    ),
    "kimi": (
        "The memory database uses write-ahead logging, confirmed by the pragma. "
        "Inspected the live SQLite header with a read-only connection.",
        ["path:src/agent_memory/store.py", "topic:wal-journal"],
        "Traced the supersedes chain while reviewing a staged promotion.",
        ["topic:promotion-chain", "topic:review-queue"],
    ),
    "omp": (
        "Reciprocal rank fusion combines lexical, graph and dense channels. "
        "The project scope receives a 1.15 boost.",
        ["path:src/agent_memory/retrieval.py", "topic:rank-fusion"],
        "Benchmarked query latency across the three retrieval channels.",
        ["topic:latency", "topic:channel-ranking"],
    ),
    "claude": (
        "Entity co-occurrence links are rebuilt from the persisted frontmatter. "
        "The graph is a derived index, not the source of truth.",
        ["path:src/agent_memory/retrieval.py", "topic:entity-graph"],
        "Rejected a corrupted frontmatter file and re-synced the index.",
        ["topic:corruption", "topic:resync"],
    ),
}


def _engine(tmp_path: Path, name: str = "scope") -> MemoryEngine:
    """An engine whose global and project scopes live under ``tmp_path``."""
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    return MemoryEngine(cwd=root, global_dir=root / "global", project_dir=root / "project")


def _add_seeded_memories(engine: MemoryEngine) -> list[str]:
    """Add semantic / episodic / procedural memories carrying secrets."""
    seeds = [
        (f"# Deploy key\nUse {SECRETS[0]} for the production deploy.", "semantic", None),
        ("# Incident log\nThe token was rotated.", "episodic", [f"topic:{SECRETS[1]}"]),
        (
            "# Rotate credentials\n1. Revoke the old key.\n"
            f"2. Issue a new one (never paste {SECRETS[2]} into a file).",
            "procedural",
            None,
        ),
        ("# Global preference\nPrefer pytest over unittest.", "semantic", None),
    ]
    ids: list[str] = []
    for content, kind, entities in seeds:
        scope = "global" if "pytest" in content else "project"
        ids.append(engine.add(content=content, scope=scope, type=kind, entities=entities).id)
        assert_memory_invariants(engine)
    return ids


def _consolidate_across_agents(engine: MemoryEngine) -> list[str]:
    """Each agent submits its own Tier-1 payload."""
    created: list[str] = []
    for agent in AGENTS:
        fact, fact_entities, event, event_entities = AGENT_PAYLOADS[agent]
        result = engine.consolidate(
            session_id=f"crew-{agent}",
            atoms=[
                {
                    "type": "semantic",
                    "summary": fact,
                    "body": "",
                    "confidence": "agent-inferred",
                    "entities": fact_entities,
                },
                {
                    "type": "episodic",
                    "summary": event,
                    "body": "",
                    "confidence": "agent-inferred",
                    "entities": event_entities,
                },
            ],
            open_loops=[f"{agent}: follow up on the L3 promotion gate"],
            scope="project",
            agent=agent,
        )
        assert result["created"], result
        assert not result["merged"], result
        created.extend(result["created"])
        assert_memory_invariants(engine)
    return created


def _apply_telemetry(engine: MemoryEngine, memory_id: str) -> None:
    """Every label, spelled with both ``label`` and ``outcome`` keys."""
    assert engine.project_store is not None
    engine.project_store.save_working_state(
        SessionWorkingState(session_id="crew-telemetry", injected_memory_ids=[memory_id])
    )

    def send(target: str, label: str) -> None:
        engine.consolidate(
            session_id="crew-telemetry",
            atoms=[],
            telemetry=[
                {
                    "memory_id": target,
                    "label": label,
                    "outcome": label,
                    "reason": f"{label} feedback",
                }
            ],
            scope="project",
            agent="kimi",
        )
        assert_memory_invariants(engine)

    for label in ("used", "used", "ignored"):
        send(memory_id, label)

    other = engine.add(
        content="# Stale fact\nThis is no longer true.", scope="project", type="semantic"
    ).id
    assert_memory_invariants(engine)
    engine.project_store.save_working_state(
        SessionWorkingState(session_id="crew-telemetry", injected_memory_ids=[other])
    )
    send(other, "harmful")


def _review_cycle(engine: MemoryEngine) -> None:
    """Dispute, then reject and approve staged items."""
    target = engine.add(
        content="# Outdated convention\nWe still deploy on Fridays.",
        scope="project",
        type="semantic",
    ).id
    assert_memory_invariants(engine)

    engine.dispute(target, reason="Superseded by the new deploy policy.")
    assert_memory_invariants(engine)

    items = engine.review(action="list").get("items") or []
    assert items
    for item in items[:2]:
        engine.review(action="reject", memory_id=item["id"])
        assert_memory_invariants(engine)

    fresh = engine.add(
        content="# Kept convention\nAlways run make lint before a PR.",
        scope="project",
        type="semantic",
    ).id
    assert_memory_invariants(engine)
    engine.dispute(fresh, reason="Promote to core instead.")
    assert_memory_invariants(engine)
    staged = [
        i["id"] for i in (engine.review(action="list").get("items") or []) if i["id"] == fresh
    ]
    if staged:
        engine.review(action="approve", memory_id=staged[0], promote_to_core=True)
        assert_memory_invariants(engine)


def _corrupt_and_resync(engine: MemoryEngine) -> None:
    """Edit, corrupt, and delete Markdown on disk, then let sync() reconcile."""
    store = engine.project_store
    assert store is not None
    files = sorted(
        p for p in (Path(store.scope_dir) / "memories").rglob("*.md") if p.name != "core.md"
    )
    assert files, "expected seeded Markdown files"

    files[0].write_text(
        files[0].read_text(encoding="utf-8") + "\n\nAn extra trailing paragraph.\n",
        encoding="utf-8",
    )
    engine.sync()
    assert_memory_invariants(engine)

    files[1].write_text(
        "---\nid: broken\n  bad: [unclosed\n---\n\nbody without valid frontmatter\n",
        encoding="utf-8",
    )
    engine.sync()
    assert_memory_invariants(engine)

    stray = Path(store.scope_dir) / "memories" / "semantic" / "stray.md"
    stray.write_text("just some prose, no frontmatter at all\n", encoding="utf-8")
    engine.sync()
    assert_memory_invariants(engine)

    files[2].unlink()
    engine.sync()
    assert_memory_invariants(engine)


def test_add_memories_with_embedded_secrets_keeps_every_law(tmp_path):
    """Secrets in summary, body, and entities must never reach disk."""
    engine = _engine(tmp_path)
    ids = _add_seeded_memories(engine)
    assert len(ids) == 4
    for secret in SECRETS:
        for path in Path(engine.project_store.scope_dir).rglob("*.md"):
            assert secret not in path.read_text(encoding="utf-8"), f"secret leaked into {path}"


def test_multi_agent_consolidation_keeps_every_law(tmp_path):
    """Four agents consolidate Tier-1 payloads into the same scope."""
    engine = _engine(tmp_path)
    _add_seeded_memories(engine)
    created = _consolidate_across_agents(engine)
    assert len(created) == len(AGENTS) * 2


def test_telemetry_with_both_key_spellings_keeps_every_law(tmp_path):
    """``label`` and ``outcome`` spellings are both honoured."""
    engine = _engine(tmp_path)
    _add_seeded_memories(engine)
    target = engine.add(
        content="# Frequently used\nAlways use WAL for concurrent access.",
        scope="project",
        type="semantic",
    ).id
    assert_memory_invariants(engine)
    _apply_telemetry(engine, target)


def test_dispute_approve_reject_keeps_every_law(tmp_path):
    """The review queue is exercised in both directions."""
    engine = _engine(tmp_path)
    _add_seeded_memories(engine)
    _consolidate_across_agents(engine)
    _review_cycle(engine)


def test_markdown_corruption_and_deletion_recovers_on_sync(tmp_path):
    """Bad files on disk are tolerated, and the index converges again."""
    engine = _engine(tmp_path)
    _add_seeded_memories(engine)
    _corrupt_and_resync(engine)


def test_gc_keeps_every_law(tmp_path):
    """Garbage collection must not break the bijection or the index."""
    engine = _engine(tmp_path)
    _add_seeded_memories(engine)
    _consolidate_across_agents(engine)
    engine.gc(archive_days=0)
    assert_memory_invariants(engine)
    engine.sync()
    assert_memory_invariants(engine)


def test_live_project_store_satisfies_every_law(tmp_path):
    """A populated project store must satisfy every law on real canonical data.

    This originally opened the developer's live project and global stores. It
    now builds the same populated shape under ``tmp_path`` (seeded memories plus
    multi-agent consolidation), so the oracle still runs against canonical
    Markdown and a full derived index, including vector parity, without reading
    or writing live memory.
    """
    engine = _engine(tmp_path, name="populated")
    _add_seeded_memories(engine)
    _consolidate_across_agents(engine)
    engine.sync()
    assert engine.project_store is not None
    project_markdown = list((engine.project_store.scope_dir / "memories").rglob("*.md"))
    assert len(project_markdown) > 1
    assert_memory_invariants(engine)
