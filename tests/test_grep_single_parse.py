"""Single-pass literal grep preserves raw lines and strict diagnostics."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from tests.invariants import assert_memory_invariants

from agent_memory import canonical_files
from agent_memory.config import MemoryConfig
from agent_memory.engine import MemoryEngine
from agent_memory.grep_surface import grep_memories


@pytest.mark.parametrize("pattern,context", [("needle", 0), ("needle", 1), ("absent", 2)])
@pytest.mark.parametrize("use_libyaml", [True, False])
def test_grep_reads_and_loads_each_file_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pattern: str,
    context: int,
    use_libyaml: bool,
) -> None:
    if not use_libyaml:
        monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    engine = MemoryEngine(
        config=MemoryConfig(
            global_dir=tmp_path / "global",
            project_dir=tmp_path / "project",
            project_name="test",
        )
    )
    try:
        assert_memory_invariants(engine)
        folder = tmp_path / "project" / "memories" / "semantic"
        folder.mkdir(parents=True, exist_ok=True)
        text = (
            '\ufeff---\nid: example\ncreated_at: "2026-02-02T00:00:00Z"\n'
            "status: verified\ncategories: [auth/oauth]\n---\n"
            "# Example\n\nbefore\nneedle\nafter\n"
        )
        files = {
            "a.md": text,
            "b.md": "---\nid: [\n---\nneedle\n",
            "c.md": "needle without frontmatter\n",
        }
        for name, content in files.items():
            (folder / name).write_text(content, encoding="utf-8")
        reads: Counter[Path] = Counter()
        read_text = Path.read_text

        def counted_read(path: Path, *args: object, **kwargs: object) -> str:
            reads[path] += 1
            return read_text(path, *args, **kwargs)

        with (
            patch.object(Path, "read_text", counted_read),
            patch.object(
                canonical_files, "load_frontmatter", wraps=canonical_files.load_frontmatter
            ) as loads,
        ):
            result = grep_memories(tmp_path / "project", pattern, context=context)
        assert reads == Counter({folder / name: 1 for name in files})
        assert loads.call_count == 2
        assert result == {
            "ok": True,
            "pattern": pattern,
            "regex": False,
            "ignore_case": False,
            "scanned_files": 1,
            "matches": []
            if pattern == "absent"
            else [
                {
                    "memory_id": "example",
                    "rel_path": "memories/semantic/a.md",
                    "summary": "Example",
                    "status": "verified",
                    "categories": ["auth/oauth"],
                    "line": 10,
                    "text": "before\nneedle\nafter" if context else "needle",
                }
            ],
            "truncated": False,
            "skipped": [
                {"path": "memories/semantic/b.md", "reason": "invalid_yaml"},
                {"path": "memories/semantic/c.md", "reason": "missing_frontmatter"},
            ],
        }
    finally:
        if engine.project_store is not None:
            engine.project_store.close()
        engine.global_store.close()


@pytest.mark.parametrize(
    "frontmatter,reason",
    [
        (
            '--- # document start\nid: example\ncreated_at: "2026-02-02"',
            "identity_mismatch",
        ),
        (
            'id: example\ncreated_at: "2026-02-02"\nsummary: "first\n---not-a-delimiter\nlast"',
            "unparsable_record",
        ),
    ],
)
def test_grep_preserves_legacy_divergent_envelope_diagnostics(
    tmp_path: Path, frontmatter: str, reason: str
) -> None:
    engine = MemoryEngine(
        config=MemoryConfig(
            global_dir=tmp_path / "global",
            project_dir=tmp_path / "project",
            project_name="test",
        )
    )
    try:
        assert_memory_invariants(engine)
        folder = tmp_path / "project" / "memories" / "semantic"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "divergent.md").write_text(f"---\n{frontmatter}\n---\nneedle\n", encoding="utf-8")
        assert grep_memories(tmp_path / "project", "needle", context=1) == {
            "ok": True,
            "pattern": "needle",
            "regex": False,
            "ignore_case": False,
            "scanned_files": 0,
            "matches": [],
            "truncated": False,
            "skipped": [{"path": "memories/semantic/divergent.md", "reason": reason}],
        }
    finally:
        if engine.project_store is not None:
            engine.project_store.close()
        engine.global_store.close()
