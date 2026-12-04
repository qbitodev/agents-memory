"""The two Markdown parsers retain the SafeLoader data and diagnostics."""

from __future__ import annotations

import random
from unittest.mock import patch

import pytest
import yaml

from agent_memory.canonical_files import parse_canonical_text
from agent_memory.models import MemoryRecord, load_frontmatter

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


@pytest.mark.parametrize(
    "fields",
    [
        "entities: [broken",
        "metadata: !!python/tuple [1, 2]",
        "metadata: {title: unquoted?}",
        "metadata:\n  title: |+#comment\n    line",
        "metadata: {title:\twrong}",
    ],
    ids=["unclosed-list", "unsafe-tag", "flow-question", "block-comment", "plain-tab"],
)
def test_invalid_frontmatter_preserves_diagnostics(fields: str) -> None:
    raw = HEADER + fields
    text = f"---\n{raw}\n---\n# Heading\n"
    with pytest.raises(yaml.YAMLError) as legacy:
        yaml.safe_load(raw)
    with pytest.raises(type(legacy.value)) as updated:
        MemoryRecord.from_markdown(text, rel_path=REL_PATH)
    assert str(updated.value) == str(legacy.value)
    assert parse_canonical_text(text, rel_path=REL_PATH).problem == "invalid_yaml"


@pytest.mark.skipif(not yaml.__with_libyaml__, reason="optional libyaml extension is not installed")
def test_both_parsers_use_libyaml_for_regular_frontmatter() -> None:
    text = f"---\n{HEADER}status: verified\n---\n# Heading\n"
    with patch.object(yaml, "load", wraps=yaml.load) as loads:
        assert parse_canonical_text(text, rel_path=REL_PATH).valid
        assert MemoryRecord.from_markdown(text).id == "example"
    assert [call.kwargs.get("Loader") or call.args[1] for call in loads.call_args_list] == [
        yaml.CSafeLoader,
        yaml.CSafeLoader,
    ]


def _differential_documents() -> list[str]:
    """Fixed divergence-prone documents plus a seeded random sample."""
    documents = [
        "status: verified",
        "meta: {a: 1, b: [x, y]}",
        "anchor: &v\n  key: value\nalias: *v",
        "tag: !!python/tuple [1, 2]",
        "bare: !",
        'title: "tab\tinside"',
        "\ufeffstatus: verified",
        "meta: {title: a,\n\ufeffextra: b}",
        "meta:\n  block: |\n    one\n    two",
        "meta:\n  block: |+#comment\n    line",
        "key: value # trailing",
        "list:\n  - a\n  - b",
        "empty:",
        "nested:\n  deep:\n    x: 1",
        "meta: {title: unquoted?}",
        "flow: {k: v,\t}",
        "datetime: 2026-02-02T12:34:56Z",
        "quoted: 'Mémoire 🔑'",
        'unicode_escape: "\\uD800"',
    ]
    fragments = [
        "status: verified",
        "count: 3",
        "title: 'sample'",
        "meta: {a: 1}",
        "tags: [alpha, beta]",
        "empty:",
        "tab:\tinception",
        "bom: \ufeffvalue",
        "bare: !",
        "block: |\n  line one\n  line two",
        "anchor: &x 1",
        "alias: *x",
    ]
    rng = random.Random(20261204)
    for _ in range(300):
        documents.append("\n".join(rng.sample(fragments, rng.randint(1, 4))))
    return documents


@pytest.mark.parametrize("use_libyaml", [True, False], ids=["libyaml", "pure-python"])
def test_load_frontmatter_matches_safe_load(
    monkeypatch: pytest.MonkeyPatch, use_libyaml: bool
) -> None:
    if not use_libyaml:
        monkeypatch.delattr(yaml, "CSafeLoader", raising=False)

    for raw in _differential_documents():
        try:
            expected = yaml.safe_load(raw)
            failure: yaml.YAMLError | None = None
        except yaml.YAMLError as error:
            expected, failure = None, error
        if failure is None:
            assert load_frontmatter(raw) == expected
        else:
            with pytest.raises(type(failure)) as loaded:
                load_frontmatter(raw)
            assert str(loaded.value) == str(failure)
