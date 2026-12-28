"""Command-line interface (`memory`) for Agent Memory."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Literal

from agent_memory._cli_parser import add_subcommands
from agent_memory._fsio import write_text_lf
from agent_memory.adapters import (
    TranscriptWatcher,
    generate_agent_config,
    handle_hook_event,
)
from agent_memory.disclosure import (
    parse_disclosure_tier,
    project_record,
    project_search_results,
)
from agent_memory.doctor import DoctorError, run_doctor
from agent_memory.engine import MemoryEngine
from agent_memory.eval_harness import DEFAULT_TARGETS, quality_only, run_eval
from agent_memory.install import check_all, install_all, uninstall_all
from agent_memory.retrieval import format_results_within_budget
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
    parser.add_argument("-V", "--version", action="version", version="%(prog)s 0.4.0")
    parser.add_argument("--cwd", type=str, default=None, help="Working directory override")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    add_subcommands(parser)
    return parser


MAX_HOOK_PAYLOAD_BYTES = 1_048_576
"""Maximum accepted agent hook payload from stdin."""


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
        raw = sys.stdin.read(MAX_HOOK_PAYLOAD_BYTES + 1)
    except (OSError, ValueError):
        return {}
    if len(raw.encode("utf-8")) > MAX_HOOK_PAYLOAD_BYTES:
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
                min_coverage=args.min_coverage,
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
                format_results_within_budget(
                    results=results,
                    max_tokens=eng.config.retrieval.auto_recall_budget_tokens,
                    project_name=eng.config.project_name,
                    tier=tier,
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
        duplicate = (
            None
            if args.allow_duplicate
            else eng.find_duplicate(
                args.content,
                type=args.type,
                scope=args.scope,
                expires_at=args.expires_at,
                ttl_policy=args.ttl,
            )
        )
        try:
            rec = duplicate or eng.add(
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
                    "duplicate": duplicate is not None,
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
        erased = eng.erase(target_id, reason=args.reason, agent="cli")
        print(json.dumps(erased, indent=2))
        return 0 if erased["deleted"] else 1

    if args.command == "stats":
        try:
            res = eng.stats(args.scope, stale_days=args.stale_days)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": "invalid_input", "detail": str(exc)}))
            return 2
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        for item in res["scopes"]:
            health, recall = item["health"], item["recall"]
            rate = "n/a" if recall["used_rate"] is None else f"{recall['used_rate']:.0%}"
            print(f"[{item['scope']}] {item['total']} records, {item['active']} active")
            for label in ("by_type", "by_level", "by_status", "by_category"):
                counts = ", ".join(f"{k}={v}" for k, v in item[label].items()) or "-"
                print(f"  {label[3:]}: {counts}")
            print(
                f"  health: expired={health['expired']} stale={health['stale']} "
                f"(>{health['stale_days']}d) staged={health['staged']} "
                f"near_duplicates={health['near_duplicates']}"
            )
            print(
                f"  recall: used={recall['used']} ignored={recall['ignored']} "
                f"harmful={recall['harmful']} used_rate={rate}"
            )
        return 0

    if args.command == "export":
        try:
            exported = eng.export_bundle(args.scope)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": "invalid_input", "detail": str(exc)}))
            return 2
        if args.output == "-":
            sys.stdout.write(exported)
        else:
            write_text_lf(Path(args.output), exported)
            print(json.dumps({"output": args.output, "records": exported.count("\n") - 1}))
        return 0

    if args.command == "import":
        bundle_text = (
            sys.stdin.read()
            if args.bundle == "-"
            else Path(args.bundle).read_text(encoding="utf-8")
        )
        try:
            result = eng.import_bundle(bundle_text, scope=args.scope)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": "invalid_bundle", "detail": str(exc)}))
            return 2
        print(json.dumps(result, indent=2))
        return 0 if not result["rejected"] else 1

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
        targets = quality_only() if args.quality_only else DEFAULT_TARGETS
        res = run_eval(fixtures_path=args.fixtures, targets=targets)
        print(json.dumps(res, indent=2, default=str))
        if res.get("missed_targets"):
            print(
                "missed targets: " + ", ".join(str(key) for key in res["missed_targets"]),
                file=sys.stderr,
            )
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
