"""Core reconciliation reads only the records named by durable markers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from agent_memory.core_ownership import reconcile_core_ownership, render_owned_bullet
from agent_memory.models import MemoryRecord
from agent_memory.store import ScopeStore


@pytest.mark.parametrize("content", ["", "# Core memory\n", "- Human-authored rule\n"])
def test_unmarked_core_never_queries_records(tmp_path: Path, content: str) -> None:
    store = ScopeStore(tmp_path / "store")
    store.write_core_md(content)
    with patch.object(store, "get_records", side_effect=AssertionError("record read")):
        with store.count_queries(max_queries=0):
            assert reconcile_core_ownership(store) == {"removed": 0, "errors": []}
    assert store.read_core_md() == content


def test_reconciliation_loads_only_marked_owners(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "store")
    eligible = store.upsert_record(
        MemoryRecord(id="mem_active", type="semantic", summary="Active", status="verified")
    )
    archived = store.upsert_record(
        MemoryRecord(id="mem_archived", type="semantic", summary="Old", status="archived")
    )
    store.upsert_record(MemoryRecord(id="mem_unmarked", type="semantic", summary="Unmarked"))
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

    store.write_core_md(manual)
    with store.count_queries(max_queries=0):
        assert reconcile_core_ownership(store) == {"removed": 0, "errors": []}
    assert store.get_record(eligible.id) == eligible


def test_failed_owner_lookup_preserves_core(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "store")
    content = "- Rule <!-- memory:mem_owner -->\n"
    store.write_core_md(content)
    with patch.object(store, "get_records", side_effect=RuntimeError("unavailable")):
        assert reconcile_core_ownership(store) == {
            "removed": 0,
            "errors": ["get-records:RuntimeError"],
        }
    assert store.read_core_md() == content
