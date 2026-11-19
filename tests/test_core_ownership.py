"""Core reconciliation reads only the records named by durable markers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from agent_memory.core_ownership import reconcile_core_ownership, render_owned_bullet
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord
from invariants import assert_memory_invariants


def _engine(tmp_path: Path) -> MemoryEngine:
    root = tmp_path / "engine"
    root.mkdir()
    return MemoryEngine(cwd=root, global_dir=root / "global", project_dir=root / "project")


@pytest.mark.parametrize("content", ["", "# Core memory\n", "- Human-authored rule\n"])
def test_unmarked_core_never_queries_records(tmp_path: Path, content: str) -> None:
    engine = _engine(tmp_path)
    store = engine.target_store()
    store.write_core_md(content)
    assert_memory_invariants(engine)
    with patch.object(store, "get_records", side_effect=AssertionError("record read")):
        with store.count_queries(max_queries=0):
            assert reconcile_core_ownership(store) == {"removed": 0, "errors": []}
    assert store.read_core_md() == content
    assert_memory_invariants(engine)


def test_reconciliation_loads_only_marked_owners(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    store = engine.target_store()
    eligible = store.upsert_record(
        MemoryRecord(id="mem_active", type="semantic", summary="Active", status="verified")
    )
    assert_memory_invariants(engine)
    archived = store.upsert_record(
        MemoryRecord(id="mem_archived", type="semantic", summary="Old", status="archived")
    )
    assert_memory_invariants(engine)
    store.upsert_record(MemoryRecord(id="mem_unmarked", type="semantic", summary="Unmarked"))
    assert_memory_invariants(engine)
    manual = "# Core memory\n\n- Manual rule\n"
    owned = render_owned_bullet(eligible.summary, eligible.id) + "\n"
    store.write_core_md(
        manual
        + owned
        + owned
        + render_owned_bullet(archived.summary, archived.id)
        + "\n- Missing <!-- memory:mem_missing -->\n"
    )
    with patch.object(store, "get_records", wraps=store.get_records) as get_records:
        with patch.object(store, "list_records", side_effect=AssertionError("full load")):
            assert reconcile_core_ownership(store) == {"removed": 2, "errors": []}
    get_records.assert_called_once_with([eligible.id, archived.id, "mem_missing"])
    assert store.read_core_md() == manual + owned + owned
    assert_memory_invariants(engine)

    store.write_core_md(manual)
    assert_memory_invariants(engine)
    with store.count_queries(max_queries=0):
        assert reconcile_core_ownership(store) == {"removed": 0, "errors": []}
    assert store.get_record(eligible.id) == eligible
    assert_memory_invariants(engine)


def test_failed_owner_lookup_preserves_core(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    store = engine.target_store()
    content = "- Rule <!-- memory:mem_owner -->\n"
    store.write_core_md(content)
    with patch.object(store, "get_records", side_effect=RuntimeError("unavailable")):
        assert reconcile_core_ownership(store) == {
            "removed": 0,
            "errors": ["get-records:RuntimeError"],
        }
    assert store.read_core_md() == content
    assert_memory_invariants(engine)
