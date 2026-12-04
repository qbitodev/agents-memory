"""The two Markdown parsers retain the SafeLoader data and diagnostics."""

from __future__ import annotations

import pytest
import yaml

from agent_memory.canonical_files import parse_canonical_text
from agent_memory.models import MemoryRecord

REL_PATH = "memories/semantic/example.md"
HEADER = "id: example\ncreated_at: 2026-02-02T12:34:56Z\n"


@pytest.mark.parametrize("use_libyaml", [True, False], ids=["libyaml", "pure-python"])
@pytest.mark.parametrize(
    "fields",
    [
        "status: verified\ncategories: [auth/oauth, tooling]\n"
        "metadata:\n  defaults: &values {enabled: yes, count: 3, absent: null}\n"
        "  options: *values\n  date: 2026-02-02\n  title: 'Mémoire 🔑'\n"
        "  details: |\n    First line\n    Second line",
        'metadata:\n  title: "\\uD800"',
        'metadata:\n  title: "tab\tinside a quoted scalar"',
        "metadata: {title: a,\n\ufeffextra: b}",
        "superseded_by: !\nsuccess_rate: !",
    ],
    ids=["authored-mapping", "legacy-unicode-escape", "quoted-tab", "embedded-bom", "bare-tag"],
)
def test_valid_frontmatter_matches_safe_load(
    monkeypatch: pytest.MonkeyPatch, use_libyaml: bool, fields: str
) -> None:
    if not use_libyaml:
        monkeypatch.delattr(yaml, "CSafeLoader", raising=False)

    raw = HEADER + fields
    text = f"---\n{raw}\n---\n# Heading\n\nBody".replace("\n", "\r\n")
    canonical = parse_canonical_text(text, rel_path=REL_PATH)
    expected = yaml.safe_load(raw)
    assert canonical.problem is None
    assert canonical.meta == expected
    # Record hydration retains the closing CR; strict validation joins lines.
    record_meta = yaml.safe_load(raw.replace("\n", "\r\n") + "\r")
    expected_record = MemoryRecord.from_markdown(text, rel_path=REL_PATH, frontmatter=record_meta)
    assert (
        canonical.record == MemoryRecord.from_markdown(text, rel_path=REL_PATH) == expected_record
    )
