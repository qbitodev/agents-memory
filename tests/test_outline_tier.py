"""The ``outline`` disclosure tier: body heading structure, never body prose."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_memory import cli
from agent_memory.config import MemoryConfig
from agent_memory.disclosure import (
    OUTLINE_MAX_HEADINGS,
    format_memory_record,
    parse_disclosure_tier,
    project_record,
    slice_memory_content,
)
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord

BODY = """Intro prose that must stay hidden.

## Install
Run uv sync before anything else.

```bash
```not-a-close
        ```
# not a heading inside a fence
```

### Pitfalls ###
Never commit the token ghp_0123456789abcdefghijklmnopqrstuvwxyzAB here.
#not-a-heading"""


def _record() -> MemoryRecord:
    return MemoryRecord(id="mem_outline", type="skill", summary="Setup guide", body=BODY)


def test_outline_lists_headings_with_sliceable_line_numbers_and_no_prose() -> None:
    record = _record()
    payload = project_record(record, "outline")
    assert [(h["level"], h["heading"]) for h in payload["outline"]] == [
        (2, "Install"),
        (3, "Pitfalls"),
    ]
    for heading in payload["outline"]:
        sliced = slice_memory_content(record, start_line=heading["line"], end_line=heading["line"])
        assert heading["heading"] in sliced["content"]
    dumped = json.dumps(payload)
    for prose in ("Intro prose", "uv sync", "ghp_", "not a heading"):
        assert prose not in dumped
    assert payload["truncated"] is False
    assert len(format_memory_record(record, "outline")) < len(format_memory_record(record, "l2"))


def test_outline_is_bounded_and_reports_missing_headings() -> None:
    many = "\n".join(f"# Part {i}" for i in range(OUTLINE_MAX_HEADINGS + 5))
    payload = project_record(
        MemoryRecord(id="m", type="semantic", summary="s", body=many), "outline"
    )
    assert len(payload["outline"]) == OUTLINE_MAX_HEADINGS and payload["truncated"] is True
    plain = MemoryRecord(id="p", type="semantic", summary="Flat fact", body="no structure")
    assert "[outline: no headings]" in format_memory_record(plain, "outline")
    assert parse_disclosure_tier(" Outline ") == "outline"


def test_cli_search_and_recall_accept_outline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    eng = MemoryEngine(
        config=MemoryConfig(
            global_dir=tmp_path / "global", project_dir=tmp_path / "project", project_name="t"
        )
    )
    eng.add("Setup guide for the uv workspace\n\n" + BODY, entities=["tool:uv"])
    monkeypatch.setattr(cli, "MemoryEngine", lambda **kwargs: eng)
    try:
        assert cli.main(["--json", "search", "setup guide", "--tier", "outline"]) == 0
        hits = json.loads(capsys.readouterr().out)
        assert hits[0]["tier"] == "outline" and hits[0]["outline"][0]["heading"] == "Install"
        assert cli.main(["recall", "tool:uv", "--tier", "outline"]) == 0
        text = capsys.readouterr().out
        assert "## Install" in text and "uv sync" not in text
    finally:
        for store in eng.active_stores():
            store.close()
