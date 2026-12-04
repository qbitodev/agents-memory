"""Core reconciliation reads only the records named by durable markers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from agent_memory.core_ownership import reconcile_core_ownership
from agent_memory.engine import MemoryEngine
from invariants import assert_memory_invariants


def _engine(tmp_path: Path) -> MemoryEngine:
    root = tmp_path / "engine"
    root.mkdir()
    return MemoryEngine(cwd=root, global_dir=root / "global", project_dir=root / "project")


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
