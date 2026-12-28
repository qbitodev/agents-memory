#!/usr/bin/env python3
"""Persist a code-quality metrics report from the local quality gate.

Collects, per run: test counts/duration (pytest), coverage percentage,
ruff/mypy/vulture/deptry/import-linter verdicts, security review severity
counts and feature-flag census counts, plus the repository's tracked-Python
size profile. The report is written to ``benchmarks/results/quality-metrics.json``
(append-friendly: one JSON object per line, one per run) and a human-readable
``benchmarks/results/quality-metrics.md`` snapshot, so quality trends are
visible locally without any external dashboard.

Exit codes: 0 = report written (regardless of individual check verdicts);
2 = report could not be written.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = REPO_ROOT / "benchmarks" / "results"
JSONL_PATH = RESULTS_DIR / "quality-metrics.jsonl"
MD_PATH = RESULTS_DIR / "quality-metrics.md"
BIN = REPO_ROOT / ".venv" / ("Scripts" if os.name == "nt" else "bin")

MAX_HISTORY_LINES = 200


def _run(command: list[str], timeout: int = 1800) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            command, cwd=REPO_ROOT, capture_output=True, text=True, timeout=timeout, check=False
        )
        return proc.returncode, (proc.stdout + proc.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, f"{type(exc).__name__}: {exc}"


def collect_pytest() -> dict[str, object]:
    code, output = _run(
        [str(BIN / "python"), "-m", "pytest", "-p", "no:cacheprovider", "--no-cov", "-q"]
    )
    return {"exit_code": code, **parse_pytest_summary(output)}


def parse_pytest_summary(output: str) -> dict[str, object]:
    """Parse the final pytest summary line (``N passed, M failed in Xs``)."""
    passed = failed = errors = skipped = 0
    duration_s = 0.0
    summary_line = ""
    for line in output.splitlines():
        if " passed" in line or " failed" in line or " error" in line:
            summary_line = line
    for token in summary_line.replace("=", " ").split(","):
        token = token.strip()
        if " in " in token:
            token = token.split(" in ", 1)[0].strip()
        for label, target in (
            ("passed", "passed"),
            ("failed", "failed"),
            ("errors", "errors"),
            ("error", "errors"),
            ("skipped", "skipped"),
        ):
            suffix = " " + label
            head = ""
            if token.endswith(suffix):
                head = token[: -len(suffix)]
            elif token == label:
                head = ""
            else:
                continue
            head = head.strip().lstrip("=").strip()
            if head.isdigit():
                count = int(head)
                if target == "passed":
                    passed = count
                elif target == "failed":
                    failed = count
                elif target == "errors":
                    errors += count
                else:
                    skipped = count
            break
    if " in " in summary_line:
        # "184.01s (0:03:04)" -> keep only the seconds part before any paren
        tail = summary_line.rsplit(" in ", 1)[-1].strip()
        tail = tail.split("(", 1)[0].strip()
        if tail.endswith(")"):
            tail = tail[:-1]
        if tail.endswith("s"):
            tail = tail[:-1]
        try:
            duration_s = float(tail)
        except ValueError:
            duration_s = 0.0
    return {
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "duration_s": duration_s,
    }


def collect_coverage() -> dict[str, object]:
    code, output = _run(
        [str(BIN / "python"), "-m", "pytest", "-p", "no:cacheprovider", "-q", "--cov=agent_memory"]
    )
    total_pct = 0.0
    for line in output.splitlines():
        if line.startswith("TOTAL") or "Total coverage" in line:
            for token in line.replace("%", " ").split():
                try:
                    value = float(token)
                except ValueError:
                    continue
                if 0 < value <= 100:
                    total_pct = value
                    break
            if total_pct:
                break
    gate_ok = total_pct >= 65.0
    return {"exit_code": code, "coverage_pct": total_pct, "gate_65_ok": gate_ok}


def collect_lint() -> dict[str, object]:
    report: dict[str, object] = {}
    checks = {
        "ruff_check": [
            str(BIN / "ruff"),
            "check",
            "src",
            "tests",
            "benchmarks",
            "examples",
            "scripts",
            "conformance",
        ],
        "ruff_format": [
            str(BIN / "ruff"),
            "format",
            "--check",
            "src",
            "tests",
            "benchmarks",
            "examples",
            "scripts",
            "conformance",
        ],
        "mypy_strict": [str(BIN / "mypy"), "--strict", "src/agent_memory"],
        "import_linter": [str(BIN / "lint-imports")],
        "vulture": [str(BIN / "vulture"), "src/agent_memory", "--min-confidence", "80"],
        "deptry": [str(BIN / "deptry"), "src"],
    }
    for name, command in checks.items():
        code, output = _run(command, timeout=600)
        report[name] = {"exit_code": code}
        if name == "mypy_strict":
            report[name]["errors"] = sum(1 for line in output.splitlines() if "error:" in line)
        if name == "vulture":
            report[name]["findings"] = sum(
                1 for line in output.splitlines() if line.strip().startswith("src/")
            )
    return report


def collect_security() -> dict[str, object]:
    code, output = _run([str(BIN / "python"), "scripts/security_review.py", "--json"], timeout=300)
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        return {"exit_code": code, "counts_by_severity": {}, "findings": None}
    return {
        "exit_code": code,
        "counts_by_severity": data.get("counts_by_severity", {}),
        "files_scanned": data.get("files_scanned"),
    }


def collect_feature_flags() -> dict[str, object]:
    code, output = _run(
        [str(BIN / "python"), "scripts/check_feature_flags.py", "--json"], timeout=120
    )
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        return {"exit_code": code, "flags": None, "dead_flags": None}
    return {
        "exit_code": code,
        "flag_count": len(data.get("flags", [])),
        "dead_flags": data.get("dead_flags", []),
    }


def collect_size_profile() -> dict[str, object]:
    files = 0
    lines = 0
    largest: tuple[str, int] = ("", 0)
    for root in ("src/agent_memory", "tests", "scripts", "benchmarks", "examples"):
        for path in (REPO_ROOT / root).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            try:
                count = len(path.read_text(encoding="utf-8").splitlines())
            except OSError:
                continue
            files += 1
            lines += count
            if count > largest[1]:
                largest = (str(path.relative_to(REPO_ROOT)), count)
    return {
        "python_files": files,
        "python_lines": lines,
        "largest_file": largest[0],
        "largest_file_lines": largest[1],
    }


def git_revision() -> str:
    """Best-effort short commit of the checkout, so a report names its revision."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - no git on PATH
        return "unknown"
    return out.stdout.strip() or "unknown"


def build_report() -> dict[str, object]:
    return {
        "timestamp": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "git_revision": git_revision(),
        "platform": platform.platform(),
        "pytest": collect_pytest(),
        "coverage": collect_coverage(),
        "lint": collect_lint(),
        "security": collect_security(),
        "feature_flags": collect_feature_flags(),
        "size_profile": collect_size_profile(),
    }


def render_markdown(report: dict[str, object]) -> str:
    pytest_d = report["pytest"]
    coverage_d = report["coverage"]
    lint_d = report["lint"]
    security_d = report["security"]
    flags_d = report["feature_flags"]
    size_d = report["size_profile"]
    lines = [
        "# Code Quality Metrics",
        "",
        f"Generated: {report['timestamp']}",
        f"Revision: `{report.get('git_revision', 'unknown')}` on "
        f"{report.get('platform', 'unknown')}",
        "",
        "## Tests",
        f"- passed: {pytest_d['passed']}, failed: {pytest_d['failed']}, "
        f"errors: {pytest_d['errors']}, duration: {pytest_d['duration_s']}s",
        "",
        "## Coverage",
        f"- total: {coverage_d['coverage_pct']}% (gate >= 65%: "
        f"{'OK' if coverage_d['gate_65_ok'] else 'FAIL'})",
        "",
        "## Static checks (exit codes; 0 = pass)",
    ]
    for name, result in lint_d.items():
        extra = ""
        if isinstance(result, dict) and "errors" in result:
            extra = f" (errors: {result['errors']})"
        if isinstance(result, dict) and "findings" in result:
            extra = f" (findings: {result['findings']})"
        lines.append(
            f"- {name}: exit {result['exit_code'] if isinstance(result, dict) else '?'}{extra}"
        )
    lines.extend(
        [
            "",
            "## Security review",
            f"- exit: {security_d['exit_code']}, counts: {security_d['counts_by_severity']}",
            "",
            "## Feature flags",
            f"- flags: {flags_d['flag_count']}, dead: {flags_d['dead_flags']}",
            "",
            "## Size profile",
            f"- python files: {size_d['python_files']}, lines: {size_d['python_lines']}",
            f"- largest: {size_d['largest_file']} ({size_d['largest_file_lines']} lines)",
            "",
        ]
    )
    return "\n".join(lines)


def append_history(report: dict[str, object]) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    if JSONL_PATH.exists():
        existing = JSONL_PATH.read_text(encoding="utf-8").splitlines()
    else:
        existing = []
    existing.append(json.dumps(report, default=str))
    JSONL_PATH.write_text("\n".join(existing[-MAX_HISTORY_LINES:]) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stdout", action="store_true", help="print the Markdown report instead of writing files"
    )
    args = parser.parse_args(argv)

    report = build_report()
    markdown = render_markdown(report)
    if args.stdout:
        print(markdown)
        return 0
    try:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        MD_PATH.write_text(markdown, encoding="utf-8")
        append_history(report)
    except OSError as exc:
        print(f"[FAIL] could not write metrics report: {exc}", file=sys.stderr)
        return 2
    print(
        f"Quality metrics written to {MD_PATH.relative_to(REPO_ROOT)} "
        f"and {JSONL_PATH.relative_to(REPO_ROOT)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
