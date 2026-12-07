"""Hypothesis state machine: arbitrary write/edit/delete/sync sequences keep every law.

Each step applies one public operation (or a hand edit to canonical Markdown
followed by ``sync()``) and the invariant oracle runs after every step, so a
sequence that leaves Markdown and SQLite out of step, leaks a secret or breaks
derived links is shrunk to a minimal reproduction.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule
from tests.invariants import assert_memory_invariants

from agent_memory.engine import MemoryEngine

SECRET = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123"
WORDS = ("sqlite", "markdown", "deploy", "rollback", "cache", "vector", "lint", "tests")

texts = st.lists(st.sampled_from(WORDS), min_size=2, max_size=5).map(" ".join)
types = st.sampled_from(["semantic", "episodic"])
scopes = st.sampled_from(["project", "global"])


class MemoryMachine(RuleBasedStateMachine):
    memories = Bundle("memories")

    def __init__(self) -> None:
        super().__init__()
        self.root = Path(tempfile.mkdtemp(prefix="am-state-"))
        self.engine = MemoryEngine(
            cwd=self.root, global_dir=self.root / "global", project_dir=self.root / "project"
        )

    def teardown(self) -> None:
        for store in self.engine.active_stores():
            store.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _path(self, memory_id: str) -> Path | None:
        for store in self.engine.active_stores():
            record = store.get_record(memory_id)
            if record is not None and record.rel_path:
                path = store.scope_dir / record.rel_path
                return path if path.is_file() else None
        return None

    @rule(target=memories, text=texts, type=types, scope=scopes, leak=st.booleans())
    def add(self, text: str, type: str, scope: str, leak: bool) -> str:
        body = f"\nToken {SECRET} in body." if leak else ""
        return self.engine.add(f"{text}{body}", type=type, scope=scope).id  # type: ignore[arg-type]

    @rule(memory_id=memories, text=texts, mode=st.sampled_from(["amend", "supersede"]))
    def correct(self, memory_id: str, text: str, mode: str) -> None:
        self.engine.correct(memory_id, f"corrected {text}", mode=mode, reason="fix")  # type: ignore[arg-type]

    @rule(target=memories, text=texts)
    def add_expired(self, text: str) -> str:
        return self.engine.add(f"short lived {text}", expires_at="2000-01-01T00:00:00Z").id

    @rule(memory_id=memories)
    def dispute(self, memory_id: str) -> None:
        self.engine.dispute(memory_id, "looks wrong")

    @rule(memory_id=memories)
    def forget(self, memory_id: str) -> None:
        self.engine.forget(memory_id)

    @rule(memory_id=memories, text=texts)
    def hand_edit_body(self, memory_id: str, text: str) -> None:
        path = self._path(memory_id)
        if path is not None:
            path.write_text(path.read_text(encoding="utf-8") + f"\n{text}\n", encoding="utf-8")
        self.engine.sync()

    @rule(memory_id=memories)
    def hand_delete(self, memory_id: str) -> None:
        path = self._path(memory_id)
        if path is not None:
            path.unlink()
        self.engine.sync()

    @rule()
    def gc(self) -> None:
        self.engine.gc(archive_days=1)

    @rule(scope=scopes)
    def export_import(self, scope: str) -> None:
        bundle = self.engine.export_bundle("all")
        self.engine.import_bundle(bundle, scope=scope)  # type: ignore[arg-type]

    @invariant()
    def laws_hold(self) -> None:
        assert_memory_invariants(self.engine)
        for path in self.root.rglob("*.md"):
            assert SECRET not in path.read_text(encoding="utf-8")


MemoryMachine.TestCase.settings = settings(
    max_examples=20,
    stateful_step_count=12,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
test_memory_machine = MemoryMachine.TestCase
