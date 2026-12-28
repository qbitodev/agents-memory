"""Command-line argument definitions for the memory CLI."""

from __future__ import annotations

import argparse

from agent_memory.adapters import SUPPORTED_ADAPTERS
from agent_memory.disclosure import DISCLOSURE_TIERS


def add_subcommands(parser: argparse.ArgumentParser) -> None:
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
        "--min-coverage",
        type=float,
        default=None,
        help=(
            "Abstain: drop results covering less than this fraction (0-1) of the "
            "query's terms; an empty result means nothing relevant"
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
            "Progressive disclosure tier: l0 abstract, outline body headings with "
            "line numbers, l1 bounded overview with entities/anchors, l2 full "
            "selected content (omit for legacy output)"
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
            "Progressive disclosure tier: l0 abstract, outline body headings with "
            "line numbers, l1 bounded overview with entities/anchors, l2 full "
            "selected content (omit for legacy output)"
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
    p_add.add_argument(
        "--allow-duplicate",
        action="store_true",
        help="Write even when an active memory with identical content exists (default: reuse it)",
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
    p_forget.add_argument(
        "--reason",
        type=str,
        default=None,
        help="Reason recorded (redacted) in the content-free erasure receipt",
    )

    # stats
    p_stats = sub.add_parser(
        "stats", parents=[sub_common], help="Counts, lifecycle health and recall telemetry"
    )
    p_stats.add_argument("--scope", choices=["project", "global", "all"], default="all")
    p_stats.add_argument(
        "--stale-days",
        type=int,
        default=90,
        help="Active records not recalled (or created) within N days count as stale",
    )

    # export / import
    p_export = sub.add_parser(
        "export", parents=[sub_common], help="Write a redacted JSONL bundle of active memories"
    )
    p_export.add_argument("--scope", choices=["project", "global", "all"], default="all")
    p_export.add_argument(
        "--output", type=str, default="-", help="Bundle path (default: stdout, '-')"
    )
    p_import = sub.add_parser(
        "import",
        parents=[sub_common],
        help="Re-add memories from a JSONL bundle (redacted, scanned, deduplicated)",
    )
    p_import.add_argument("bundle", type=str, help="Bundle path ('-' reads stdin)")
    p_import.add_argument(
        "--scope",
        choices=["project", "global"],
        default=None,
        help="Override every entry's scope (default: keep the bundle's scope)",
    )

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
    p_eval.add_argument(
        "--quality-only",
        action="store_true",
        help=(
            "Assert the recall and precision targets only; the p95 latency budget "
            "is hardware-dependent and is still measured and reported"
        ),
    )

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
