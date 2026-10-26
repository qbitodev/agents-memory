"""v0.3.0 cross-area release smoke flow and release-metadata/reference parity.

One ordinary isolated CLI lifecycle (write -> search -> same-ID correct ->
snapshot/list -> read-only doctor) plus the release gates that keep the docs,
generated reference, source, lockfile and installed metadata on one version.

Every command runs the real ``.venv/bin/memory`` binary against temporary
project/global scopes; the developer's live memory is never opened. Flat
``def test_*`` functions only -- no test classes.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"
PROJECT_SENTINEL = "Global sentinel preference: keep the shared toolchain pinned"
ORIGINAL_PROJECT_TEXT = "Release smoke marker: deploy cache path is legacy-cache"
CORRECTED_PROJECT_TEXT = "Release smoke marker: deploy cache path is current-cache"


def _scope_env(tmp_path: Path) -> dict:
    project = tmp_path / "project"
    (project / ".agent-memory").mkdir(parents=True)
    global_dir = tmp_path / "global"
    global_dir.mkdir()
    env = dict(os.environ)
    env["AGENT_MEMORY_PROJECT_DIR"] = str(project / ".agent-memory")
    env["AGENT_MEMORY_GLOBAL_DIR"] = str(global_dir)
    env["AGENT_MEMORY_CWD"] = str(project)
    return {
        "env": env,
        "cwd": project,
        "project_dir": project / ".agent-memory",
        "global_dir": global_dir,
    }


def _run_cli(scope: dict, *args: str) -> tuple[int, str]:
    proc = subprocess.run(
        [str(MEMORY), "--cwd", str(scope["cwd"]), "--json", *args],
        env=scope["env"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    return proc.returncode, proc.stdout


def _run_json(scope: dict, *args: str):
    code, stdout = _run_cli(scope, *args)
    assert code == 0, f"memory {' '.join(args)} failed ({code}): {stdout}"
    return json.loads(stdout)


def _tree_hashes(root: Path) -> dict[str, str]:
    """Hash every regular file beneath a canonical directory (no databases)."""
    hashes: dict[str, str] = {}
    if not root.is_dir():
        return hashes
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            hashes[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _file_hash(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def test_cli_write_search_correct_snapshot_and_doctor_preserve_global_sentinel(
    tmp_path: Path,
) -> None:
    scope = _scope_env(tmp_path)
    project_dir = scope["project_dir"]
    global_dir = scope["global_dir"]

    sentinel = _run_json(
        scope,
        "add",
        PROJECT_SENTINEL,
        "--type",
        "semantic",
        "--scope",
        "global",
        "--confidence",
        "user-stated",
    )
    assert sentinel["scope"] == "global" and sentinel["status"] == "verified"
    sentinel_file = global_dir / "memories" / "semantic" / f"{sentinel['id']}.md"
    assert sentinel_file.is_file()
    sentinel_hash = _file_hash(sentinel_file)
    global_canonical_before = _tree_hashes(global_dir / "memories")

    added = _run_json(
        scope,
        "add",
        ORIGINAL_PROJECT_TEXT,
        "--type",
        "semantic",
        "--scope",
        "project",
        "--confidence",
        "agent-inferred",
    )
    memory_id = added["id"]
    assert added["scope"] == "project"
    assert added["status"] == "provisional"
    assert added["quarantined"] is False
    canonical_path = project_dir / "memories" / "semantic" / f"{memory_id}.md"
    canonical_before = canonical_path.read_text(encoding="utf-8")
    assert "version: 1" in canonical_before
    assert ORIGINAL_PROJECT_TEXT in canonical_before

    found = _run_json(scope, "search", "release smoke marker", "--scope", "project", "--limit", "5")
    assert [hit["id"] for hit in found] == [memory_id]
    assert sentinel["id"] not in [hit["id"] for hit in found]

    corrected = _run_json(
        scope,
        "correct",
        memory_id,
        CORRECTED_PROJECT_TEXT,
        "--reason",
        "clarify the cache path",
    )
    assert corrected["ok"] is True
    assert corrected["memory_id"] == memory_id
    assert corrected["scope"] == "project"
    assert corrected["pending"] is False
    assert corrected["version"] == 2
    assert corrected["previous_version"] == 1
    assert corrected["revisions"] == 1

    corrected_hits = _run_json(
        scope,
        "search",
        "release smoke marker",
        "--scope",
        "project",
        "--tier",
        "l2",
    )
    assert [hit["id"] for hit in corrected_hits] == [memory_id]
    assert corrected_hits[0]["version"] == 2
    assert CORRECTED_PROJECT_TEXT in corrected_hits[0]["content"]
    assert "legacy-cache" not in corrected_hits[0]["content"]

    canonical_after = canonical_path.read_text(encoding="utf-8")
    assert "version: 2" in canonical_after
    assert CORRECTED_PROJECT_TEXT in canonical_after
    assert "legacy-cache" in canonical_after  # the prior revision stays canonical history

    created = _run_json(
        scope, "snapshot", "create", "--scope", "project", "--reason", "release smoke"
    )
    assert created["ok"] is True
    assert created["scope"] == "project"
    assert created["file_count"] > 0
    snapshot_id = created["id"]

    listed = _run_json(scope, "snapshot", "list", "--scope", "project")
    assert listed["ok"] is True
    assert snapshot_id in [item["id"] for item in listed["snapshots"]]

    snapshot_root = project_dir / "snapshots" / snapshot_id
    manifest = json.loads((snapshot_root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["scope"] == "project"
    assert manifest["reason"] == "release smoke"
    manifest_paths = {entry["path"] for entry in manifest["files"]}
    assert f"memories/semantic/{memory_id}.md" in manifest_paths
    payload_text = (
        snapshot_root / "payload" / "memories" / "semantic" / f"{memory_id}.md"
    ).read_text(encoding="utf-8")
    assert "version: 2" in payload_text
    assert CORRECTED_PROJECT_TEXT in payload_text
    assert "legacy-cache" in payload_text
    assert sentinel["id"] not in manifest_paths
    for payload_file in (snapshot_root / "payload").rglob("*"):
        if payload_file.is_file():
            assert PROJECT_SENTINEL not in payload_file.read_text(encoding="utf-8")

    canonical_before_doctor = _tree_hashes(project_dir / "memories")
    config_before_doctor = _file_hash(project_dir / "config.yaml")
    snapshot_before_doctor = _tree_hashes(project_dir / "snapshots")
    doctor = _run_json(scope, "doctor", "--scope", "project")
    assert doctor["ok"] is True
    assert doctor["health"] == "ok"
    assert doctor["score"] == 100
    assert [category["name"] for category in doctor["categories"]] == [
        "links",
        "anchors",
        "duplicates",
        "queue",
        "core",
        "drift",
    ]
    assert _tree_hashes(project_dir / "memories") == canonical_before_doctor
    assert _file_hash(project_dir / "config.yaml") == config_before_doctor
    assert _tree_hashes(project_dir / "snapshots") == snapshot_before_doctor
    assert _file_hash(sentinel_file) == sentinel_hash
    assert _tree_hashes(global_dir / "memories") == global_canonical_before


def test_release_versions_generated_reference_and_installed_metadata_agree() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)

    source_version = (REPO / "src" / "agent_memory" / "__init__.py").read_text(encoding="utf-8")
    assert f'__version__ = "{version}"' in source_version

    cli_source = (REPO / "src" / "agent_memory" / "cli.py").read_text(encoding="utf-8")
    assert f'version="%(prog)s {version}"' in cli_source

    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    locked = {pkg["name"]: pkg["version"] for pkg in lock.get("package", [])}
    assert locked["agent-memory"] == version

    installed = importlib.metadata.version("agent-memory")
    assert installed == version

    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## [{version}]" in changelog

    scripts_dir = str(REPO / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import generate_docs
    import release

    checked_version, errors = release.verify_version_parity()
    assert errors == []
    assert checked_version == version

    reference = generate_docs.render_reference_markdown()
    for expected in (
        "`memory correct`",
        "`--mode`",
        "`memory doctor`",
        "`memory snapshot`",
        "`memory snapshot create`",
        "`memory snapshot restore`",
        "`memory_correct`",
    ):
        assert expected in reference
    assert (REPO / "docs" / "CLI_AND_MCP_REFERENCE.md").read_text(encoding="utf-8") == reference


def test_release_parity_rejects_stale_installed_metadata(monkeypatch) -> None:
    scripts_dir = str(REPO / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import release

    monkeypatch.setattr(release.importlib.metadata, "version", lambda name: "0.0.1-test")
    _, errors = release.verify_version_parity()
    assert any("installed agent-memory metadata" in error for error in errors)


def test_release_gate_isolation_and_no_github_automation() -> None:
    """Both local gates isolate eval scopes; the release adds no hosted CI workflows."""
    bash_gate = (REPO / "scripts" / "check_all.sh").read_text(encoding="utf-8")
    powershell_gate = (REPO / "scripts" / "check_all.ps1").read_text(encoding="utf-8")
    for variable in ("AGENT_MEMORY_PROJECT_DIR", "AGENT_MEMORY_GLOBAL_DIR"):
        assert variable in bash_gate
        assert variable in powershell_gate
    assert "New-Item -ItemType Directory -Path $EvalRoot" in powershell_gate
    assert "Remove-Item -Recurse -Force $EvalRoot" in powershell_gate
    assert '"$Bin/memory" eval --json' in powershell_gate
    assert not (REPO / ".github" / "workflows").exists()
