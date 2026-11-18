#!/usr/bin/env python3
"""Turn the local redacted error log into grouped, ranked, actionable insights.

Reads the JSONL error reports written by
``agent_memory.logging.capture_exception`` (opt-in via the
``AGENT_MEMORY_ERROR_LOG`` environment variable), groups them by a stable
fingerprint (error type + operation + normalized top stack frame), ranks the
groups by frequency and recency, and renders a Markdown report containing
suggested issue titles and bodies mapped to ``docs/RUNBOOKS.md`` playbooks.

With ``--create-issues`` the top groups are filed via the ``gh`` CLI
(best-effort); ``--dry-run`` prints the drafts without any network call.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from agent_memory.redaction import contains_secret, redact_secrets  # noqa: E402

DEFAULT_LOG_PATH: Final[Path] = Path(".agent-memory") / "errors.jsonl"
DEFAULT_MAX_ISSUES: Final[int] = 5
DEFAULT_LABEL: Final[str] = "error-insight"
MAX_TRACE_IDS_SHOWN: Final[int] = 10
RUNBOOKS_PATH: Final[str] = "docs/RUNBOOKS.md"
STACK_FRAME_RE: Final[re.Pattern[str]] = re.compile(r'File "([^"]+)", line \d+, in (\S+)')


# ---------------------------------------------------------------------------
# Runbook actions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunbookAction:
    """A recommended incident playbook from docs/RUNBOOKS.md."""

    title: str
    anchor: str | None
    guidance: str

    @property
    def link(self) -> str | None:
        if self.anchor is None:
            return None
        return f"{RUNBOOKS_PATH}#{self.anchor}"


ACTION_FTS_DRIFT = RunbookAction(
    title="FTS5 or Vector Index Drift",
    anchor="fts5-or-vector-index-drift",
    guidance=(
        "Run `.venv/bin/memory doctor` to diagnose derived index drift, then "
        "`.venv/bin/memory doctor --fix` (or `memory sync --rebuild` for a deliberate full "
        "rebuild). Markdown stays canonical; never force a canonical rewrite."
    ),
)
ACTION_LATENCY = RunbookAction(
    title="High Search Latency",
    anchor="high-search-latency",
    guidance=(
        "Check WAL size (`ls -lh .agent-memory/memory.db*`), run `.venv/bin/memory gc --days 90`, "
        "rebuild with `.venv/bin/memory sync --rebuild`, and re-verify with `.venv/bin/memory eval`."
    ),
)
ACTION_STAGING = RunbookAction(
    title="Staging Backlog Overflow",
    anchor="staging-backlog-overflow",
    guidance=(
        "List pending candidates with `.venv/bin/memory review list`, then approve or reject "
        "each with `memory review approve/reject <memory_id>`."
    ),
)
ACTION_AMENDMENT = RunbookAction(
    title="Pending Amendment Review",
    anchor="pending-amendment-review",
    guidance=(
        "Inspect the queue with `.venv/bin/memory review list`, then approve or reject the "
        "proposal. If the base version changed, re-review instead of forcing the change."
    ),
)
ACTION_SECRET = RunbookAction(
    title="Secret Leakage Remediation",
    anchor="secret-leakage-remediation",
    guidance=(
        "Delete the offending record from Markdown and SQLite with `.venv/bin/memory forget "
        "<memory_id>`, rotate the credential immediately, and verify redaction rules in "
        "src/agent_memory/redaction.py."
    ),
)
ACTION_SNAPSHOT = RunbookAction(
    title="Canonical Snapshot and Restore",
    anchor="canonical-snapshot-and-restore",
    guidance=(
        "Publish a snapshot (`memory snapshot create`), preview the restore, and restore from "
        "the snapshot; follow the runbook if conflicting writes are reported."
    ),
)
ACTION_STEERING = RunbookAction(
    title="Steering Rules Installation",
    anchor="steering-rules-installation",
    guidance=(
        "Preview with `.venv/bin/memory install --dry-run --rules`, apply with `--rules`, and "
        "verify ownership with `memory install --check --rules`."
    ),
)
ACTION_GENERIC = RunbookAction(
    title="Generic triage",
    anchor=None,
    guidance=(
        "Reproduce locally from the redacted sample, inspect the failing operation, add a "
        "regression test or fix, and link the fingerprint in the issue for future dedup."
    ),
)

# Ordered keyword rules scanned against "error_type operation message".
_ACTION_RULES: Final[tuple[tuple[str, RunbookAction], ...]] = (
    ("fts", ACTION_FTS_DRIFT),
    ("sqlite", ACTION_FTS_DRIFT),
    ("vector", ACTION_FTS_DRIFT),
    ("embedding", ACTION_FTS_DRIFT),
    ("recall", ACTION_FTS_DRIFT),
    ("drift", ACTION_FTS_DRIFT),
    ("doctor", ACTION_FTS_DRIFT),
    ("latency", ACTION_LATENCY),
    ("timeout", ACTION_LATENCY),
    ("p95", ACTION_LATENCY),
    ("slow", ACTION_LATENCY),
    ("staging", ACTION_STAGING),
    ("backlog", ACTION_STAGING),
    ("amendment", ACTION_AMENDMENT),
    ("correction", ACTION_AMENDMENT),
    ("pending", ACTION_AMENDMENT),
    ("snapshot", ACTION_SNAPSHOT),
    ("restore", ACTION_SNAPSHOT),
    ("install", ACTION_STEERING),
    ("rules", ACTION_STEERING),
    ("adapter", ACTION_STEERING),
)


def recommend_action(error_type: str, operation: str, message: str) -> RunbookAction:
    """Map an error group to a runbook playbook, falling back to generic triage."""
    blob = " ".join((error_type, operation, message))
    lowered = blob.lower()
    if (
        contains_secret(blob)
        or "[redacted]" in lowered
        or any(
            marker in lowered
            for marker in (
                "secret",
                "credential",
                "api_key",
                "api key",
                "apikey",
                "password",
                "private key",
                "token",
            )
        )
    ):
        return ACTION_SECRET
    for keyword, action in _ACTION_RULES:
        if keyword in lowered:
            return action
    return ACTION_GENERIC


# ---------------------------------------------------------------------------
# Fingerprinting and grouping
# ---------------------------------------------------------------------------


def top_frame(stacktrace: str) -> str:
    """Return the normalized top stack frame as ``basename:function``."""
    for line in (stacktrace or "").splitlines():
        match = STACK_FRAME_RE.search(line)
        if match:
            return f"{Path(match.group(1)).name}:{match.group(2)}"
    return "unknown-frame"


def fingerprint(record: dict[str, Any]) -> str:
    """Stable group key: error_type + operation + normalized top frame."""
    error_type = str(record.get("error_type") or "UnknownError")
    operation = str(record.get("operation") or "unknown")
    frame = top_frame(str(record.get("stacktrace") or ""))
    return f"{error_type}|{operation}|{frame}"


@dataclass
class ErrorGroup:
    """Aggregated, ranked view of one error fingerprint."""

    fingerprint: str
    fingerprint_id: str
    error_type: str
    operation: str
    top_frame: str
    count: int = 0
    first_seen: str = ""
    last_seen: str = ""
    sample_message: str = ""
    trace_ids: list[str] = field(default_factory=list)
    action: RunbookAction = ACTION_GENERIC


def group_records(records: list[dict[str, Any]]) -> list[ErrorGroup]:
    """Group parsed records by fingerprint and rank by count/last_seen desc."""
    groups: dict[str, ErrorGroup] = {}
    for record in records:
        key = fingerprint(record)
        error_type = str(record.get("error_type") or "UnknownError")
        operation = str(record.get("operation") or "unknown")
        frame = top_frame(str(record.get("stacktrace") or ""))
        timestamp = str(record.get("timestamp") or "")
        message = redact_secrets(str(record.get("error_message") or ""))
        trace_id = str(record.get("trace_id") or "")
        group = groups.get(key)
        if group is None:
            group = ErrorGroup(
                fingerprint=key,
                fingerprint_id=hashlib.sha256(key.encode("utf-8")).hexdigest()[:12],
                error_type=error_type,
                operation=operation,
                top_frame=frame,
            )
            groups[key] = group
        group.count += 1
        if timestamp:
            if not group.first_seen or timestamp < group.first_seen:
                group.first_seen = timestamp
            if not group.last_seen or timestamp > group.last_seen:
                group.last_seen = timestamp
        if not group.sample_message:
            group.sample_message = message
        if trace_id and trace_id not in group.trace_ids:
            group.trace_ids.append(trace_id)
        group.action = recommend_action(error_type, operation, message)
    return sorted(groups.values(), key=lambda g: (g.count, g.last_seen), reverse=True)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def issue_title(group: ErrorGroup) -> str:
    """Suggested GitHub issue title for a group."""
    occurrences = "occurrence" if group.count == 1 else "occurrences"
    when = f" since {group.first_seen}" if group.first_seen else ""
    return redact_secrets(
        f"[error-insight] {group.error_type} in {group.operation} "
        f"({group.count} {occurrences}{when})"
    )


def _trace_id_cell(group: ErrorGroup) -> str:
    if not group.trace_ids:
        return "(none recorded)"
    shown = group.trace_ids[:MAX_TRACE_IDS_SHOWN]
    cells = ", ".join(f"`{tid}`" for tid in shown)
    if len(group.trace_ids) > len(shown):
        cells += f" (showing first {len(shown)} of {len(group.trace_ids)})"
    return cells


def issue_body(group: ErrorGroup) -> str:
    """Suggested GitHub issue body for a group (redacted, no stacktrace)."""
    occurrences = "occurrence" if group.count == 1 else "occurrences"
    lines = [
        "## Error insight",
        "",
        f"- **Error type**: {group.error_type}",
        f"- **Operation**: `{group.operation}`",
        f"- **Occurrences**: {group.count} {occurrences}",
        f"- **First seen**: {group.first_seen or 'n/a'}",
        f"- **Last seen**: {group.last_seen or 'n/a'}",
        f"- **Fingerprint**: `{group.fingerprint}` (`{group.fingerprint_id}`)",
        f"- **Top frame**: `{group.top_frame}`",
        "",
        "## Evidence",
        "",
        f"- Sample message: {group.sample_message or '(none)'}",
        f"- Affected trace IDs: {_trace_id_cell(group)}",
        "",
        "## Recommended action",
        "",
        f"**{group.action.title}**: {group.action.guidance}",
    ]
    if group.action.link:
        lines.append(f"Runbook: [{group.action.title}]({group.action.link})")
    lines += [
        "",
        "---",
        "Generated by `scripts/error_insights.py` from the local redacted error log "
        "(`AGENT_MEMORY_ERROR_LOG`). Stacktraces are never included in issue bodies.",
    ]
    return redact_secrets("\n".join(lines))


def draft_labels(group: ErrorGroup, base_labels: list[str]) -> list[str]:
    """Labels for the issue draft; runbook tag appended when known."""
    labels = list(base_labels)
    if group.action.anchor:
        labels.append(f"runbook:{group.action.anchor}")
    return labels


def render_group_detail(position: int, group: ErrorGroup) -> list[str]:
    """Markdown detail block for one group, including issue draft."""
    occurrences = "occurrence" if group.count == 1 else "occurrences"
    action_cell = f"[{group.action.title}]({group.action.link})" if group.action.link else "n/a"
    lines = [
        "",
        f"## {position}. {group.error_type} in {group.operation} - {group.count} {occurrences}",
        "",
        f"- **Fingerprint**: `{group.fingerprint}` (`{group.fingerprint_id}`)",
        f"- **Top frame**: `{group.top_frame}`",
        f"- **Count**: {group.count}",
        f"- **First seen**: {group.first_seen or 'n/a'}",
        f"- **Last seen**: {group.last_seen or 'n/a'}",
        f"- **Sample message**: {group.sample_message or '(none)'}",
        f"- **Affected trace IDs**: {_trace_id_cell(group)}",
        f"- **Recommended action**: **{group.action.title}** - {group.action.guidance}",
        f"  Runbook: {action_cell}",
        "",
        "### Suggested issue title",
        "",
        f"`{issue_title(group)}`",
        "",
        "### Suggested issue body",
        "",
        issue_body(group),
    ]
    return lines


def render_report(
    groups: list[ErrorGroup],
    *,
    log_path: Path,
    total_records: int,
    corrupt_lines: int,
) -> str:
    """Render the full Markdown insight report."""
    lines = [
        "# Error Insights Report",
        "",
        f"Generated: {datetime.now(UTC).isoformat()}",
        f"Source log: `{log_path}`",
        f"Records parsed: {total_records}",
    ]
    if corrupt_lines:
        lines.append(f"Corrupt lines skipped: {corrupt_lines}")
    lines += [
        f"Groups: {len(groups)}",
        "",
        "## Summary",
        "",
        "| # | Count | Error type | Operation | Top frame | First seen | Last seen "
        "| Recommended action |",
        "|---|-------|-----------|-----------|-----------|------------|-----------"
        "|--------------------|",
    ]
    for position, group in enumerate(groups, start=1):
        action_cell = f"[{group.action.title}]({group.action.link})" if group.action.link else "n/a"
        lines.append(
            f"| {position} | {group.count} | {group.error_type} | {group.operation} "
            f"| `{group.top_frame}` | {group.first_seen or 'n/a'} "
            f"| {group.last_seen or 'n/a'} | {action_cell} |"
        )
    for position, group in enumerate(groups, start=1):
        lines.extend(render_group_detail(position, group))
    return "\n".join(lines) + "\n"


def print_drafts(drafts: list[tuple[str, str, list[str]]]) -> None:
    """Print issue drafts without calling gh."""
    for index, (title, body, labels) in enumerate(drafts, start=1):
        print(f"\n== DRY RUN issue {index}/{len(drafts)} ==")
        print(f"Title: {title}")
        print(f"Labels: {', '.join(labels) if labels else '(none)'}")
        print("Body:")
        print(body)


# ---------------------------------------------------------------------------
# Issue filing (best-effort)
# ---------------------------------------------------------------------------


def create_issues(drafts: list[tuple[str, str, list[str]]]) -> None:
    """File drafts via gh; on any failure print the command and continue."""
    for title, body, labels in drafts:
        command = ["gh", "issue", "create", "--title", title]
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".md", delete=False, encoding="utf-8"
            ) as handle:
                handle.write(body)
                tmp_path = Path(handle.name)
            command += ["--body-file", str(tmp_path)]
            for label in labels:
                command += ["--label", label]
            print(f"Running: {shlex.join(command)}")
            result = subprocess.run(command, check=False)
            if result.returncode != 0:
                print(
                    f"gh exited with status {result.returncode}; command that would "
                    f"create the issue:\n  {shlex.join(command)}"
                )
        except OSError as exc:
            print(f"gh failed ({exc}); command that would create the issue:")
            print(f"  {shlex.join(command)}")
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Log parsing and CLI
# ---------------------------------------------------------------------------


def parse_log(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Parse JSONL records; return (records, corrupt_line_count)."""
    records: list[dict[str, Any]] = []
    corrupt = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                corrupt += 1
                continue
            if not isinstance(parsed, dict):
                corrupt += 1
                continue
            records.append(parsed)
    return records, corrupt


def resolve_log_path(args: argparse.Namespace) -> Path:
    """--log-path overrides AGENT_MEMORY_ERROR_LOG overrides the default."""
    if args.log_path:
        return Path(args.log_path)
    env_path = os.environ.get("AGENT_MEMORY_ERROR_LOG")
    if env_path:
        return Path(env_path)
    return DEFAULT_LOG_PATH


def build_parser() -> argparse.ArgumentParser:
    """CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Group and rank captured errors into actionable insights.",
    )
    parser.add_argument(
        "--log-path",
        default=None,
        help="Path to the JSONL error log (overrides AGENT_MEMORY_ERROR_LOG).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Write the Markdown report to this path instead of stdout.",
    )
    parser.add_argument(
        "--create-issues",
        action="store_true",
        help="File the top groups as GitHub issues via the gh CLI (best-effort).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print issue drafts without calling gh.",
    )
    parser.add_argument(
        "--max-issues",
        type=int,
        default=DEFAULT_MAX_ISSUES,
        help=f"Maximum number of issues to create (default {DEFAULT_MAX_ISSUES}).",
    )
    parser.add_argument(
        "--label",
        action="append",
        default=None,
        help=f"Label to attach (repeatable; default: {DEFAULT_LABEL}).",
    )
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="Exit 0 when the error log cannot be read.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point; returns a process exit code."""
    args = build_parser().parse_args(argv)
    log_path = resolve_log_path(args)
    try:
        records, corrupt = parse_log(log_path)
    except OSError as exc:
        if args.allow_empty:
            print(f"No error log readable at {log_path} ({exc}); nothing to report.")
            return 0
        print(f"ERROR: cannot read error log at {log_path}: {exc}", file=sys.stderr)
        return 1
    if not records:
        suffix = f" ({corrupt} corrupt line(s) skipped)" if corrupt else ""
        print(f"No errors captured in {log_path}.{suffix}")
        return 0

    groups = group_records(records)
    report = render_report(
        groups,
        log_path=log_path,
        total_records=len(records),
        corrupt_lines=corrupt,
    )
    if args.output:
        Path(args.output).write_text(report, encoding="utf-8")
        print(f"Wrote insight report to {args.output}")
    else:
        print(report)

    if args.dry_run or args.create_issues:
        limit = max(0, args.max_issues)
        base_labels = args.label if args.label else [DEFAULT_LABEL]
        drafts = [
            (issue_title(group), issue_body(group), draft_labels(group, base_labels))
            for group in groups[:limit]
        ]
        if args.dry_run:
            print_drafts(drafts)
        else:
            create_issues(drafts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
