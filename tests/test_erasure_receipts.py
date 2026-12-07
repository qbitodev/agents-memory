"""Content-free erasure receipts on forget (engine, CLI and MCP)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.invariants import assert_memory_invariants

from agent_memory import cli, mcp_server
from agent_memory.config import MemoryConfig
from agent_memory.engine import MemoryEngine
from agent_memory.erasure import read_erasure_receipts, receipts_path

SECRET_CONTENT = "Deploy password hunter2 lives in the vault note about orchids"


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eng = MemoryEngine(
        config=MemoryConfig(
            global_dir=tmp_path / "global", project_dir=tmp_path / "project", project_name="t"
        )
    )
    monkeypatch.setattr(cli, "MemoryEngine", lambda **kwargs: eng)
    monkeypatch.setattr(mcp_server, "_engine", lambda: eng)
    yield eng
    for store in eng.active_stores():
        store.close()


def test_forget_writes_receipt_without_content(engine) -> None:
    record = engine.add(SECRET_CONTENT, entities=["topic:orchids"])
    erased = engine.erase(record.id, reason="user asked; token ghp_" + "a" * 36)
    assert erased["deleted"] is True
    assert engine.project_store.get_record(record.id) is None
    receipts = read_erasure_receipts(engine.project_store.scope_dir)
    assert [r["memory_id"] for r in receipts] == [record.id]
    raw = receipts_path(engine.project_store.scope_dir).read_text(encoding="utf-8")
    for leaked in ("hunter2", "orchids", "vault", "ghp_" + "a" * 36):
        assert leaked not in raw
    assert receipts[0]["scope"] == "project" and receipts[0]["erased_at"]
    assert "rel_path" not in receipts[0]
    assert_memory_invariants(engine)


def test_forget_of_unknown_id_writes_no_receipt(engine) -> None:
    assert engine.erase("mem_missing") == {"id": "mem_missing", "deleted": False}
    assert engine.forget("mem_missing") is False
    assert read_erasure_receipts(engine.project_store.scope_dir) == []


def test_cli_and_mcp_forget_return_receipts(engine, capsys: pytest.CaptureFixture[str]) -> None:
    first = engine.add("Use uv for installs")
    second = engine.add("Sign release tags")
    assert cli.main(["forget", first.id, "--reason", "obsolete"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["receipt"]["reason"] == "obsolete" and out["receipt"]["erased_by"] == "cli"
    mcp_out = json.loads(mcp_server.memory_forget(second.id, reason="dup"))
    assert mcp_out["receipt"]["erased_by"] == "mcp"
    ids = [r["memory_id"] for r in read_erasure_receipts(engine.project_store.scope_dir)]
    assert ids == [first.id, second.id]
    assert_memory_invariants(engine)


def test_symlinked_receipt_path_is_refused(engine, tmp_path: Path) -> None:
    record = engine.add("Short lived fact")
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (engine.project_store.scope_dir / "receipts").symlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")
    with pytest.raises(ValueError, match="invalid_receipt_path"):
        engine.erase(record.id)
    assert not any(outside.iterdir())
    assert engine.project_store.get_record(record.id) is not None


def test_no_receipt_when_markdown_file_survives(engine, monkeypatch: pytest.MonkeyPatch) -> None:
    record = engine.add("Fact whose file cannot be unlinked")

    def refuse_unlink(self: Path, missing_ok: bool = False) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(Path, "unlink", refuse_unlink)
    erased = engine.erase(record.id)
    assert erased["deleted"] is False and erased["error"] == "markdown_not_removed"
    assert read_erasure_receipts(engine.project_store.scope_dir) == []


def test_receipt_written_when_file_is_still_owned_by_another_record(engine) -> None:
    record = engine.add("Shared path fact")
    twin = engine.add("Twin fact")
    store = engine.project_store
    with store.conn:
        store.conn.execute(
            "UPDATE memories SET rel_path = ? WHERE id = ?", (record.rel_path, twin.id)
        )
    erased = engine.erase(record.id)
    assert erased["deleted"] is True and erased["receipt"]["memory_id"] == record.id
