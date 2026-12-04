"""Optional managed steering rules for the nine native agent instruction files.

The block is opt-in (``install --rules``), bounded by unique ownership markers,
and must preserve every byte outside those markers. These tests use fake homes
and disposable subprocess scopes only; no live agent configuration is read or
written.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_memory.install import check_all, install_all, uninstall_all
from agent_memory.steering import (
    RULES_BEGIN,
    RULES_END,
)

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
MEMORY = VENV_BIN / f"memory{EXE_SUFFIX}"

# Native global instruction files, relative to the fake home. Devin resolves
# through the existing ``_devin_dir`` helper, which uses ~/.config/devin for a
# non-default home.
RULES_TARGETS = {
    "claude-code": ".claude/CLAUDE.md",
    "codex": ".codex/AGENTS.md",
    "droid": ".factory/AGENTS.md",
    "kimi": ".kimi-code/AGENTS.md",
    "minimax": ".minimax/AGENTS.md",
    "devin": ".config/devin/AGENTS.md",
    "omp": ".omp/agent/AGENTS.md",
    "opencode": ".config/opencode/AGENTS.md",
    "amp": ".config/amp/AGENTS.md",
}


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    """A fake home where all nine rule-capable agents are detected."""
    base = tmp_path / "home"
    for agent_dir in (
        ".claude",
        ".codex",
        ".factory",
        ".kimi-code",
        ".minimax",
        ".omp",
        ".config/opencode",
        ".config/devin",
        ".config/amp",
    ):
        (base / agent_dir).mkdir(parents=True)
    (base / ".claude.json").write_text("{}", encoding="utf-8")
    (base / ".config" / "amp" / "settings.json").write_text("{}", encoding="utf-8")
    return base


def _install(home: Path, **kwargs: object) -> list:
    return install_all(
        home=home,
        mcp_command="/opt/am/agent-memory-mcp",
        cli_command="/opt/am/memory",
        **kwargs,
    )


def _cli_env(tmp_path: Path, home: Path) -> dict[str, str]:
    project = tmp_path / "project"
    (project / ".agent-memory").mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["HOMEDRIVE"] = home.drive or "C:"
    env["HOMEPATH"] = str(home.relative_to(home.anchor)) if home.anchor else str(home)
    env["AGENT_MEMORY_PROJECT_DIR"] = str(project / ".agent-memory")
    env["AGENT_MEMORY_GLOBAL_DIR"] = str(tmp_path / "global")
    return env


def test_rules_update_backs_up_prior_state_and_preserves_surrounding_text(home: Path) -> None:
    """Refreshing an older owned block backs it up and keeps outside text."""
    target = home / ".config" / "devin" / "AGENTS.md"
    old_block = f"{RULES_BEGIN}\nold guidance\n{RULES_END}"
    original = f"# Before\n\n{old_block}\n\n# After\n"
    target.write_text(original, encoding="utf-8")

    report = _install(home, agents=["devin"], rules=True)[0]
    text = target.read_text(encoding="utf-8")
    assert report.rules_status == "written"
    assert text.startswith("# Before\n\n")
    assert text.endswith("\n\n# After\n")
    assert "old guidance" not in text
    assert text.count(RULES_BEGIN) == 1
    assert "# After" in text
    backup = target.with_name("AGENTS.md.agent-memory.bak")
    assert backup.read_text(encoding="utf-8") == original


def test_rules_preserve_bom_and_crlf_outside_bytes(home: Path) -> None:
    """A BOM or CRLF file round-trips through install, present status and uninstall."""
    bom_target = home / ".claude" / "CLAUDE.md"
    bom_original = b"\xef\xbb\xbf# User rules\nkeep\n"
    bom_target.write_bytes(bom_original)
    _install(home, agents=["claude-code"], rules=True)
    assert bom_target.read_bytes().startswith(bom_original)
    assert _install(home, agents=["claude-code"], rules=True)[0].rules_status == "present"
    uninstall_all(home=home, agents=["claude-code"], rules=True)
    assert bom_target.read_bytes() == bom_original

    crlf_target = home / ".factory" / "AGENTS.md"
    crlf_original = b"# User rules\r\nkeep\r\n"
    crlf_target.write_bytes(crlf_original)
    _install(home, agents=["droid"], rules=True)
    installed = crlf_target.read_bytes()
    assert installed.startswith(crlf_original)
    assert b"\r\n## Agent Memory (managed guidance)\r\n" in installed
    uninstall_all(home=home, agents=["droid"], rules=True)
    assert crlf_target.read_bytes() == crlf_original


def test_rules_dry_run_creates_no_edits_or_backups(home: Path) -> None:
    """Preview reports the pending write but leaves both files and backups alone."""
    existing = home / ".kimi-code" / "AGENTS.md"
    original = "# Kimi user rules\n"
    existing.write_text(original, encoding="utf-8")
    absent = home / ".minimax" / "AGENTS.md"

    reports = {
        r.agent: r for r in _install(home, agents=["kimi", "minimax"], rules=True, dry_run=True)
    }
    assert reports["kimi"].rules_status == "would_write"
    assert reports["kimi"].rules_written is True
    assert existing.read_text(encoding="utf-8") == original
    assert not existing.with_name("AGENTS.md.agent-memory.bak").exists()

    assert reports["minimax"].rules_status == "would_write"
    assert not absent.exists()


def test_rules_status_distinguishes_absent_and_present(home: Path) -> None:
    """`--check --rules` reports absent before install and present afterwards."""
    before = {c["agent"]: c for c in check_all(home=home, rules=True)}
    for agent in RULES_TARGETS:
        assert before[agent]["rules"] == "absent"
        assert before[agent]["rules_path"] == str(home / RULES_TARGETS[agent])
    assert before["zcode"]["rules"] == "unsupported"

    _install(home, rules=True)
    after = {c["agent"]: c for c in check_all(home=home, rules=True)}
    for agent in RULES_TARGETS:
        assert after[agent]["rules"] == "present"


def test_rules_uninstall_leaves_unowned_files_untouched(home: Path) -> None:
    """Files without an owned block are reported absent and never rewritten."""
    target = home / ".config" / "amp" / "AGENTS.md"
    original = "User guidance only.\n"
    target.write_text(original, encoding="utf-8")

    report = uninstall_all(home=home, agents=["amp"], rules=True)[0]
    assert report.rules_status == "absent"
    assert report.rules_written is False
    assert target.read_text(encoding="utf-8") == original
    assert not target.with_name("AGENTS.md.agent-memory.bak").exists()


@pytest.mark.parametrize(
    "content",
    [
        f"{RULES_BEGIN}\nold\n{RULES_END}\n{RULES_BEGIN}\nnew\n{RULES_END}\n",
        f"{RULES_BEGIN}\nunclosed\n",
        f"{RULES_END}\nreversed\n{RULES_BEGIN}\n",
        f"user text {RULES_BEGIN}\ninline marker\n{RULES_END}\n",
        f"{RULES_BEGIN} same-line text\nold\n{RULES_END}\n",
    ],
)
def test_rules_conflicts_refuse_to_modify_user_content(home: Path, content: str) -> None:
    """Duplicate, unbalanced, reversed or inline markers are refused safely."""
    target = home / ".codex" / "AGENTS.md"
    raw = content.encode()
    target.write_bytes(raw)

    report = _install(home, agents=["codex"], rules=True)[0]
    assert report.rules_status == "conflict"
    assert report.rules_written is False
    assert target.read_bytes() == raw
    assert not target.with_name("AGENTS.md.agent-memory.bak").exists()

    removed = uninstall_all(home=home, agents=["codex"], rules=True)[0]
    assert removed.rules_status == "conflict"
    assert target.read_bytes() == raw


def test_rules_refuse_invalid_encoding_and_directory_targets(home: Path) -> None:
    """Invalid UTF-8 and non-file targets are refused instead of replaced."""
    devin_target = home / ".config" / "devin" / "AGENTS.md"
    devin_target.write_bytes(b"\xff\xfe user bytes")
    report = _install(home, agents=["devin"], rules=True)[0]
    assert report.rules_status == "invalid"
    assert devin_target.read_bytes() == b"\xff\xfe user bytes"

    omp_target = home / ".omp" / "agent" / "AGENTS.md"
    omp_target.mkdir(parents=True)
    report = _install(home, agents=["omp"], rules=True)[0]
    assert report.rules_status == "invalid"
    assert omp_target.is_dir()
    assert list(omp_target.iterdir()) == []


def test_rules_filesystem_write_failure_is_reported_not_raised(home: Path) -> None:
    """A parent path that is not a directory is refused without crashing install."""
    claude_dir = home / ".claude"
    shutil.rmtree(claude_dir)
    claude_dir.write_text("not a directory\n", encoding="utf-8")

    report = _install(home, agents=["claude-code"], rules=True, write_hooks=False)[0]
    assert report.rules_status == "invalid"
    assert report.rules_written is False
    assert claude_dir.is_file()
    assert claude_dir.read_text(encoding="utf-8") == "not a directory\n"


def test_rules_report_codex_override_shadowing(home: Path) -> None:
    """A nonempty AGENTS.override.md is reported as shadowing, never modified."""
    override = home / ".codex" / "AGENTS.override.md"
    override.write_text("# Codex override wins\n", encoding="utf-8")
    override_before = override.read_bytes()

    report = _install(home, agents=["codex"], rules=True)[0]
    caveats = " ".join(report.rules_caveats)
    assert "AGENTS.override.md" in caveats
    assert "takes precedence" in caveats or "shadow" in caveats.lower()
    assert override.read_bytes() == override_before

    status = {c["agent"]: c for c in check_all(home=home, rules=True)}["codex"]
    assert "AGENTS.override.md" in " ".join(status["rules_caveats"])


def test_rules_cli_round_trip_uses_fake_home(tmp_path: Path, home: Path) -> None:
    """Real CLI: preview, install, status and uninstall without model sessions."""
    env = _cli_env(tmp_path, home)

    preview = subprocess.run(
        [str(MEMORY), "install", "--rules", "--include-missing", "--dry-run"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(tmp_path / "project"),
        env=env,
    )
    assert preview.returncode == 0, preview.stderr
    payload = json.loads(preview.stdout)
    assert payload["dry_run"] is True
    assert payload["rules_installed"] == 9
    assert not (home / ".factory" / "AGENTS.md").exists()

    applied = subprocess.run(
        [str(MEMORY), "install", "--rules", "--include-missing"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(tmp_path / "project"),
        env=env,
    )
    assert applied.returncode == 0, applied.stderr
    payload = json.loads(applied.stdout)
    assert payload["rules_installed"] == 9
    droid_rules = home / ".factory" / "AGENTS.md"
    assert RULES_BEGIN in droid_rules.read_text(encoding="utf-8")

    checked = subprocess.run(
        [str(MEMORY), "install", "--check", "--rules", "--include-missing"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(tmp_path / "project"),
        env=env,
    )
    assert checked.returncode == 0, checked.stderr
    statuses = {agent["agent"]: agent for agent in json.loads(checked.stdout)["agents"]}
    assert statuses["droid"]["rules"] == "present"

    removed = subprocess.run(
        [str(MEMORY), "uninstall", "--rules", "--include-missing"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(tmp_path / "project"),
        env=env,
    )
    assert removed.returncode == 0, removed.stderr
    payload = json.loads(removed.stdout)
    assert payload["rules_removed"] == 9
    assert RULES_BEGIN not in droid_rules.read_text(encoding="utf-8")
