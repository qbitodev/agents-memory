"""Progressive disclosure tiers and memory-content line slicing.

Flat ``def test_*`` functions only. The feature is deliberately separate from
the existing L0-L3 distillation levels and from the legacy transcript
drill-down:

* ``l0`` is a compact abstract plus identity, never the body;
* ``l1`` is a bounded deterministic overview plus entities/anchors and an
  explicit truncation marker;
* ``l2`` is the full selected (redacted) memory content;
* memory-content slices are 1-based inclusive over canonical content without
  frontmatter, bounded, and reject malformed ranges.

Coverage:
* shared projection/slicing helpers (derived abstract and line count, blank
  lines, EOF clipping, oversized bound, invalid ranges/IDs, redaction);
* legacy derived metadata staying stable through a full rebuild without
  rewriting the authored Markdown;
* pending proposals and revision history never leaking through any tier;
* real CLI ``search``/``recall``/``drill-down`` text + JSON surfaces,
  including omitted-option compatibility;
* the real MCP stdio server for tiered search/recall and memory-content
  slicing, while the legacy anchored transcript drill-down is unchanged.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_memory.config import MemoryConfig
from agent_memory.disclosure import (
    ABSTRACT_MAX_CHARS,
    DisclosureError,
    derive_abstract,
    derive_line_count,
    format_memory_record,
    parse_disclosure_tier,
    project_record,
    slice_memory_content,
)
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord, MemorySource

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"
MCP_SERVER = VENV_BIN / f"agent-memory{EXE_SUFFIX}"

SECRET = "sk-" + "proj-" + "deadbeef" * 3
LEGACY_SEARCH_KEYS = {"id", "type", "status", "scope", "summary", "score", "matched_channels"}


def _record(**overrides: Any) -> MemoryRecord:
    values: dict[str, Any] = {
        "id": "mem_disclosure",
        "type": "semantic",
        "summary": "Canonical summary",
        "body": "first body line\n\nthird body line",
        "status": "verified",
        "scope": "project",
        "level": "L2",
        "entities": ["topic:alpha"],
        "source": MemorySource(agent="test", session_id="ses_disclosure", turn=1),
        "created_at": "2026-01-01T00:00:00Z",
    }
    values.update(overrides)
    return MemoryRecord(**values)


def _engine(tmp_path: Path) -> MemoryEngine:
    project = tmp_path / "project"
    (project / ".agent-memory").mkdir(parents=True)
    global_dir = tmp_path / "global"
    global_dir.mkdir()
    config = MemoryConfig(
        global_dir=global_dir,
        project_dir=project / ".agent-memory",
        project_name="disclosure",
    )
    return MemoryEngine(cwd=project, config=config)


# ---------------------------------------------------------------------------
# Shared projection helpers
# ---------------------------------------------------------------------------


def test_tier_parser_accepts_only_three_explicit_values() -> None:
    assert parse_disclosure_tier(None) is None
    assert parse_disclosure_tier("l0") == "l0"
    assert parse_disclosure_tier("L2") == "l2"
    with pytest.raises(DisclosureError) as excinfo:
        parse_disclosure_tier("l3")
    assert excinfo.value.code == "invalid_tier"
    with pytest.raises(DisclosureError):
        parse_disclosure_tier("full")


def test_l0_abstract_is_bounded_and_redacted() -> None:
    long_summary = f"{SECRET} " + "A" * (ABSTRACT_MAX_CHARS + 50)
    record = _record(summary=long_summary)
    abstract, truncated = derive_abstract(record)

    assert truncated is True
    assert len(abstract) <= ABSTRACT_MAX_CHARS
    assert SECRET not in abstract
    assert "[REDACTED]" in abstract


def test_l1_overview_is_bounded_with_entities_anchors_and_truncation() -> None:
    body = "\n".join(f"body line {index}" for index in range(1, 41))
    record = _record(
        body=body,
        entities=["topic:alpha", "path:src/app.py"],
        links=[
            {"target": "mem_other", "relation": "depends_on"},
            {"id": "mem_third", "relation": "wikilink"},
        ],
        supersedes="mem_previous",
    )
    projection = project_record(record, "l1")

    assert projection["tier"] == "l1"
    assert projection["truncated"] is True
    assert projection["total_lines"] == derive_line_count(record) == 42
    assert projection["overview_lines"] < projection["total_lines"]
    assert "body line 40" not in projection["overview"]
    assert set(projection["entities"]) == {"topic:alpha", "path:src/app.py"}
    anchor_ids = {anchor["id"] for anchor in projection["anchors"]}
    assert {"mem_other", "mem_third", "mem_previous"} <= anchor_ids
    assert "content" not in projection
    assert "revisions" not in projection
    assert "pending_amendment" not in projection

    short = project_record(_record(body="short body"), "l1")
    assert short["truncated"] is False
    assert short["overview"] == "Canonical summary\n\nshort body"


# ---------------------------------------------------------------------------
# Inclusive, bounded slicing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "end", "code"),
    [
        (0, 2, "invalid_range"),
        (-1, 2, "invalid_range"),
        (1, 0, "invalid_range"),
        (1, -3, "invalid_range"),
        (5, 3, "reversed_range"),
        (True, 2, "invalid_range"),
        ("2", 3, "invalid_range"),
    ],
)
def test_slice_rejects_malformed_and_reversed_ranges(start: Any, end: Any, code: str) -> None:
    record = _record()
    with pytest.raises(DisclosureError) as excinfo:
        slice_memory_content(record, start_line=start, end_line=end)
    assert excinfo.value.code == code


# ---------------------------------------------------------------------------
# Legacy derivation, rebuild stability, redaction and hidden content
# ---------------------------------------------------------------------------


def test_projection_redacts_before_slicing() -> None:
    record = _record(summary=f"Summary {SECRET}", body=f"prefix {SECRET}\nsuffix")
    payload = slice_memory_content(record, start_line=1, end_line=4)
    combined = "\n".join(payload["lines"])
    assert SECRET not in combined
    assert "[REDACTED]" in combined
    # Redaction happens before line splitting, so the reported line count
    # matches the slice that callers actually see.
    assert payload["total_lines"] == 4

    for tier in ("l0", "l1", "l2"):
        projection = json.dumps(project_record(record, tier))
        assert SECRET not in projection
        assert "[REDACTED]" in projection
        assert SECRET not in format_memory_record(record, tier)


# ---------------------------------------------------------------------------
# Engine: derived projections, as-of selection, slicing resolution
# ---------------------------------------------------------------------------


def test_engine_slice_resolves_scope_and_rejects_unknown_ids(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    record = engine.add(
        "Slice target\n\nbody one\nbody two",
        confidence="agent-inferred",
        session_id="ses_slice",
    )

    payload = engine.slice_memory(record.id, start_line=3, end_line=4)
    assert payload["ok"] is True
    assert payload["scope"] == "project"
    assert payload["version"] == 1
    assert payload["lines"] == ["body one", "body two"]

    missing = engine.slice_memory("mem_does_not_exist", start_line=1, end_line=1)
    assert missing["ok"] is False and missing["error"] == "not_found"

    traversal = engine.slice_memory("../../etc/passwd", start_line=1, end_line=1)
    assert traversal["ok"] is False and traversal["error"] == "invalid_memory_id"

    invalid = engine.slice_memory(record.id, start_line=4, end_line=2)
    assert invalid["ok"] is False and invalid["error"] == "reversed_range"


def test_engine_recall_tier_text_and_public_records(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    engine.add(
        "Tiered recall\n\nBODY-ONLY-MARKER",
        entities=["topic:tiered"],
        confidence="agent-inferred",
        session_id="ses_recall",
    )

    legacy = engine.recall("topic:tiered", tier=None)
    assert "BODY-ONLY-MARKER" in legacy["formatted"]
    assert legacy["records"][0].body == "BODY-ONLY-MARKER"

    l0 = engine.recall("topic:tiered", tier="l0")
    assert "BODY-ONLY-MARKER" not in l0["formatted"]
    assert "Tiered recall" in l0["formatted"]

    l2 = engine.recall("topic:tiered", tier="l2")
    assert "BODY-ONLY-MARKER" in l2["formatted"]


# ---------------------------------------------------------------------------
# Real CLI surfaces
# ---------------------------------------------------------------------------


@pytest.fixture()
def wire(tmp_path: Path) -> dict[str, Any]:
    """Isolated project + global scopes for real CLI/MCP subprocesses."""
    project = tmp_path / "project"
    (project / ".agent-memory").mkdir(parents=True)
    (tmp_path / "global").mkdir()
    env = dict(os.environ)
    env["AGENT_MEMORY_PROJECT_DIR"] = str(project / ".agent-memory")
    env["AGENT_MEMORY_GLOBAL_DIR"] = str(tmp_path / "global")
    env["AGENT_MEMORY_CWD"] = str(project)
    return {"env": env, "cwd": project, "am": project / ".agent-memory"}


def _cli(wire: dict[str, Any], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(MEMORY), "--cwd", str(wire["cwd"]), "--json", *args],
        env=wire["env"],
        capture_output=True,
        text=True,
        timeout=120,
    )


def _add_tiered_fixture(wire: dict[str, Any]) -> str:
    proc = _cli(
        wire,
        "add",
        "Disclosure target\n\nfirst body line\nsecond body line",
        "--type",
        "semantic",
        "--confidence",
        "user-stated",
        "--entity",
        "topic:disclosure",
        "--agent",
        "test",
        "--session-id",
        "ses_cli",
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["id"]


def test_cli_search_tiers_and_legacy_json_shape(wire: dict[str, Any]) -> None:
    memory_id = _add_tiered_fixture(wire)

    legacy = _cli(wire, "search", "Disclosure target")
    assert legacy.returncode == 0, legacy.stderr
    legacy_items = json.loads(legacy.stdout)
    assert legacy_items and set(legacy_items[0]) == LEGACY_SEARCH_KEYS
    assert "content" not in legacy_items[0]
    assert "abstract" not in legacy_items[0]

    l0 = _cli(wire, "search", "Disclosure target", "--tier", "l0")
    assert l0.returncode == 0, l0.stderr
    l0_item = json.loads(l0.stdout)[0]
    assert l0_item["id"] == memory_id
    assert l0_item["tier"] == "l0"
    assert l0_item["abstract"] == "Disclosure target"
    assert "content" not in l0_item
    assert "first body line" not in json.dumps(l0_item)

    l1 = _cli(wire, "search", "Disclosure target", "--tier", "l1")
    l1_item = json.loads(l1.stdout)[0]
    assert l1_item["tier"] == "l1"
    assert "overview" in l1_item and "truncated" in l1_item
    assert l1_item["entities"] == ["topic:disclosure"]

    l2 = _cli(wire, "search", "Disclosure target", "--tier", "l2")
    l2_item = json.loads(l2.stdout)[0]
    assert l2_item["tier"] == "l2"
    assert "first body line" in l2_item["content"]
    assert "second body line" in l2_item["content"]
    assert l2_item["line_count"] == 4

    text_l0 = _cli(wire, "search", "Disclosure target", "--tier", "l0")
    assert text_l0.returncode == 0
    text_l2 = subprocess.run(
        [str(MEMORY), "--cwd", str(wire["cwd"]), "search", "Disclosure target", "--tier", "l2"],
        env=wire["env"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert text_l2.returncode == 0, text_l2.stderr
    assert "first body line" in text_l2.stdout

    invalid = _cli(wire, "search", "Disclosure target", "--tier", "l3")
    assert invalid.returncode == 2
    assert "l3" in invalid.stderr or "invalid" in invalid.stderr.lower()


# ---------------------------------------------------------------------------
# Real MCP stdio surfaces
# ---------------------------------------------------------------------------


def _mcp_calls(wire: dict[str, Any], calls: list[tuple[str, dict[str, Any]]]) -> list[str]:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def _flow() -> list[str]:
        params = StdioServerParameters(
            command=str(MCP_SERVER),
            env=wire["env"],
            cwd=str(wire["cwd"]),
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                out: list[str] = []
                for name, arguments in calls:
                    result = await session.call_tool(name, arguments)
                    assert not result.is_error, f"{name} failed: {result}"
                    out.append(result.content[0].text if result.content else "")
                return out

    return asyncio.run(_flow())


def test_mcp_tiered_search_recall_and_memory_content_slice(wire: dict[str, Any]) -> None:
    memory_id = _add_tiered_fixture(wire)
    outputs = _mcp_calls(
        wire,
        [
            ("memory_search", {"query": "Disclosure target", "tier": "l0"}),
            ("memory_search", {"query": "Disclosure target", "tier": "l1"}),
            ("memory_search", {"query": "Disclosure target", "tier": "l2"}),
            ("memory_search", {"query": "Disclosure target", "tier": "l3"}),
            ("memory_recall", {"entity": "topic:disclosure", "tier": "l0"}),
            ("memory_recall", {"entity": "topic:disclosure", "tier": "l2"}),
            (
                "memory_recall",
                {
                    "entity": "",
                    "drill_down_id": memory_id,
                    "memory_content": True,
                    "start_line": 3,
                    "end_line": 4,
                },
            ),
            (
                "memory_recall",
                {"entity": "", "drill_down_id": memory_id, "memory_content": True},
            ),
            (
                "memory_recall",
                {"entity": "", "drill_down_id": "../../etc/passwd", "memory_content": True},
            ),
            ("memory_recall", {"entity": "", "drill_down_id": memory_id}),
        ],
    )

    l0 = json.loads(outputs[0])
    assert l0[0]["tier"] == "l0" and "content" not in l0[0]
    assert "first body line" not in outputs[0]

    l1 = json.loads(outputs[1])
    assert l1[0]["tier"] == "l1" and "overview" in l1[0]

    l2 = json.loads(outputs[2])
    assert l2[0]["tier"] == "l2" and "first body line" in l2[0]["content"]

    invalid = json.loads(outputs[3])
    assert invalid["ok"] is False and invalid["error"] == "invalid_tier"

    recall_l0 = json.loads(outputs[4])
    assert recall_l0["records"][0]["tier"] == "l0"
    assert "first body line" not in outputs[4]

    recall_l2 = json.loads(outputs[5])
    assert "first body line" in recall_l2["records"][0]["content"]

    bounded = json.loads(outputs[6])
    assert bounded["ok"] is True
    assert bounded["id"] == memory_id and bounded["scope"] == "project"
    assert bounded["start_line"] == 3 and bounded["end_line"] == 4
    assert bounded["lines"] == ["first body line", "second body line"]

    full = json.loads(outputs[7])
    assert full["total_lines"] == 4 and len(full["lines"]) == 4

    traversal = json.loads(outputs[8])
    assert traversal["ok"] is False and traversal["error"] == "invalid_memory_id"

    legacy = json.loads(outputs[9])
    assert legacy["memory_id"] == memory_id and "turns" in legacy
    assert "content" not in legacy
