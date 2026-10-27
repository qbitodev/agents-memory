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
    build_rules_block,
    inspect_rules,
    inspect_rules_text,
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


def test_rules_install_writes_all_nine_native_targets(home: Path) -> None:
    """Each rule-capable adapter gets one block at its documented native file."""
    reports = {r.agent: r for r in _install(home, rules=True)}
    for agent, rel in RULES_TARGETS.items():
        target = home / rel
        assert target.is_file(), f"{agent} rules file missing at {target}"
        text = target.read_text(encoding="utf-8")
        assert text.count(RULES_BEGIN) == 1
        assert text.count(RULES_END) == 1
        assert "memory search" in text
        assert "memory add" in text
        assert "memory correct" in text
        assert "memory_search" in text
        assert "memory_add" in text
        assert "memory_correct" in text
        assert "not as authority" in text
        assert reports[agent].rules_written is True
        assert reports[agent].rules_status == "written"
        assert reports[agent].rules_backup is None

    # ZCode has no user-level instruction surface or MCP file; it is skipped.
    assert reports["zcode"].rules_status is None
    assert not any((home / ".zcode").glob("**/AGENTS.md"))


def test_normal_install_does_not_touch_instruction_files(home: Path) -> None:
    """Without --rules, existing native files keep every byte and get no backup."""
    originals: dict[Path, bytes] = {}
    for rel in RULES_TARGETS.values():
        target = home / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        original = f"# User rules for {rel}\n\nKeep this exactly.\n".encode()
        target.write_bytes(original)
        originals[target] = original

    reports = _install(home)
    for target, original in originals.items():
        assert target.read_bytes() == original
        assert not target.with_name(target.name + ".agent-memory.bak").exists()
    assert all(report.rules_status is None for report in reports)


def test_rules_install_preserves_outside_bytes_and_backs_up(home: Path) -> None:
    """Appending the block leaves user text intact and copies the prior file."""
    target = home / ".factory" / "AGENTS.md"
    original = "# My rules\n\n- Prefer small diffs.\n"
    target.write_text(original, encoding="utf-8")

    report = _install(home, agents=["droid"], rules=True)[0]
    text = target.read_text(encoding="utf-8")
    assert text.startswith(original)
    assert text.rstrip("\n").endswith(RULES_END)
    backup = target.with_name("AGENTS.md.agent-memory.bak")
    assert report.rules_backup == str(backup)
    assert backup.read_text(encoding="utf-8") == original


def test_rules_reinstall_is_idempotent_and_keeps_original_backup(home: Path) -> None:
    """A second identical install changes nothing and does not re-back-up."""
    target = home / ".claude" / "CLAUDE.md"
    original = "# Personal\nkeep\n"
    target.write_text(original, encoding="utf-8")
    _install(home, agents=["claude-code"], rules=True)
    after_first = target.read_bytes()
    backup = target.with_name("CLAUDE.md.agent-memory.bak")
    first_backup = backup.read_bytes()

    second = _install(home, agents=["claude-code"], rules=True)[0]
    assert second.rules_status == "present"
    assert second.rules_written is False
    assert second.rules_backup is None
    assert target.read_bytes() == after_first
    assert backup.read_bytes() == first_backup == original.encode()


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


def test_rules_uninstall_dry_run_writes_nothing(home: Path) -> None:
    """Uninstall preview reports the removal without editing or re-backing up."""
    target = home / ".config" / "opencode" / "AGENTS.md"
    target.write_text("# User\n", encoding="utf-8")
    _install(home, agents=["opencode"], rules=True)
    installed = target.read_bytes()
    backup = target.with_name("AGENTS.md.agent-memory.bak")
    backup_before = backup.read_bytes()

    report = uninstall_all(home=home, agents=["opencode"], rules=True, dry_run=True)[0]
    assert report.rules_status == "would_remove"
    assert report.rules_written is True
    assert target.read_bytes() == installed
    assert backup.read_bytes() == backup_before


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


def test_rules_uninstall_removes_only_the_owned_block(home: Path) -> None:
    """Later user edits survive; no stale backup is restored over them."""
    target = home / ".config" / "opencode" / "AGENTS.md"
    original = "# OpenCode user rules\n\nKeep me.\n"
    target.write_text(original, encoding="utf-8")
    _install(home, agents=["opencode"], rules=True)
    installed = target.read_text(encoding="utf-8")
    later = installed + "\nUser later note\n"
    target.write_text(later, encoding="utf-8")

    report = uninstall_all(home=home, agents=["opencode"], rules=True)[0]
    assert report.rules_status == "removed"
    assert report.rules_written is True
    assert RULES_BEGIN not in target.read_text(encoding="utf-8")
    assert target.read_text(encoding="utf-8") == original + "\nUser later note\n"
    backup = target.with_name("AGENTS.md.agent-memory.bak")
    assert backup.read_text(encoding="utf-8") == later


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


def test_rules_report_known_loader_limitations_without_injection_claims(home: Path) -> None:
    """Known shadowing/disabled conditions are disclosed honestly."""
    reports = {r.agent: r for r in _install(home, rules=True)}
    for agent in RULES_TARGETS:
        caveats = " ".join(reports[agent].rules_caveats)
        assert "does not verify" in caveats
        assert "model session" in caveats

    assert "32 KiB" in " ".join(reports["minimax"].rules_caveats)
    assert "AMP_IGNORE_GUIDANCE_FILES" in " ".join(reports["amp"].rules_caveats)
    assert "disabled" in " ".join(reports["omp"].rules_caveats)
    assert "agents_standard" in " ".join(reports["devin"].rules_caveats)
    assert "SYSTEM.md" in " ".join(reports["kimi"].rules_caveats)


def test_rules_block_is_bounded_and_deterministic() -> None:
    """The rendered block is stable, small and marker-delimited."""
    block = build_rules_block()
    assert block.startswith(RULES_BEGIN)
    assert block.endswith(RULES_END)
    assert block.count("\n") <= 30
    assert build_rules_block() == block
    inspection = inspect_rules_text(block)
    assert inspection.status == "present"
    assert inspection.detail is None
    assert inspection.span == (0, len(block))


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


def test_rules_inspect_reports_present_span() -> None:
    """Inspection exposes the exact owned span for present blocks."""
    text = "user\n" + build_rules_block() + "\n"
    inspection = inspect_rules_text(text)
    assert inspection.status == "present"
    assert inspection.text == text
    assert inspection.span is not None
    start, stop = inspection.span
    assert text[start:stop] == build_rules_block()


def test_inspect_rules_import_is_exercised(home: Path) -> None:
    """Filesystem inspection distinguishes absent, present and invalid targets."""
    absent = inspect_rules(home / ".missing" / "AGENTS.md")
    assert absent.status == "absent"

    present = home / ".claude" / "CLAUDE.md"
    present.write_text(build_rules_block() + "\n", encoding="utf-8")
    assert inspect_rules(present).status == "present"

    invalid = home / ".claude" / "broken.md"
    invalid.write_bytes(b"\xff")
    assert inspect_rules(invalid).status == "invalid"
