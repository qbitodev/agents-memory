#!/usr/bin/env python3
"""Static security review generator for agent-memory.

Scans Python sources for risky constructs and credential-shaped strings and
produces a readable Markdown (or JSON) report with per-finding remediation
hints. This is a first-pass SAST aid, not a substitute for review: it looks
for *patterns*, and each finding names the rule, severity, evidence (with
secrets redacted) and a concrete fix.

Suppressions: put ``# security: allow <RULE_ID> -- reason`` on the offending
line (or the line above). The finding is downgraded to INFO and the reason is
recorded in the report, so suppressions stay visible.

Exit codes: 0 = no HIGH findings; 1 = at least one HIGH finding.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from agent_memory.redaction import redact_secrets  # noqa: E402

SCAN_ROOTS = [REPO_ROOT / "src" / "agent_memory", REPO_ROOT / "scripts"]
SKIP_DIRS = {"__pycache__", ".git", ".venv", "node_modules"}

ALLOW_RE = re.compile(r"#\s*security:\s*allow\s+([A-Z0-9_]+)\s*--\s*(.+)", re.IGNORECASE)

# credential-shaped strings (best effort; redaction mirrors redaction.py rules)
CREDENTIAL_PATTERNS: list[tuple[str, str, str]] = [
    (
        "OPENAI_KEY",
        "HIGH",
        r"(?i)(?:password|passwd|api_key|apikey|secret|token)\s*=\s*[\"'][A-Za-z0-9_\-]{16,}[\"']",
        "Hardcoded credential-shaped assignment. Load from environment or a secret manager.",
    ),
    (
        "AWS_KEY",
        "HIGH",
        r"\bAKIA[0-9A-Z]{16}\b",
        "AWS access key id in source. Revoke and rotate; load from environment.",
    ),
    (
        "GITHUB_TOKEN",
        "HIGH",
        r"\b(?:ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})\b",
        "GitHub token in source. Revoke and rotate; use environment variables.",
    ),
    (
        "PRIVATE_KEY",
        "HIGH",
        r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----",
        "Private key material in source. Remove, rotate, and store in a key store.",
    ),
]


@dataclass
class Finding:
    """One security-relevant observation."""

    rule: str
    severity: str
    path: str
    line: int
    evidence: str
    remediation: str

    def to_dict(self) -> dict[str, object]:
        return {
            "rule": self.rule,
            "severity": self.severity,
            "path": self.path,
            "line": self.line,
            "evidence": self.evidence,
            "remediation": self.remediation,
        }


@dataclass
class ScanResult:
    """Aggregated scan output."""

    files_scanned: int = 0
    findings: list[Finding] = field(default_factory=list)

    def counts_by_severity(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for finding in self.findings:
            counts[finding.severity] = counts.get(finding.severity, 0) + 1
        return counts


def _suppressed(lines: list[str], idx: int, rule: str) -> tuple[bool, str]:
    """Return (suppressed?, reason) checking the same line and up to 6 above."""
    for candidate in range(idx, idx - 7, -1):
        if 0 <= candidate < len(lines):
            match = ALLOW_RE.search(lines[candidate])
            if match and match.group(1).upper() == rule:
                return True, match.group(2).strip()
    return False, ""


def _add(
    result: ScanResult,
    lines: list[str],
    idx: int,
    path: Path,
    rule: str,
    severity: str,
    evidence: str,
    remediation: str,
) -> None:
    suppressed, reason = _suppressed(lines, idx, rule)
    if suppressed:
        severity = "INFO"
        remediation = f"Suppressed by inline allow marker: {reason}"
    result.findings.append(
        Finding(
            rule=rule,
            severity=severity,
            path=str(path.relative_to(REPO_ROOT)),
            line=idx + 1,
            evidence=redact_secrets(evidence.strip())[:160],
            remediation=remediation,
        )
    )


def _regex_rules_for(path: Path) -> list[tuple[str, str, str, str]]:
    """File-type aware regex rules: (rule, severity, pattern, remediation)."""
    if path.suffix != ".py":
        return []
    return [
        (
            "SHELL_TRUE",
            "MEDIUM",
            r"shell\s*=\s*True",
            "subprocess with shell=True executes via the shell; pass an argv list "
            "and shell=False, or document why the command is trusted and add an "
            "allow marker.",
        ),
        (
            "EVAL_USE",
            "HIGH",
            r"\beval\s*\(",
            "eval() executes arbitrary code; use ast.literal_eval or explicit parsing.",
        ),
        (
            "EXEC_USE",
            "HIGH",
            r"\bexec\s*\(",
            "exec() executes arbitrary code; refactor to explicit dispatch.",
        ),
        (
            "YAML_LOAD_UNSAFE",
            "MEDIUM",
            r"yaml\.load\s*\(",
            "yaml.load without a Loader can instantiate objects; use yaml.safe_load.",
        ),
        (
            "PICKLE_LOAD",
            "MEDIUM",
            r"pickle\.loads?\s*\(",
            "pickle deserializes attacker-controllable objects; prefer JSON.",
        ),
        (
            "WEAK_HASH",
            "MEDIUM",
            r"hashlib\.(?:md5|sha1)\s*\(",
            "MD5/SHA-1 are broken for security purposes; use SHA-256 or blake2. "
            "Acceptable for non-security hashing with an allow marker.",
        ),
        (
            "TLS_VERIFY_DISABLED",
            "HIGH",
            r"verify\s*=\s*False",
            "Disabling TLS verification enables MITM; fix the CA bundle instead.",
        ),
        (
            "MKTEMP_RACE",
            "MEDIUM",
            r"tempfile\.mktemp\s*\(",
            "mktemp is racy; use tempfile.mkstemp or NamedTemporaryFile.",
        ),
        (
            "OS_SYSTEM",
            "HIGH",
            r"\bos\.system\s*\(",
            "os.system runs a shell command; use subprocess with an argv list.",
        ),
        (
            "SQL_FSTRING",
            "MEDIUM",
            r"execute\(\s*f[\"']",
            "f-string SQL can enable injection when fragments are user-derived; "
            "prefer parameter binding or whitelisted identifiers.",
        ),
    ]


def scan_file(path: Path, result: ScanResult) -> None:
    """Scan one file with AST checks and regex rules."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return
    result.files_scanned += 1
    lines = text.splitlines()

    # AST-based rules (robust to line wrapping)
    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None
    if tree is not None and path != Path(__file__):
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in ("eval", "exec"):
                    rule = node.func.id.upper() + "_USE"
                    severity = "HIGH"
                    suppressed, reason = _suppressed(lines, node.lineno - 1, rule)
                    if suppressed:
                        severity = "INFO"
                        reason = f"Suppressed by inline allow marker: {reason}"
                    result.findings.append(
                        Finding(
                            rule=rule,
                            severity=severity,
                            path=str(path.relative_to(REPO_ROOT)),
                            line=node.lineno,
                            evidence=redact_secrets(lines[node.lineno - 1].strip())[:160]
                            if node.lineno - 1 < len(lines)
                            else "",
                            remediation=reason
                            or (
                                "eval()/exec() execute arbitrary code; use "
                                "ast.literal_eval or explicit parsing."
                            ),
                        )
                    )

    # Regex rules per line (skip this scanner itself so rule text is not self-matched)
    if path == Path(__file__):
        return
    rules = _regex_rules_for(path)
    for idx, line in enumerate(lines):
        for rule, severity, pattern, remediation in rules:
            if re.search(pattern, line):
                _add(result, lines, idx, path, rule, severity, line, remediation)
        for rule, severity, pattern, remediation in CREDENTIAL_PATTERNS:
            if re.search(pattern, line):
                _add(result, lines, idx, path, rule, severity, line, remediation)


def run_scan() -> ScanResult:
    result = ScanResult()
    for root in SCAN_ROOTS:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*.py")):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            scan_file(path, result)
    return result


def render_markdown(result: ScanResult) -> str:
    counts = result.counts_by_severity()
    order = ["HIGH", "MEDIUM", "LOW", "INFO"]
    summary = ", ".join(f"{counts.get(sev, 0)} {sev}" for sev in order)
    lines = [
        "# Security Review Report",
        "",
        f"Scanned {result.files_scanned} Python files under src/agent_memory and scripts/.",
        "",
        f"**Findings: {summary}**",
        "",
        "| Severity | Rule | Location | Evidence |",
        "| --- | --- | --- | --- |",
    ]
    sev_rank = {sev: i for i, sev in enumerate(order)}
    for finding in sorted(
        result.findings, key=lambda f: (sev_rank.get(f.severity, 9), f.path, f.line)
    ):
        lines.append(
            f"| {finding.severity} | `{finding.rule}` | "
            f"`{finding.path}:{finding.line}` | {finding.evidence} |"
        )
    lines.extend(["", "## Remediation detail", ""])
    for finding in sorted(
        result.findings, key=lambda f: (sev_rank.get(f.severity, 9), f.path, f.line)
    ):
        lines.append(f"### {finding.severity} `{finding.rule}` at `{finding.path}:{finding.line}`")
        lines.append("")
        lines.append(f"- Evidence: `{finding.evidence}`")
        lines.append(f"- Fix: {finding.remediation}")
        lines.append("")
    if not result.findings:
        lines.append("No findings. The scan is pattern-based; keep it running in the gate.")
    return "\n".join(lines) + "\n"


def render_json(result: ScanResult) -> str:
    return json.dumps(
        {
            "files_scanned": result.files_scanned,
            "counts_by_severity": result.counts_by_severity(),
            "findings": [finding.to_dict() for finding in result.findings],
        },
        indent=2,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="write the Markdown report to this path")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)

    result = run_scan()
    report = render_json(result) if args.json else render_markdown(result)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
        print(f"Security review written to {args.output}", file=sys.stderr)
    else:
        print(report)

    high = result.counts_by_severity().get("HIGH", 0)
    if high:
        print(f"[FAIL] {high} HIGH security findings require attention.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
