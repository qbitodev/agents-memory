"""Command-line interface (`memory`) for Agent Memory."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Literal

from agent_memory.adapters import (
    SUPPORTED_ADAPTERS,
    TranscriptWatcher,
    generate_agent_config,
    handle_hook_event,
)
from agent_memory.disclosure import (
    DISCLOSURE_TIERS,
    parse_disclosure_tier,
    project_record,
    project_search_results,
)
from agent_memory.doctor import DoctorError, run_doctor
from agent_memory.engine import MemoryEngine
from agent_memory.eval_harness import run_eval
from agent_memory.install import check_all, install_all, uninstall_all
from agent_memory.snapshots import (
    create_snapshot,
    diff_snapshot,
    list_snapshots,
    preview_restore,
    restore_snapshot,
)
from agent_memory.ttl import TTLValidationError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory",
        description="Local-first SQLite + Markdown memory system for coding agents",
    )
    parser.add_argument("-V", "--version", action="version", version="%(prog)s 0.3.0")
    parser.add_argument("--cwd", type=str, default=None, help="Working directory override")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--cwd", type=str, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub_common.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # search
    p_search = sub.add_parser(
        "search", parents=[sub_common], help="Hybrid retrieval across project and global memories"
    )
    p_search.add_argument("query", type=str, help="Search query")
    p_search.add_argument("--type", choices=["semantic", "episodic", "procedural"], default=None)
    p_search.add_argument("--scope", choices=["project", "global", "all"], default="all")
    p_search.add_argument("--limit", type=int, default=8)
    p_search.add_argument(
        "--as-of",
        type=str,
        default=None,
        help="Bi-temporal point-in-time ISO date/timestamp",
    )
    p_search.add_argument(
        "--filter",
        action="append",
        default=None,
        help="Composable filter (JSON or key=value); repeat for AND",
    )
    p_search.add_argument(
        "--category",
        type=str,
        default=None,
        help=(
            "Scope the search to one category subtree (e.g. auth covers "
            "auth/oauth). Resolved before ranking; an unknown path matches nothing"
        ),
    )
    p_search.add_argument(
        "--include-archived",
        action="store_true",
        help="Include superseded and archived records",
    )
    p_search.add_argument(
        "--tier",
        choices=list(DISCLOSURE_TIERS),
        default=None,
        help=(
            "Progressive disclosure tier: l0 abstract, l1 bounded overview with "
            "entities/anchors, l2 full selected content (omit for legacy output)"
        ),
    )

    # recall
    p_recall = sub.add_parser(
        "recall", parents=[sub_common], help="Recall all memories for an entity"
    )
    p_recall.add_argument("entity", type=str, help="Entity identifier (e.g. path:src/auth.py)")
    p_recall.add_argument("--limit", type=int, default=20)
    p_recall.add_argument(
        "--tier",
        choices=list(DISCLOSURE_TIERS),
        default=None,
        help=(
            "Progressive disclosure tier: l0 abstract, l1 bounded overview with "
            "entities/anchors, l2 full selected content (omit for legacy output)"
        ),
    )

    # add
    p_add = sub.add_parser("add", parents=[sub_common], help="Explicitly add a memory")
    p_add.add_argument("content", type=str, help="Memory summary and optional body")
    p_add.add_argument("--type", choices=["semantic", "episodic", "procedural"], default="semantic")
    p_add.add_argument("--scope", choices=["project", "global"], default="project")
    p_add.add_argument(
        "--confidence",
        choices=["user-stated", "agent-inferred", "verified"],
        default="user-stated",
    )
    p_add.add_argument(
        "--trust",
        choices=["user", "verified_agent"],
        default="user",
        help=(
            "Provenance claim for direct input (default: user). Trust is not "
            "authentication and never bypasses scanning."
        ),
    )
    p_add.add_argument("--entity", action="append", dest="entities", default=None)
    p_add.add_argument("--category", action="append", dest="categories", default=None)
    p_add.add_argument("--metadata", type=str, default=None, help="JSON object of metadata")
    p_add.add_argument("--expires-at", type=str, default=None, help="ISO expiry timestamp")
    p_add.add_argument(
        "--ttl", type=str, default=None, help="TTL policy (e.g. 30d, 90d, session, permanent or Nd)"
    )
    p_add.add_argument(
        "--agent", type=str, default="cli", help="Agent identifier recorded in provenance"
    )
    p_add.add_argument(
        "--session-id", type=str, default="manual", help="Session identifier recorded in provenance"
    )

    # correct
    p_correct = sub.add_parser(
        "correct",
        parents=[sub_common],
        help="Amend a memory in place or supersede it with a new ID",
    )
    p_correct.add_argument(
        "target",
        type=str,
        help="Exact memory ID, or a query matching exactly one eligible memory",
    )
    p_correct.add_argument(
        "content",
        nargs="?",
        default=None,
        help="Corrected content: first line is the summary, remaining lines the body",
    )
    p_correct.add_argument(
        "--mode",
        choices=["amend", "supersede"],
        default="amend",
        help="amend keeps the ID; supersede creates a new ID (default: amend)",
    )
    p_correct.add_argument(
        "--scope",
        choices=["project", "global"],
        default=None,
        help="Scope holding the target (default: resolve across scopes)",
    )
    p_correct.add_argument(
        "--summary",
        type=str,
        default=None,
        help="Corrected summary (alternative to positional content)",
    )
    p_correct.add_argument("--body", type=str, default=None, help="Corrected body with --summary")
    p_correct.add_argument(
        "--entity", action="append", dest="entities", default=None, help="Replacement entity"
    )
    p_correct.add_argument(
        "--category", action="append", dest="categories", default=None, help="Replacement category"
    )
    p_correct.add_argument("--metadata", type=str, default=None, help="Replacement metadata JSON")
    p_correct.add_argument("--reason", type=str, default="", help="Reason recorded in history")
    p_correct.add_argument(
        "--actor", type=str, default="user", help="Actor recorded in correction history"
    )
    p_correct.add_argument(
        "--agent", type=str, default="cli", help="Agent identifier recorded in provenance"
    )
    p_correct.add_argument(
        "--session-id", type=str, default="manual", help="Session identifier recorded in provenance"
    )
    p_correct.add_argument(
        "--trust",
        choices=["user", "verified_agent"],
        default="user",
        help="Provenance claim for a supersede replacement (never upgrades the target)",
    )

    # forget
    p_forget = sub.add_parser("forget", parents=[sub_common], help="Delete a memory by ID")
    p_forget.add_argument("id", nargs="?", default=None, help="Memory ID")
    p_forget.add_argument("--id", dest="flag_id", default=None, help="Memory ID")

    # dispute
    p_dispute = sub.add_parser(
        "dispute", parents=[sub_common], help="Challenge a memory and move it to staging"
    )
    p_dispute.add_argument("id", nargs="?", default=None, help="Memory ID")
    p_dispute.add_argument("reason", nargs="?", default=None, help="Reason for disputing")
    p_dispute.add_argument("--id", dest="flag_id", default=None, help="Memory ID")
    p_dispute.add_argument(
        "--reason", dest="flag_reason", default=None, help="Reason for disputing"
    )

    # promote
    p_promote = sub.add_parser(
        "promote",
        parents=[sub_common],
        help="Move a memory between project and global scope",
    )
    p_promote.add_argument("id", nargs="?", default=None, help="Memory ID")
    p_promote.add_argument("--id", dest="flag_id", default=None, help="Memory ID")
    p_promote.add_argument("--to", dest="to_scope", choices=["project", "global"], default="global")
    p_promote.add_argument(
        "--copy", action="store_true", help="Keep the source record (copy instead of move)"
    )

    # consolidate
    p_cons = sub.add_parser(
        "consolidate", parents=[sub_common], help="Run L1 extraction on a session transcript"
    )
    p_cons.add_argument("--session-id", type=str, default="default")
    p_cons.add_argument(
        "--agent", type=str, default="cli", help="Agent identifier recording the consolidation"
    )
    p_cons.add_argument("--scope", choices=["project", "global"], default="project")
    p_cons.add_argument(
        "--atoms-json",
        type=str,
        default=None,
        help="JSON string of extracted atoms or full Tier-1 payload",
    )
    p_cons.add_argument(
        "--telemetry-json", type=str, default=None, help="JSON string of telemetry items"
    )
    p_cons.add_argument(
        "--open-loops-json", type=str, default=None, help="JSON list of open loop strings"
    )
    p_cons.add_argument(
        "--open-loop",
        action="append",
        dest="open_loops",
        default=None,
        help="Open loop item (repeatable)",
    )
    p_cons.add_argument(
        "--schema-only", action="store_true", help="Print extraction prompt and schema"
    )

    # telemetry
    p_tel = sub.add_parser(
        "telemetry",
        parents=[sub_common],
        help="Record recall outcome telemetry (used, ignored, harmful)",
    )
    p_tel.add_argument("--session-id", type=str, default="default")
    p_tel.add_argument("--scope", choices=["project", "global"], default="project")
    p_tel.add_argument(
        "--used", action="append", default=None, help="Memory ID that was helpful (repeatable)"
    )
    p_tel.add_argument(
        "--ignored", action="append", default=None, help="Memory ID that was ignored (repeatable)"
    )
    p_tel.add_argument(
        "--harmful",
        action="append",
        default=None,
        help="Memory ID that was misleading/harmful (repeatable)",
    )
    p_tel.add_argument(
        "--telemetry-json", type=str, default=None, help="JSON list of {memory_id, outcome, reason}"
    )

    # review
    p_rev = sub.add_parser(
        "review", parents=[sub_common], help="List, approve, or reject pending staging items"
    )
    p_rev.add_argument("action", nargs="?", choices=["list", "approve", "reject"], default=None)
    p_rev.add_argument("id", nargs="?", default=None, help="Memory ID to approve or reject")
    p_rev.add_argument(
        "--action", dest="flag_action", choices=["list", "approve", "reject"], default=None
    )
    p_rev.add_argument("--id", dest="flag_id", default=None, help="Memory ID to approve or reject")
    p_rev.add_argument(
        "--core",
        "--promote-to-core",
        dest="core",
        action="store_true",
        help="Also promote summary bullet into core.md",
    )
    p_rev.add_argument("--scope", choices=["project", "global"], default=None)

    # sync
    p_sync = sub.add_parser(
        "sync", parents=[sub_common], help="Reconcile markdown files with SQLite index"
    )
    p_sync.add_argument("--rebuild", action="store_true", help="Force full index rebuild")

    # remote-sync
    p_rsync = sub.add_parser(
        "remote-sync",
        parents=[sub_common],
        help="Git-based multi-machine sync for canonical Markdown memories + SQLite rebuild",
    )
    p_rsync.add_argument(
        "--scope",
        choices=["project", "global"],
        default="global",
        help="Scope to synchronize across machines (default: global)",
    )
    p_rsync.add_argument(
        "--remote", type=str, default="origin", help="Git remote name (default: origin)"
    )
    p_rsync.add_argument(
        "--branch",
        type=str,
        default=None,
        help="Git branch name (default: current HEAD branch or main)",
    )
    p_rsync.add_argument(
        "--remote-url",
        type=str,
        default=None,
        help="Configure remote URL on the repository before syncing",
    )
    p_rsync.add_argument(
        "--init",
        action="store_true",
        help="Initialize the scope directory as a Git repository if not already initialized",
    )
    p_rsync.add_argument(
        "-m",
        "--message",
        type=str,
        default=None,
        help="Commit message for local memory changes",
    )
    p_rsync.add_argument(
        "--no-pull",
        action="store_true",
        help="Skip git pull --rebase before rebuilding the SQLite index",
    )
    p_rsync.add_argument(
        "--no-push",
        action="store_true",
        help="Skip git push after committing and rebuilding the SQLite index",
    )

    # explain
    p_exp = sub.add_parser(
        "explain", parents=[sub_common], help="Show provenance and supersession chain for a memory"
    )
    p_exp.add_argument("id", nargs="?", default=None, help="Memory ID")
    p_exp.add_argument("--id", dest="flag_id", default=None, help="Memory ID")

    # graph
    p_graph = sub.add_parser(
        "graph",
        parents=[sub_common],
        help="Inspect scoped memory-link edges, automatic neighbors and dangling links",
    )
    p_graph.add_argument("id", nargs="?", default=None, help="Memory ID")
    p_graph.add_argument("--id", dest="flag_id", default=None, help="Memory ID")
    p_graph.add_argument("--scope", choices=["project", "global", "all"], default="all")
    p_graph.add_argument("--direction", choices=["in", "out", "both"], default="both")
    p_graph.add_argument(
        "--record-recommendations",
        action="store_true",
        help=(
            "Explicit write: append at most three redacted automatic-neighbor "
            "recommendations to this record's own evolution history. Neighbor "
            "files are never modified."
        ),
    )

    # categories
    p_categories = sub.add_parser(
        "categories",
        parents=[sub_common],
        help="List the derived category namespace, optionally scoped to a subtree",
    )
    p_categories.add_argument(
        "prefix", nargs="?", default=None, help="Category subtree (e.g. auth)"
    )
    p_categories.add_argument("--scope", choices=["project", "global", "all"], default="all")

    # grep
    p_grep = sub.add_parser(
        "grep",
        parents=[sub_common],
        help="Search canonical memory Markdown for a literal or regex pattern",
    )
    p_grep.add_argument("pattern", help="Literal pattern (or regex with --regex)")
    p_grep.add_argument("--scope", choices=["project", "global", "all"], default="all")
    p_grep.add_argument("--regex", action="store_true", help="Treat pattern as a regex")
    p_grep.add_argument("--ignore-case", action="store_true", help="Case-insensitive match")
    p_grep.add_argument("--context", type=int, default=0, help="Context lines (max 5)")
    p_grep.add_argument("--limit", type=int, default=200, help="Maximum matched lines")

    # snapshot
    p_snapshot = sub.add_parser(
        "snapshot",
        parents=[sub_common],
        help="Create, list, diff and safely restore scoped canonical snapshots",
    )
    snap = p_snapshot.add_subparsers(dest="snapshot_action", required=True)
    p_snap_create = snap.add_parser(
        "create", parents=[sub_common], help="Publish an immutable canonical snapshot"
    )
    p_snap_create.add_argument("--scope", choices=["project", "global"], default="project")
    p_snap_create.add_argument("--reason", type=str, default=None)
    p_snap_list = snap.add_parser(
        "list", parents=[sub_common], help="List published snapshots (read-only)"
    )
    p_snap_list.add_argument("--scope", choices=["project", "global"], default="project")
    p_snap_diff = snap.add_parser(
        "diff",
        parents=[sub_common],
        help="Compare a snapshot with current state or another snapshot (read-only)",
    )
    p_snap_diff.add_argument("snapshot_id", nargs="?", default=None)
    p_snap_diff.add_argument("--against", type=str, default=None)
    p_snap_diff.add_argument("--scope", choices=["project", "global"], default="project")
    p_snap_restore = snap.add_parser(
        "restore",
        parents=[sub_common],
        help="Preview or apply a snapshot restore with a mandatory safety backup",
    )
    p_snap_restore.add_argument("snapshot_id", type=str)
    p_snap_restore.add_argument("--scope", choices=["project", "global"], default="project")
    p_snap_restore.add_argument(
        "--preview",
        "--dry-run",
        dest="preview",
        action="store_true",
        help="Report additions/replacements/deletions without writing or backing up",
    )
    p_snap_restore.add_argument("--reason", type=str, default=None)

    # doctor
    p_doctor = sub.add_parser(
        "doctor",
        parents=[sub_common],
        help="Diagnose canonical and derived vault health without synchronizing",
    )
    p_doctor.add_argument("--scope", choices=["project", "global"], default="project")
    p_doctor.add_argument(
        "--fix",
        action="store_true",
        help="Rebuild only repairable derived index/vector/link drift, then report what remains",
    )

    # drill-down
    p_dd = sub.add_parser(
        "drill-down",
        parents=[sub_common],
        help="Drill down from an L1/L2 memory into raw L0 transcript turns",
    )
    p_dd.add_argument("id", nargs="?", default=None, help="Memory ID")
    p_dd.add_argument("--id", dest="flag_id", default=None, help="Memory ID")
    p_dd.add_argument("--context-turns", type=int, default=2)
    p_dd.add_argument(
        "--content",
        action="store_true",
        help=(
            "Slice canonical memory content (summary/body, no frontmatter or "
            "transcript) instead of hydrating raw transcript turns"
        ),
    )
    p_dd.add_argument(
        "--start",
        type=int,
        default=None,
        help="1-based inclusive first content line (requires --content)",
    )
    p_dd.add_argument(
        "--end",
        type=int,
        default=None,
        help="1-based inclusive last content line (requires --content)",
    )
    p_dd.add_argument(
        "--scope",
        choices=["project", "global", "all"],
        default=None,
        help="Scope used to resolve the memory ID for --content slices",
    )

    # evolve-skill
    p_evo = sub.add_parser(
        "evolve-skill",
        parents=[sub_common],
        help="Stage or apply a self-healing v+1 skill patch with pitfalls",
    )
    p_evo.add_argument("skill", type=str, help="Skill ID or slug")
    p_evo.add_argument("--pitfall", type=str, default=None)
    p_evo.add_argument("--steps", type=str, default=None)
    p_evo.add_argument("--auto-approve", action="store_true")
    p_evo.add_argument("--scope", choices=["project", "global"], default="project")

    # session-start
    p_ss = sub.add_parser(
        "session-start",
        parents=[sub_common],
        help="Generate stratified session-start memory bundle",
    )
    p_ss.add_argument("--file", action="append", dest="files", default=None)
    p_ss.add_argument("--task", type=str, default=None)
    p_ss.add_argument("--budget", type=int, default=None)

    # gc
    p_gc = sub.add_parser(
        "gc", parents=[sub_common], help="Run decay archival and transcript rotation"
    )
    p_gc.add_argument("--days", type=int, default=None)

    # import-docs
    p_imp = sub.add_parser(
        "import-docs",
        parents=[sub_common],
        help="Cold-start import repo README/CONTRIBUTING/AGENTS/ADR docs",
    )
    p_imp.add_argument("--repo", type=str, default=None)

    # import-transcripts
    p_impt = sub.add_parser(
        "import-transcripts",
        parents=[sub_common],
        help="Cold-start import historical coding-agent JSONL session transcripts",
    )
    p_impt.add_argument(
        "paths", nargs="*", default=None, help="Files or directories of .jsonl transcripts"
    )
    p_impt.add_argument("--max-sessions", type=int, default=20)
    p_impt.add_argument("--scope", choices=["project", "global"], default="project")

    # eval
    p_eval = sub.add_parser("eval", parents=[sub_common], help="Run evaluation benchmark suite")
    p_eval.add_argument("--fixtures", type=str, default=None)

    # adapter-config
    p_ada = sub.add_parser(
        "adapter-config", parents=[sub_common], help="Generate MCP and hook config for an agent"
    )
    # Keep in sync with generate_agent_config() in adapters.py, which owns the
    # per-agent config-file formats; agents without a dedicated adapter are
    # wired manually via the documented hook/MCP commands instead.
    p_ada.add_argument(
        "agent",
        choices=sorted(SUPPORTED_ADAPTERS),
    )

    # install
    p_install = sub.add_parser(
        "install",
        parents=[sub_common],
        help="Install the Agent Memory MCP server and hooks into detected agent configs",
    )
    p_install.add_argument(
        "--agents",
        type=str,
        default=None,
        help="Comma-separated agent ids to install (default: every detected agent)",
    )
    p_install.add_argument(
        "--mcp-command",
        type=str,
        default=None,
        help="Absolute path to the MCP server executable (default: resolved from PATH)",
    )
    p_install.add_argument(
        "--cli-command",
        type=str,
        default=None,
        help="Absolute path to the memory CLI executable (default: resolved from PATH)",
    )
    p_install.add_argument(
        "--project-dir",
        type=str,
        default=None,
        help="Pin AGENT_MEMORY_PROJECT_DIR for every agent (default: unset, resolved per cwd)",
    )
    p_install.add_argument("--no-hooks", action="store_true", help="Only install the MCP server")
    p_install.add_argument(
        "--include-missing",
        action="store_true",
        help="Also write configs for agents that are not detected on this machine",
    )
    p_install.add_argument("--dry-run", action="store_true", help="Report changes without writing")
    p_install.add_argument(
        "--check",
        action="store_true",
        help="Report install status per agent (installed/partial/missing/broken) without writing",
    )
    p_install.add_argument(
        "--rules",
        action="store_true",
        help=(
            "Also write the optional managed search/add/correct guidance into each "
            "agent's native global instruction file"
        ),
    )

    # uninstall
    p_uninstall = sub.add_parser(
        "uninstall",
        parents=[sub_common],
        help="Remove Agent Memory MCP server and hooks from agent configs",
    )
    p_uninstall.add_argument(
        "--agents",
        type=str,
        default=None,
        help="Comma-separated agent ids to uninstall (default: every detected agent)",
    )
    p_uninstall.add_argument(
        "--no-hooks", action="store_true", help="Only remove the MCP server entry"
    )
    p_uninstall.add_argument(
        "--include-missing",
        action="store_true",
        help="Also process configs for agents that are not detected on this machine",
    )
    p_uninstall.add_argument(
        "--dry-run", action="store_true", help="Report changes without writing"
    )
    p_uninstall.add_argument(
        "--rules",
        action="store_true",
        help="Also remove the managed Agent Memory block from native instruction files",
    )

    # hook
    p_hook = sub.add_parser(
        "hook", parents=[sub_common], help="Handle adapter lifecycle hook event"
    )
    p_hook.add_argument("event", choices=["session-start", "pre-prompt", "post-response", "stop"])
    p_hook.add_argument(
        "--payload-json",
        type=str,
        default=None,
        help="Hook payload as JSON (default: read the payload from stdin when present)",
    )
    p_hook.add_argument(
        "--text",
        action="store_true",
        help="Print the session-start bundle as plain text for context injection",
    )
    p_hook.add_argument(
        "--async-consolidation",
        action="store_true",
        help=(
            "On the stop event: queue the session for consolidation and return "
            "immediately instead of waiting for the extraction"
        ),
    )

    # watch
    p_watch = sub.add_parser(
        "watch",
        parents=[sub_common],
        help="Poll agent transcript files into memory (universal fallback for agents without hooks)",
    )
    p_watch.add_argument(
        "transcript_dir", type=str, help="Directory containing *.jsonl session transcripts"
    )
    p_watch.add_argument(
        "--interval", type=float, default=30.0, help="Seconds between polls (default: 30)"
    )
    p_watch.add_argument(
        "--once", action="store_true", help="Run a single poll and exit (for cron/systemd timers)"
    )
    p_watch.add_argument(
        "--session-timeout",
        type=float,
        default=30.0,
        help="Seconds of transcript idleness before a session is consolidated",
    )
    p_watch.add_argument(
        "--state-file",
        type=str,
        default=None,
        help="Watcher state file (default: <transcript_dir>/.watcher_state.json)",
    )

    return parser


def _hook_payload(payload_json: str | None) -> dict[str, Any]:
    """Resolve a hook payload from --payload-json, or from stdin when the agent pipes one."""
    if payload_json:
        try:
            parsed = json.loads(payload_json)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read()
    except (OSError, ValueError):
        return {}
    # A shell pipeline may prefix the payload with a byte-order mark (decoded as
    # mojibake when stdin uses a non-UTF-8 codec), so parse from the first
    # JSON delimiter instead of trusting the first character.
    raw = raw.strip()
    starts = [i for i in (raw.find("{"), raw.find("[")) if i >= 0]
    if not starts:
        return {}
    raw = raw[min(starts) :]
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def main(argv: list[str] | None = None) -> int:
    try:
        return _main_impl(argv)
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except Exception:
            pass
        return 0
    except Exception as exc:
        try:
            from agent_memory.logging import capture_exception

            capture_exception(exc, operation="cli.main")
        except Exception:
            pass
        raise


def _run_snapshot(args: argparse.Namespace) -> int:
    """Dispatch snapshot commands before any MemoryEngine construction.

    ``create``/``list``/``diff``/``preview`` operate on canonical files only and
    must never initialize a vault, open a database or synchronize an index.
    Actual ``restore`` reloads configuration and rebuilds the selected derived
    index inside :mod:`agent_memory.snapshots`.
    """
    common: dict[str, Any] = {"scope": args.scope, "cwd": args.cwd}
    action = args.snapshot_action
    if action == "create":
        result = create_snapshot(reason=args.reason, **common)
    elif action == "list":
        result = list_snapshots(**common)
    elif action == "diff":
        result = diff_snapshot(args.snapshot_id, against=args.against, **common)
    elif action == "restore":
        if args.preview:
            result = preview_restore(args.snapshot_id, **common)
        else:
            result = restore_snapshot(args.snapshot_id, reason=args.reason, **common)
    else:  # pragma: no cover - argparse enforces the choices
        result = {"ok": False, "error": "invalid_snapshot_action", "detail": str(action)}
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("ok") else 1


def _run_doctor(args: argparse.Namespace) -> int:
    """Dispatch doctor before any MemoryEngine construction.

    Diagnosis may open an existing database read-only, but it must never
    initialize a missing scope, create a layout, synchronize an index or
    repair anything implicitly. ``--fix`` rebuilds only derived state inside
    :mod:`agent_memory.doctor`.
    """
    try:
        result = run_doctor(scope=args.scope, fix=args.fix, cwd=args.cwd)
    except DoctorError as exc:
        result = exc.as_result()
    print(json.dumps(result, indent=2, default=str))
    if not result.get("ok"):
        return 1
    return 0 if result.get("health") == "ok" else 1


def _main_impl(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Maintenance read-only dispatch: snapshots must not construct an engine,
    # which would create missing scopes, a database and runtime directories.
    if args.command == "snapshot":
        return _run_snapshot(args)
    if args.command == "doctor":
        return _run_doctor(args)
    eng = MemoryEngine(cwd=args.cwd)

    if args.command == "search":
        from agent_memory.filters import parse_filter

        filters = None
        if args.filter:
            parsed = [parse_filter(x) for x in args.filter]
            filters = parsed if len(parsed) > 1 else parsed[0]
        try:
            results = eng.search(
                query=args.query,
                type_filter=args.type,
                scope=args.scope,
                limit=args.limit,
                as_of=args.as_of,
                include_archived=args.include_archived,
                filters=filters,
                category=args.category,
            )
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
            return 2
        tier = parse_disclosure_tier(args.tier)
        if args.json:
            if tier is None:
                search_payload = [
                    {
                        "id": r.record.id,
                        "type": r.record.type,
                        "status": r.record.status,
                        "scope": r.record.scope,
                        "summary": r.record.summary,
                        "score": round(r.score, 6),
                        "matched_channels": r.matched_channels,
                    }
                    for r in results
                ]
            else:
                search_payload = project_search_results(results, tier)
            print(json.dumps(search_payload, indent=2))
        else:
            print(
                eng.search_formatted(
                    query=args.query,
                    type_filter=args.type,
                    scope=args.scope,
                    limit=args.limit,
                    as_of=args.as_of,
                    include_archived=args.include_archived,
                    tier=tier,
                    filters=filters,
                    category=args.category,
                )
            )
        return 0

    if args.command == "recall":
        tier = parse_disclosure_tier(args.tier)
        res = eng.recall(entity=args.entity, limit=args.limit, tier=tier)
        if args.json:
            if tier is None:
                records_payload = [
                    r.to_frontmatter_dict() | {"summary": r.summary, "body": r.body}
                    for r in res["records"]
                ]
            else:
                records_payload = [project_record(r, tier) for r in res["records"]]
            print(
                json.dumps(
                    {
                        "entity": res["entity"],
                        "related_entities": res["related_entities"],
                        "stale_warnings": res.get("stale_warnings", []),
                        "records": records_payload,
                    },
                    indent=2,
                )
            )
        else:
            print(res["formatted"] or f"No memories for {args.entity}")
        return 0

    if args.command == "add":
        try:
            rec = eng.add(
                content=args.content,
                type=args.type,
                scope=args.scope,
                confidence=args.confidence,
                entities=args.entities,
                categories=args.categories,
                metadata=(json.loads(args.metadata) if args.metadata else None),
                expires_at=args.expires_at,
                ttl_policy=args.ttl,
                agent=args.agent,
                session_id=args.session_id,
                trust=args.trust,
            )
        except TTLValidationError as exc:
            print(json.dumps(exc.as_result(), indent=2))
            return 2
        print(
            json.dumps(
                {
                    "id": rec.id,
                    "status": rec.status,
                    "scope": rec.scope,
                    "rel_path": rec.rel_path,
                    "trust": rec.source.trust,
                    "quarantined": rec.is_quarantined,
                    "security_findings": [dict(item) for item in (rec.security_findings or [])],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "correct":
        res = eng.correct(
            target=args.target,
            content=args.content,
            mode=args.mode,
            scope=args.scope,
            summary=args.summary,
            body=args.body,
            entities=args.entities,
            categories=args.categories,
            metadata=(json.loads(args.metadata) if args.metadata else None),
            reason=args.reason,
            actor=args.actor,
            session_id=args.session_id,
            agent=args.agent,
            trust=args.trust,
        )
        print(json.dumps(res, indent=2, default=str))
        return 0 if res.get("ok") else 1

    if args.command == "forget":
        target_id = args.id or args.flag_id
        if not target_id:
            print(json.dumps({"deleted": False, "error": "missing_id"}, indent=2))
            return 1
        ok = eng.forget(target_id)
        print(json.dumps({"id": target_id, "deleted": ok}, indent=2))
        return 0 if ok else 1

    if args.command == "dispute":
        target_id = args.id or args.flag_id
        reason = args.reason or args.flag_reason or "disputed via CLI"
        if not target_id:
            print(json.dumps({"disputed": False, "error": "missing_id"}, indent=2))
            return 1
        disputed_rec = eng.dispute(target_id, reason=reason)
        if disputed_rec is None:
            print(json.dumps({"id": target_id, "disputed": False, "error": "not_found"}, indent=2))
            return 1
        print(
            json.dumps(
                {"id": disputed_rec.id, "disputed": True, "status": disputed_rec.status},
                indent=2,
            )
        )
        return 0

    if args.command == "promote":
        target_id = args.id or args.flag_id
        if not target_id:
            print(json.dumps({"ok": False, "error": "missing_id"}, indent=2))
            return 1
        res = eng.promote(target_id, to_scope=args.to_scope, copy=args.copy)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "consolidate":
        raw_atoms = json.loads(args.atoms_json) if args.atoms_json else None
        telemetry = json.loads(args.telemetry_json) if args.telemetry_json else None
        open_loops: list[str] | None = None
        if args.open_loops_json:
            open_loops = json.loads(args.open_loops_json)
        elif args.open_loops:
            open_loops = list(args.open_loops)
        atoms: list[dict[str, Any]] | None = None
        if isinstance(raw_atoms, dict):
            atoms = raw_atoms.get("atoms", [])
            if open_loops is None and "open_loops" in raw_atoms:
                open_loops = raw_atoms.get("open_loops")
            if telemetry is None and "telemetry" in raw_atoms:
                telemetry = raw_atoms.get("telemetry")
        elif isinstance(raw_atoms, list):
            atoms = raw_atoms
        res = eng.consolidate(
            session_id=args.session_id,
            atoms=atoms,
            telemetry=telemetry,
            open_loops=open_loops,
            scope=args.scope,
            agent=args.agent,
            run_fallback_extractor=(
                atoms is None and telemetry is None and open_loops is None and not args.schema_only
            ),
        )
        print(json.dumps(res, indent=2, default=str))
        return 0

    if args.command == "telemetry":
        items: list[dict[str, Any]] = []
        if args.telemetry_json:
            items.extend(json.loads(args.telemetry_json))
        for mid in args.used or []:
            items.append({"memory_id": mid, "label": "used", "outcome": "used"})
        for mid in args.ignored or []:
            items.append({"memory_id": mid, "label": "ignored", "outcome": "ignored"})
        for mid in args.harmful or []:
            items.append({"memory_id": mid, "label": "harmful", "outcome": "harmful"})
        res = eng.consolidate(
            session_id=args.session_id,
            atoms=[],
            telemetry=items,
            scope=args.scope,
            run_fallback_extractor=False,
        )
        print(json.dumps(res, indent=2, default=str))
        return 0

    if args.command == "review":
        raw_action = str(args.action or args.flag_action or "list")
        action_lit: Literal["list", "approve", "reject"] = (
            "approve"
            if raw_action == "approve"
            else ("reject" if raw_action == "reject" else "list")
        )
        target_id = args.id or args.flag_id
        res = eng.review(
            action=action_lit,
            memory_id=target_id,
            promote_to_core=args.core,
            scope=args.scope,
        )
        print(json.dumps(res, indent=2, default=str))
        return 0 if res.get("ok", True) else 1

    if args.command == "sync":
        res = eng.sync(rebuild=args.rebuild)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "remote-sync":
        res = eng.remote_sync(
            scope=args.scope,
            remote=args.remote,
            branch=args.branch,
            remote_url=args.remote_url,
            init=args.init,
            pull=not args.no_pull,
            push=not args.no_push,
            message=args.message,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "explain":
        target_id = args.id or args.flag_id
        if not target_id:
            print(json.dumps({"error": "missing_id"}, indent=2))
            return 1
        info = eng.explain(target_id)
        if info is None:
            print(json.dumps({"id": target_id, "error": "not_found"}, indent=2))
            return 1
        print(json.dumps(info, indent=2, default=str))
        return 0

    if args.command == "categories":
        res = eng.categories(args.prefix, scope=args.scope)
        print(json.dumps(res, indent=2, default=str))
        return 0 if res.get("ok") else 1

    if args.command == "grep":
        res = eng.grep(
            args.pattern,
            scope=args.scope,
            regex=args.regex,
            ignore_case=args.ignore_case,
            limit=args.limit,
            context=args.context,
        )
        if not args.json:
            for match in res.get("matches", []):
                print(f"{match['memory_id']}:{match['line']}: {match['text']}")
            if res.get("truncated"):
                print(f"... truncated at {args.limit} matches")
            return 0
        print(json.dumps(res, indent=2, default=str))
        return 0 if res.get("ok") else 1

    if args.command == "graph":
        target_id = args.id or args.flag_id
        res = eng.graph(
            target_id,
            scope=args.scope,
            direction=args.direction,
            record_recommendations=args.record_recommendations,
        )
        print(json.dumps(res, indent=2, default=str))
        return 0 if res.get("ok") else 1

    if args.command == "drill-down":
        target_id = args.id or args.flag_id
        if not target_id:
            print(json.dumps({"error": "missing_id"}, indent=2))
            return 1
        if (args.start is not None or args.end is not None) and not args.content:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "content_required",
                        "detail": "--start/--end select memory-content lines; add --content",
                        "id": target_id,
                    },
                    indent=2,
                )
            )
            return 1
        if args.content:
            sliced = eng.slice_memory(
                target_id,
                start_line=args.start,
                end_line=args.end,
                scope=args.scope,
            )
            print(json.dumps(sliced, indent=2, default=str))
            return 0 if sliced.get("ok") else 1
        dd = eng.drill_down(target_id, context_turns=args.context_turns)
        if dd is None:
            print(json.dumps({"id": target_id, "error": "not_found"}, indent=2))
            return 1
        print(json.dumps(dd, indent=2, default=str))
        return 0

    if args.command == "evolve-skill":
        evolved = eng.evolve_skill(
            skill_id_or_name=args.skill,
            pitfall_note=args.pitfall,
            updated_steps=args.steps,
            auto_approve=args.auto_approve,
            scope=args.scope,
        )
        if evolved is None:
            print(json.dumps({"skill": args.skill, "error": "not_found"}, indent=2))
            return 1
        print(
            json.dumps(
                {
                    "id": evolved.id,
                    "version": evolved.version,
                    "status": evolved.status,
                    "supersedes": evolved.supersedes,
                    "rel_path": evolved.rel_path,
                    "trust": evolved.source.trust,
                    "quarantined": evolved.is_quarantined,
                    "security_findings": [dict(item) for item in (evolved.security_findings or [])],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "session-start":
        bundle = eng.session_start(
            touched_files=args.files,
            task_hint=args.task,
            max_tokens=args.budget,
        )
        if args.json:
            print(json.dumps(bundle, indent=2, default=str))
        else:
            print(bundle["text"])
        return 0

    if args.command == "gc":
        res = eng.gc(archive_days=args.days)
        print(json.dumps(res, indent=2, default=str))
        return 0

    if args.command == "import-docs":
        repo = Path(args.repo).resolve() if args.repo else None
        recs = eng.import_project_docs(repo_root=repo)
        print(
            json.dumps(
                {
                    "imported": len(recs),
                    "ids": [r.id for r in recs],
                    "quarantined": [r.id for r in recs if r.is_quarantined],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "import-transcripts":
        res = eng.import_session_transcripts(
            source_paths=args.paths or None,
            max_sessions=args.max_sessions,
            scope=args.scope,
        )
        print(json.dumps(res, indent=2, default=str))
        return 0

    if args.command == "eval":
        res = run_eval(fixtures_path=args.fixtures)
        print(json.dumps(res, indent=2, default=str))
        return 0 if res.get("passed") else 1

    if args.command == "adapter-config":
        cfg = generate_agent_config(args.agent, project_root=eng.cwd)
        print(json.dumps(cfg, indent=2))
        return 0

    if args.command == "install":
        agents = [a.strip() for a in args.agents.split(",") if a.strip()] if args.agents else None
        if args.check:
            checks = check_all(
                agents=agents,
                include_missing=args.include_missing,
                rules=args.rules,
            )
            payload = {
                "ok": True,
                "agents": checks,
                "installed": sum(1 for c in checks if c["status"] == "installed"),
                "partial": sum(1 for c in checks if c["status"] == "partial"),
                "broken": sum(1 for c in checks if c["status"] == "broken"),
            }
            print(json.dumps(payload, indent=2))
            return 0
        env: dict[str, str] = {}
        if args.project_dir:
            env["AGENT_MEMORY_PROJECT_DIR"] = str(Path(args.project_dir).resolve())
        reports = install_all(
            mcp_command=args.mcp_command,
            cli_command=args.cli_command,
            env=env,
            agents=agents,
            write_hooks=not args.no_hooks,
            dry_run=args.dry_run,
            include_missing=args.include_missing,
            rules=args.rules,
        )
        payload = {
            "ok": True,
            "dry_run": bool(args.dry_run),
            "agents": [r.to_dict() for r in reports],
            "installed": sum(1 for r in reports if r.mcp_written),
            "hooks_installed": sum(1 for r in reports if r.hooks_written),
            "rules_installed": sum(1 for r in reports if r.rules_written),
        }
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "uninstall":
        agents = [a.strip() for a in args.agents.split(",") if a.strip()] if args.agents else None
        reports = uninstall_all(
            agents=agents,
            write_hooks=not args.no_hooks,
            dry_run=args.dry_run,
            include_missing=args.include_missing,
            rules=args.rules,
        )
        payload = {
            "ok": True,
            "dry_run": bool(args.dry_run),
            "agents": [r.to_dict() for r in reports],
            "removed": sum(1 for r in reports if r.mcp_written),
            "hooks_removed": sum(1 for r in reports if r.hooks_written),
            "rules_removed": sum(
                1 for r in reports if r.rules_status in ("removed", "would_remove")
            ),
        }
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "hook":
        payload = _hook_payload(args.payload_json)
        res = handle_hook_event(
            args.event,
            payload=payload,
            project_store=eng.project_store,
            global_store=eng.global_store,
            async_consolidation=bool(getattr(args, "async_consolidation", False)),
        )
        if args.text and args.event == "session-start":
            bundle = res.get("bundle") or {}
            print(bundle.get("text", ""))
            return 0
        print(json.dumps(res, indent=2, default=str))
        return 0

    if args.command == "watch":
        transcript_dir = Path(args.transcript_dir)
        if not transcript_dir.is_dir():
            print(
                json.dumps({"error": f"transcript dir not found: {transcript_dir}"}, indent=2),
                file=sys.stderr,
            )
            return 2
        watcher = TranscriptWatcher(
            transcript_dir,
            state_file=args.state_file,
            project_store=eng.project_store,
            global_store=eng.global_store,
            session_timeout=args.session_timeout,
        )
        if args.once:
            print(json.dumps(watcher.poll_once(), indent=2))
            return 0
        try:
            while True:
                report = watcher.poll_once()
                if report["ingested_turns"] or report["completed_sessions"]:
                    print(json.dumps(report), flush=True)
                time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
