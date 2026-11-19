"""Regression coverage for the repository's Python module size limit."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from scripts import validate_docs


def test_file_size_gate_matches_pylint_and_covers_conformance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (validate_docs.REPO_ROOT / "pyproject.toml").open("rb") as config:
        limit = tomllib.load(config)["tool"]["pylint"]["main"]["max-module-lines"]
    assert limit == validate_docs.MAX_FILE_LINES == 1200

    monkeypatch.setattr(validate_docs, "REPO_ROOT", tmp_path)
    module = tmp_path / "conformance" / "package" / "module.py"
    module.parent.mkdir(parents=True)
    module.write_text("# line\n" * limit, encoding="utf-8")
    assert not validate_docs.check_large_files_and_todos()

    module.write_text("# line\n" * (limit + 1), encoding="utf-8")
    errors = validate_docs.check_large_files_and_todos()
    assert len(errors) == 1
    assert module.relative_to(tmp_path).as_posix() in errors[0].replace("\\", "/")
