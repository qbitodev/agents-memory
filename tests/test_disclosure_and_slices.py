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
from agent_memory.corrections import amend_record
from agent_memory.disclosure import (
    ABSTRACT_MAX_CHARS,
    MAX_SLICE_LINES,
    DisclosureError,
    derive_abstract,
    derive_line_count,
    format_memory_record,
    memory_content_lines,
    parse_disclosure_tier,
    project_record,
    slice_memory_content,
    validate_memory_id,
)
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord, MemorySource
from agent_memory.store import ScopeStore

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


def _store(tmp_path: Path, name: str = "scope") -> ScopeStore:
    return ScopeStore(tmp_path / name, scope="project", is_project=True)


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


def test_l0_is_compact_abstract_and_identity_without_body() -> None:
    record = _record(body="BODY-MARKER-SHOULD-NOT-APPEAR")
    projection = project_record(record, "l0")

    assert projection["tier"] == "l0"
    assert projection["id"] == record.id
    assert projection["abstract"] == "Canonical summary"
    assert projection["line_count"] == derive_line_count(record) == 3
    assert projection["level"] == "L2"  # distillation level untouched
    assert "content" not in projection
    assert "overview" not in projection
    assert "revisions" not in projection
    assert "pending_amendment" not in projection
    serialized = json.dumps(projection)
    assert "BODY-MARKER-SHOULD-NOT-APPEAR" not in serialized

    text = format_memory_record(record, "l0", project_name="disclosure")
    assert "Canonical summary" in text
    assert record.id in text
    assert "BODY-MARKER-SHOULD-NOT-APPEAR" not in text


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


def test_l2_returns_full_redacted_selected_content_only() -> None:
    record = _record(body=f"secret value {SECRET}\nsecond line")
    projection = project_record(record, "l2")

    assert projection["tier"] == "l2"
    assert SECRET not in projection["content"]
    assert "[REDACTED]" in projection["content"]
    assert projection["content"].startswith("Canonical summary\n\nsecret value")
    assert projection["line_count"] == 4
    assert "revisions" not in projection
    assert "pending_amendment" not in projection
    assert "links" not in projection
    assert "evolution" not in projection

    text = format_memory_record(record, "l2")
    assert "second line" in text
    assert SECRET not in text


def test_memory_content_lines_exclude_frontmatter_and_preserve_blanks() -> None:
    record = _record(body="one\n\ntwo\n")
    markdown = record.to_markdown()
    lines = memory_content_lines(record)

    assert markdown.startswith("---")
    assert lines == ["Canonical summary", "", "one", "", "two"]
    assert derive_line_count(record) == 5
    assert "---" not in lines


# ---------------------------------------------------------------------------
# Inclusive, bounded slicing
# ---------------------------------------------------------------------------


def test_slice_is_one_based_inclusive_and_preserves_blank_lines() -> None:
    record = _record(body="one\n\ntwo")
    payload = slice_memory_content(record, start_line=2, end_line=4)

    assert payload["ok"] is True
    assert payload["id"] == record.id
    assert payload["scope"] == "project"
    assert payload["version"] == 1
    assert payload["total_lines"] == 5
    assert payload["start_line"] == 2
    assert payload["end_line"] == 4
    assert payload["lines"] == ["", "one", ""]
    assert payload["content"] == "\none\n"
    assert payload["truncated"] is False
    assert payload["clipped_at_eof"] is False
    assert payload["empty"] is False


def test_slice_clips_end_past_eof_and_returns_empty_past_start() -> None:
    record = _record(body="one\ntwo")
    clipped = slice_memory_content(record, start_line=3, end_line=99)
    assert clipped["end_line"] == 4
    assert clipped["clipped_at_eof"] is True
    assert clipped["truncated"] is False
    assert clipped["lines"] == ["one", "two"]

    past = slice_memory_content(record, start_line=10, end_line=20)
    assert past["ok"] is True
    assert past["empty"] is True
    assert past["lines"] == []
    assert past["content"] == ""
    assert past["end_line"] is None
    assert past["total_lines"] == 4

    default = slice_memory_content(record)
    assert default["end_line"] == 4
    assert default["clipped_at_eof"] is False
    assert default["truncated"] is False
    assert default["lines"] == ["Canonical summary", "", "one", "two"]


def test_slice_obeys_documented_finite_bound() -> None:
    body = "\n".join(f"line {index}" for index in range(1, 601))
    record = _record(body=body)
    payload = slice_memory_content(record, start_line=1, end_line=600)

    assert payload["total_lines"] == 602
    assert len(payload["lines"]) == MAX_SLICE_LINES
    assert payload["end_line"] == MAX_SLICE_LINES
    assert payload["truncated"] is True
    assert payload["next_start"] == MAX_SLICE_LINES + 1
    assert payload["lines"][-1] == f"line {MAX_SLICE_LINES - 2}"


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


def test_path_like_memory_ids_are_rejected() -> None:
    for bad in ("../../etc/passwd", "/etc/passwd", "mem_ok/../x", "", "a b"):
        with pytest.raises(DisclosureError) as excinfo:
            validate_memory_id(bad)
        assert excinfo.value.code == "invalid_memory_id"
    assert validate_memory_id("mem_01J8ZABC") == "mem_01J8ZABC"
    assert validate_memory_id("mem-a_b.c:d") == "mem-a_b.c:d"


# ---------------------------------------------------------------------------
# Legacy derivation, rebuild stability, redaction and hidden content
# ---------------------------------------------------------------------------


def test_legacy_abstract_and_line_count_stable_through_rebuild(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = _record(id="mem_legacy_fixture", body="alpha\n\nbeta\n")
    saved = store.upsert_record(record)
    assert saved.rel_path is not None
    canonical = store.scope_dir / saved.rel_path
    before_bytes = canonical.read_bytes()
    before_abstract = derive_abstract(saved)
    before_lines = derive_line_count(saved)

    store.sync(rebuild=True)
    reloaded = store.get_record("mem_legacy_fixture")

    assert reloaded is not None
    assert canonical.read_bytes() == before_bytes
    assert derive_abstract(reloaded) == before_abstract
    assert derive_line_count(reloaded) == before_lines
    assert reloaded.id == "mem_legacy_fixture"
    assert reloaded.version == 1
    last_line = memory_content_lines(reloaded)[-1]
    tail = slice_memory_content(reloaded, start_line=before_lines, end_line=before_lines)
    assert tail["lines"] == [last_line]


def test_projection_never_leaks_pending_proposals_or_revision_history(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    verified = store.upsert_record(
        _record(id="mem_verified", body="approved body", status="verified")
    )
    assert verified is not None
    proposal = amend_record(
        store,
        verified.id,
        summary="PENDING-SUMMARY",
        body="PENDING-BODY",
        reason="proposed change",
        now="2026-05-01T00:00:00+00:00",
    )
    assert proposal["ok"] is True and proposal.get("pending") is True

    pending_record = store.get_record(verified.id)
    assert pending_record is not None and pending_record.pending_amendment is not None
    for tier in ("l0", "l1", "l2"):
        payload = json.dumps(project_record(pending_record, tier))
        assert "PENDING-BODY" not in payload
        assert "PENDING-SUMMARY" not in payload
        assert "pending_amendment" not in payload

    provisional = store.upsert_record(
        _record(
            id="mem_provisional",
            summary="old summary",
            body="OLD-REVISION-BODY",
            status="provisional",
        )
    )
    assert provisional is not None
    amended = amend_record(
        store,
        provisional.id,
        summary="current summary",
        body="CURRENT-BODY",
        now="2026-05-02T00:00:00+00:00",
    )
    assert amended["ok"] is True
    current = store.get_record(provisional.id)
    assert current is not None and current.revisions
    l2 = project_record(current, "l2")
    assert "CURRENT-BODY" in l2["content"]
    assert "OLD-REVISION-BODY" not in l2["content"]
    assert "revisions" not in l2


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


def test_as_of_search_projection_selects_the_requested_revision(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    store = engine.target_store("project")
    record = store.upsert_record(
        _record(
            id="mem_asof",
            summary="Deploy procedure",
            body="OLD-ONLY-MARKER",
            status="provisional",
            created_at="2026-01-01T00:00:00Z",
        )
    )
    assert record is not None
    amended = amend_record(
        store,
        record.id,
        summary="Deploy procedure",
        body="NEW-ONLY-MARKER",
        now="2026-05-01T00:00:00+00:00",
    )
    assert amended["ok"] is True

    old = engine.search("Deploy procedure", as_of="2026-04-01T00:00:00Z", limit=5)
    assert old, "historical search should find the pre-activation revision"
    old_projection = project_record(old[0].record, "l2")
    assert "OLD-ONLY-MARKER" in old_projection["content"]
    assert "NEW-ONLY-MARKER" not in old_projection["content"]

    current = engine.search("Deploy procedure", as_of="2026-06-01T00:00:00Z", limit=5)
    assert current
    new_projection = project_record(current[0].record, "l2")
    assert "NEW-ONLY-MARKER" in new_projection["content"]
    assert "OLD-ONLY-MARKER" not in new_projection["content"]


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


def test_cli_recall_tier_and_legacy_shape(wire: dict[str, Any]) -> None:
    memory_id = _add_tiered_fixture(wire)

    legacy = _cli(wire, "recall", "topic:disclosure")
    assert legacy.returncode == 0, legacy.stderr
    legacy_payload = json.loads(legacy.stdout)
    assert legacy_payload["records"][0]["id"] == memory_id
    assert legacy_payload["records"][0]["body"] == "first body line\nsecond body line"

    l0 = _cli(wire, "recall", "topic:disclosure", "--tier", "l0")
    l0_payload = json.loads(l0.stdout)
    assert l0_payload["records"][0]["tier"] == "l0"
    assert "body" not in l0_payload["records"][0]
    assert "content" not in l0_payload["records"][0]
    assert "first body line" not in json.dumps(l0_payload["records"])

    l2 = _cli(wire, "recall", "topic:disclosure", "--tier", "l2")
    l2_payload = json.loads(l2.stdout)
    assert "first body line" in l2_payload["records"][0]["content"]


def test_cli_memory_content_slice_and_transcript_compatibility(wire: dict[str, Any]) -> None:
    memory_id = _add_tiered_fixture(wire)

    sliced = _cli(wire, "drill-down", memory_id, "--content", "--start", "3", "--end", "4")
    assert sliced.returncode == 0, sliced.stderr
    payload = json.loads(sliced.stdout)
    assert payload["ok"] is True
    assert payload["id"] == memory_id
    assert payload["scope"] == "project"
    assert payload["version"] == 1
    assert payload["total_lines"] == 4
    assert payload["start_line"] == 3 and payload["end_line"] == 4
    assert payload["lines"] == ["first body line", "second body line"]

    clipped = _cli(wire, "drill-down", memory_id, "--content", "--start", "4", "--end", "99")
    clipped_payload = json.loads(clipped.stdout)
    assert clipped_payload["lines"] == ["second body line"]
    assert clipped_payload["clipped_at_eof"] is True

    empty = _cli(wire, "drill-down", memory_id, "--content", "--start", "99")
    empty_payload = json.loads(empty.stdout)
    assert empty_payload["lines"] == [] and empty_payload["empty"] is True

    reversed_range = _cli(wire, "drill-down", memory_id, "--content", "--start", "4", "--end", "2")
    assert reversed_range.returncode == 1
    assert json.loads(reversed_range.stdout)["error"] == "reversed_range"

    path_id = _cli(wire, "drill-down", "../../etc/passwd", "--content")
    assert path_id.returncode == 1
    assert json.loads(path_id.stdout)["error"] == "invalid_memory_id"

    legacy = _cli(wire, "drill-down", memory_id)
    assert legacy.returncode == 0, legacy.stderr
    legacy_payload = json.loads(legacy.stdout)
    assert legacy_payload["memory_id"] == memory_id
    assert "turns" in legacy_payload
    assert "content" not in legacy_payload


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
