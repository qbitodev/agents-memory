"""End-to-end demonstration of the agent_memory package.

Walks a coding agent through six staged operations in a fully isolated
temporary workspace, returning a structured summary dict. The module is
importable (``run_demo(tmp_root=...) -> dict``) and also runnable as a
script::

    python examples/demo_workflow.py

No network, no embeddings, no real global state: every scope lives under
``tmp_root`` (or a fresh ``tempfile.TemporaryDirectory`` when ``tmp_root``
is ``None``).
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from agent_memory.engine import MemoryEngine
from agent_memory.models import CandidateAtom, TelemetryItem

DEMO_SESSION_ID = "demo-session-001"


def _seed_repo(repo_root: Path) -> Path:
    """Seed canonical importable docs (README, CONTRIBUTING, an ADR) into ``repo_root``."""
    repo_root.mkdir(parents=True, exist_ok=True)
    (repo_root / "README.md").write_text(
        "# Sample Project\n\n"
        "A demo project that uses SQLite in WAL mode for agent memory storage.\n",
        encoding="utf-8",
    )
    (repo_root / "CONTRIBUTING.md").write_text(
        "# Contributing\n\n"
        "Always run `make lint` before opening a pull request.\n",
        encoding="utf-8",
    )
    adr_dir = repo_root / "docs" / "adr"
    adr_dir.mkdir(parents=True, exist_ok=True)
    (adr_dir / "0001-database.md").write_text(
        "# ADR 0001: Use SQLite with WAL Mode\n\n"
        "We chose SQLite for local-first storage and WAL journaling for\n"
        "concurrent read/write safety across agent sessions.\n",
        encoding="utf-8",
    )
    return repo_root


def run_demo(tmp_root: Path | None = None) -> dict[str, Any]:
    """Run the 6-stage demo workflow and return a structured summary dict.

    Args:
        tmp_root: Optional path for the isolated workspace. When ``None`` a
            fresh ``tempfile.TemporaryDirectory`` is created and removed
            before the function returns.

    Returns:
        A dict with keys ``step1_imported``, ``step2_added``,
        ``step3_consolidate``, ``step4_search``, ``step4_recall``,
        ``step5_dispute``, ``step5_review``, ``step6_bundle``,
        ``workspace``.
    """
    owns_dir = tmp_root is None
    base = (
        Path(tmp_root).resolve()
        if tmp_root is not None
        else Path(tempfile.mkdtemp(prefix="agent_memory_demo_"))
    )
    try:
        cwd = base / "workspace"
        project_repo = cwd / "project_repo"
        global_home = cwd / "global_home"
        cwd.mkdir(parents=True, exist_ok=True)
        _seed_repo(project_repo)

        engine = MemoryEngine(
            cwd=cwd,
            global_dir=global_home,
            project_dir=project_repo,
        )

        imported = engine.import_project_docs(repo_root=project_repo)

        added_ids: list[str] = []
        added_ids.append(
            engine.add(
                content="# Always use type hints\n"
                "Type hints keep the agent's recall sharper.",
                scope="global",
                type="semantic",
            ).id
        )
        added_ids.append(
            engine.add(
                content="# Prefer pytest\n"
                "Use pytest, with parametrize, for table-driven cases.",
                scope="global",
                type="semantic",
            ).id
        )
        added_ids.append(
            engine.add(
                content="# Run make lint before opening a PR\n"
                "Skip the slow CI feedback loop.",
                scope="project",
                type="semantic",
            ).id
        )

        sem_atom = CandidateAtom(
            type="semantic",
            summary="Project uses SQLite with WAL journaling for memory.db and a 30s busy timeout.",
            body="Verified via drop-in replacement during the demo session.",
            confidence="verified",
            entities=["topic:sqlite", "topic:wal"],
        )
        epi_atom = CandidateAtom(
            type="episodic",
            summary="Spent the morning wiring the demo workflow from import through session_start.",
            entities=["topic:demo"],
        )
        proc_atom = CandidateAtom(
            type="procedural",
            summary="How to run the agent_memory demo workflow end to end.",
            body=(
                "1. python examples/demo_workflow.py\n"
                "2. inspect the pprint output for all 6 stages\n"
                "3. re-run with a custom tmp_root for isolation tests"
            ),
            confidence="verified",
            trigger={"match": "demo workflow"},
        )
        telemetry: list[TelemetryItem] = []
        if imported:
            telemetry.append(
                TelemetryItem(
                    memory_id=imported[0].id,
                    label="used",
                    reason="referenced during demo bootstrapping",
                )
            )
        consolidate_result = engine.consolidate(
            session_id=DEMO_SESSION_ID,
            atoms=[sem_atom, epi_atom, proc_atom],
            telemetry=telemetry,
            open_loops=[
                "Add entity-graph visualisation to session-start bundle",
                "Wire retrieval into the CLI recall command",
            ],
            scope="project",
        )

        search_hits = engine.search(
            "SQLite WAL memory",
            scope="all",
            limit=5,
        )
        recall_result = engine.recall(
            entity="path:docs/adr/0001-database.md",
            limit=5,
        )

        dispute_summary: str | None = None
        if imported:
            dispute_rec = engine.dispute(
                imported[0].id,
                reason="Superseded by ADR 0002 (draft in flight).",
            )
            dispute_summary = dispute_rec.summary if dispute_rec else None

        review_payload: dict[str, Any] = {"list": engine.review(action="list")}
        listed_items = review_payload["list"].get("items") or []
        if listed_items:
            staged_id = listed_items[0]["id"]
            review_payload["approve"] = engine.review(
                action="approve",
                memory_id=staged_id,
                promote_to_core=True,
            )

        bundle = engine.session_start(
            touched_files=["README.md"],
            task_hint="review wiring for the demo workflow",
        )
        sections = bundle.get("sections") or {}

        return {
            "step1_imported": len(imported),
            "step1_records": [r.summary for r in imported],
            "step2_added": added_ids,
            "step3_consolidate": {
                "session_id": consolidate_result.get("session_id"),
                "created": len(consolidate_result.get("created", []) or []),
                "merged": len(consolidate_result.get("merged", []) or []),
                "staged": len(consolidate_result.get("staged", []) or []),
                "superseded": len(consolidate_result.get("superseded", []) or []),
                "skipped": len(consolidate_result.get("skipped", []) or []),
                "open_loops": consolidate_result.get("open_loops", []),
                "working_state_present": consolidate_result.get("working_state") is not None,
            },
            "step4_search": {
                "hit_count": len(search_hits),
                "summaries": [hit.record.summary for hit in search_hits[:3]],
            },
            "step4_recall": {
                "entity": recall_result["entity"],
                "record_count": len(recall_result["records"]),
                "related_entities": list(recall_result["related_entities"])[:5],
                "formatted_present": bool(recall_result["formatted"]),
            },
            "step5_dispute": dispute_summary,
            "step5_review": review_payload,
            "step6_bundle": {
                "text_present": bool(bundle.get("text")),
                "injected_ids": list(bundle.get("injected_ids") or []),
                "sections_keys": sorted(sections.keys()),
                "core_md_chars": len(str(sections.get("core_md") or "")),
                "open_loops": list(sections.get("open_loops") or []),
            },
            "workspace": str(cwd),
        }
    finally:
        if owns_dir:
            shutil.rmtree(base, ignore_errors=True)


def main() -> int:
    """CLI entry point: run ``run_demo()`` and pprint the structured summary."""
    started = time.monotonic()
    summary = run_demo()
    summary["wall_seconds"] = round(time.monotonic() - started, 3)
    try:
        from pprint import pp
    except ImportError:  # pragma: no cover - Python <3.8 fallback
        from pprint import pprint

        pprint(summary, sort_dicts=True, width=110)  # type: ignore[name-defined]
    else:
        pp(summary, sort_dicts=True, width=110)
    return 0


if __name__ == "__main__":
    sys.exit(main())
