"""Transcript-driven memory consolidation and lifecycle management (Tier 1/2/3 extraction, L0-L3 gating)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from agent_memory._consolidation_capture import (
    _normalize_transcript_line,
    _read_jsonl_file,
    _redact_obj,
    append_transcript,
    append_transcript_turn,
    read_transcript,
)
from agent_memory._consolidation_extract import (
    _entities_from_text,
    extract_atoms_fallback,
    get_extraction_prompt_and_schema,
)
from agent_memory._consolidation_extract import (
    _extract_api as _extract_api,
)
from agent_memory._consolidation_extract import (
    _extract_cli as _extract_cli,
)
from agent_memory._consolidation_ingest import (
    MergeThresholds,
    _get_active,
    apply_telemetry,
    compute_record_heat,
    ingest_extracted_atoms,
)
from agent_memory._consolidation_ingest import (
    _merge_atom_into_record as _merge_atom_into_record,
)
from agent_memory._consolidation_ingest import (
    _stage_l3_candidate as _stage_l3_candidate,
)
from agent_memory._consolidation_lifecycle import dispute_memory, review_staging, run_gc
from agent_memory._fsio import write_text_lf
from agent_memory.config import load_config
from agent_memory.models import (
    MemoryRecord,
    MemorySource,
    generate_memory_id,
    utc_now_iso,
)
from agent_memory.security import (
    apply_quarantine,
    scan_record,
)

__all__ = [
    "JOB_SUFFIX",
    "QUEUE_DIRNAME",
    "MergeThresholds",
    "append_transcript",
    "append_transcript_turn",
    "apply_telemetry",
    "compute_record_heat",
    "dispute_memory",
    "drill_down_transcript",
    "enqueue_consolidation",
    "extract_atoms_fallback",
    "get_extraction_prompt_and_schema",
    "import_docs",
    "import_transcripts",
    "ingest_extracted_atoms",
    "list_queued_consolidations",
    "process_consolidation_queue",
    "queue_dir",
    "read_transcript",
    "review_staging",
    "run_gc",
    "run_queued_consolidation",
]


def _parse_anchor_range(anchor: str | None, turn: int, max_turn: int) -> tuple[int, int]:
    nums = [int(x) for x in re.findall(r"\d+", str(anchor or ""))]
    if len(nums) >= 2:
        return min(nums[0], nums[1]), max(nums[0], nums[1])
    if len(nums) == 1:
        return nums[0], nums[0]
    if turn > 0:
        return turn, turn
    return 0, max_turn


def drill_down_transcript(
    store: Any, memory_id: str, context_turns: int = 2
) -> dict[str, Any] | None:
    """Resolve an L1-L3 memory back to its redacted L0 transcript turns and context window."""
    record = _get_active(store, memory_id)
    if record is None:
        return None
    scope_dir = Path(store.scope_dir)
    primary_sid = str(getattr(record.source, "session_id", "") or "manual")
    primary_turn = int(getattr(record.source, "turn", 0) or 0)
    primary_path = getattr(record.source, "transcript_path", None)
    primary_anchor = getattr(record.source, "transcript_anchor", None)

    candidates: list[tuple[str, str | None, str | None]] = [
        (primary_sid, str(primary_anchor) if primary_anchor else None, primary_path)
    ]
    for prov in record.extra_provenance or []:
        if not isinstance(prov, dict):
            continue
        p_sid = prov.get("session_id") or prov.get("merged_session_id")
        p_anchor = prov.get("transcript_anchor")
        p_path = prov.get("transcript_path")
        if p_anchor and not primary_anchor:
            primary_anchor = str(p_anchor)
        if p_path and not primary_path:
            primary_path = str(p_path)
        if p_sid:
            candidates.append(
                (str(p_sid), str(p_anchor) if p_anchor else None, str(p_path) if p_path else None)
            )

    chosen_sid = primary_sid
    chosen_anchor: str | None = str(primary_anchor) if primary_anchor else None
    all_turns: list[dict[str, Any]] = []
    for sid, cand_anchor, cand_path in candidates:
        turns = read_transcript(scope_dir, sid)
        if not turns:
            turns = _read_jsonl_file(scope_dir / "transcripts" / "archive" / f"{sid}.jsonl")
        if not turns and (cand_path or primary_path):
            raw_p = Path(str(cand_path or primary_path))
            turns = _read_jsonl_file(raw_p if raw_p.is_file() else (scope_dir / raw_p))
        if turns:
            chosen_sid = sid
            chosen_anchor = cand_anchor or chosen_anchor
            all_turns = turns
            break

    has_zero_anchor = bool(chosen_anchor and re.search(r"(?:^|\D)0(?:\D|$)", chosen_anchor))
    base_idx = 0 if has_zero_anchor else 1
    normalized_turns: list[dict[str, Any]] = []
    for idx, t in enumerate(all_turns):
        if isinstance(t.get("turn"), (int, float)):
            normalized_turns.append(t)
        else:
            normalized_turns.append({"turn": idx + base_idx, **t})
    all_turns = normalized_turns

    max_turn = max((int(t.get("turn", idx)) for idx, t in enumerate(all_turns)), default=0)
    start, end = _parse_anchor_range(chosen_anchor, primary_turn, max_turn)
    ctx = max(0, int(context_turns))
    win_start, win_end = max(0, start - ctx), end + ctx
    matched = [
        t
        for t in all_turns
        if isinstance(t.get("turn"), (int, float)) and win_start <= int(t["turn"]) <= win_end
    ]
    if not matched:
        matched = all_turns[:20]
    return {
        "memory_id": record.id,
        "summary": record.summary,
        "level": record.level,
        "session_id": chosen_sid,
        "transcript_anchor": chosen_anchor,
        "turn_range": [win_start, win_end],
        "turns": [_redact_obj(t) for t in matched],
        "total_session_turns": len(all_turns),
    }


_IMPORTABLE_DOCS = ("README.md", "CONTRIBUTING.md", "AGENTS.md", "CLAUDE.md")


def import_docs(store: Any, repo_root: Path) -> list[MemoryRecord]:
    """Cold-start importer: seeded memories from canonical repo docs and ADRs."""
    root = Path(repo_root)
    imported: list[MemoryRecord] = []
    if not root.is_dir():
        return imported
    candidates: list[tuple[str, Path]] = [
        (name, root / name) for name in _IMPORTABLE_DOCS if (root / name).is_file()
    ]
    adr_dir = root / "docs" / "adr"
    if adr_dir.is_dir():
        candidates.extend((f"docs/adr/{p.name}", p) for p in sorted(adr_dir.glob("*.md")))
    for rel, path in candidates:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not raw.strip():
            continue
        title, summary, body = _summarize_doc(_strip_frontmatter(raw), rel)
        if not summary:
            continue
        record = MemoryRecord(
            id=generate_memory_id(),
            type="semantic",
            summary=summary,
            body=body,
            level="L1",
            status="verified",
            scope="project",
            entities=[f"path:{rel}"] + _entities_from_text(title + "\n" + body)[:8],
            source=MemorySource(agent="cli", session_id="import", trust="untrusted"),
            ttl_policy="permanent",
            extra_provenance=[
                {
                    "imported_from": str(path),
                    "imported_at": utc_now_iso(),
                    "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                }
            ],
        )
        findings = scan_record(record)
        if findings:
            apply_quarantine(record, findings)
        try:
            imported.append(store.upsert_record(record))
        except Exception:
            continue
    return imported


def _strip_frontmatter(text: str) -> str:
    stripped = text.lstrip()
    if stripped.startswith("---"):
        parts = stripped.split("\n---", 1)
        if len(parts) == 2:
            return parts[1].lstrip("\n")
    return text


def _summarize_doc(text: str, rel: str) -> tuple[str, str, str]:
    lines = [line for line in text.splitlines() if line.strip()]
    title = next((ln.lstrip("#").strip() for ln in lines if ln.strip().startswith("#")), "")
    if not title:
        title = Path(rel).stem.replace("_", " ").replace("-", " ").strip() or rel
    summary = f"Project doc ({rel}): {title}".strip()
    h_idx = next((idx for idx, ln in enumerate(lines) if ln.strip().startswith("#")), 0)
    body = "\n".join(ln for ln in lines[h_idx + 1 :] if not ln.strip().startswith("<!--")).strip()
    return title, summary[:220], (body or title)[:2000]


def import_transcripts(
    store: Any,
    source_paths: Sequence[Path | str] | None = None,
    max_sessions: int = 20,
    embedding_provider: Any = None,
    agent: str = "transcript-import",
) -> dict[str, Any]:
    """Cold-start importer: ingest past JSONL session transcripts into L0 -> L1/L2 memory."""
    scope_dir = Path(store.scope_dir)
    l0_dir = (scope_dir / "transcripts").resolve()
    files: list[Path] = []
    for raw in list(source_paths) if source_paths else [l0_dir]:
        p = Path(raw)
        if p.is_file() and p.suffix == ".jsonl":
            resolved_file = p.resolve(strict=True)
            source_root = p.parent.resolve()
            if not resolved_file.is_relative_to(source_root) or p.is_symlink():
                continue
            files.append(p)
        elif p.is_dir():
            source_root = p.resolve()
            files.extend(
                f
                for f in p.rglob("*.jsonl")
                if f.is_file()
                and not f.is_symlink()
                and f.resolve(strict=True).is_relative_to(source_root)
            )
    seen: set[Path] = set()
    unique: list[Path] = []
    for f in sorted(files, key=lambda x: x.stat().st_mtime if x.exists() else 0.0, reverse=True):
        if f.resolve() not in seen:
            seen.add(f.resolve())
            unique.append(f)

    scanned = total_created = total_merged = total_staged = total_quarantined = 0
    imported_ids: list[str] = []
    for fpath in unique[: max(1, int(max_sessions))]:
        scanned += 1
        turns: list[dict[str, Any]] = []
        for entry in _read_jsonl_file(fpath):
            turns.extend(_normalize_transcript_line(entry, len(turns) + 1))
        if not turns:
            continue
        resolved_path = fpath.resolve()
        in_l0 = resolved_path.parent == l0_dir
        sid = (
            fpath.stem
            if in_l0
            else f"import_{hashlib.sha256(os.fsencode(resolved_path)).hexdigest()[:32]}"
        )
        sid = re.sub(r"[^A-Za-z0-9_.:-]", "_", sid)
        if ".." in sid or not sid:
            sid = "imported_session"
        if not in_l0:
            for idx, t in enumerate(turns, start=1):
                append_transcript_turn(
                    scope_dir,
                    sid,
                    int(t.get("turn", idx)),
                    role=str(t.get("role", "user")),
                    content=str(t.get("content", "")),
                )
        extracted = extract_atoms_fallback(turns)
        ingested = ingest_extracted_atoms(
            store,
            session_id=sid,
            atoms=extracted.get("atoms", []),
            open_loops=extracted.get("open_loops", []),
            embedding_provider=embedding_provider,
            agent=agent,
            trust="transcript",
        )
        total_created += len(ingested.get("created", []))
        total_merged += len(ingested.get("merged", []))
        total_staged += len(ingested.get("staged", []))
        total_quarantined += len(ingested.get("quarantined", []))
        imported_ids.append(sid)

    return {
        "sessions_scanned": scanned,
        "sessions_imported": len(imported_ids),
        "created": total_created,
        "merged": total_merged,
        "staged": total_staged,
        "quarantined": total_quarantined,
        "session_ids": imported_ids,
    }


# ---------------------------------------------------------------------------
# Async consolidation queue (Stop-hook path)
# ---------------------------------------------------------------------------

#: Durable queue directory, relative to the scope directory. The queue lives
#: inside the scope so a project and a global vault never share jobs.
QUEUE_DIRNAME = "queue"
#: Job payload filename for one queued consolidation request.
JOB_SUFFIX = ".json"


def queue_dir(scope_dir: Path | str) -> Path:
    """Return the durable consolidation queue directory for one scope."""
    return Path(scope_dir) / QUEUE_DIRNAME


def _job_path(scope_dir: Path | str, session_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(session_id)) or "session"
    return queue_dir(scope_dir) / f"{safe}{JOB_SUFFIX}"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    write_text_lf(tmp, json.dumps(payload, indent=2, default=str))
    os.replace(tmp, path)


def enqueue_consolidation(
    scope_dir: Path | str,
    session_id: str,
    *,
    agent: str = "hook",
    scope: str = "project",
    cwd: Path | str | None = None,
    project_dir: Path | str | None = None,
    global_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Write one durable consolidation job and return its queue descriptor.

    The job is intentionally *durable*: it is a JSON file on disk, so a hook
    process that exits immediately still leaves the request recoverable by the
    detached worker (or by a later session). Writing the job never extracts or
    ingests anything, which is what keeps the Stop hook fast.
    """
    path = _job_path(scope_dir, session_id)
    job = {
        "session_id": str(session_id),
        "agent": str(agent or "hook"),
        "scope": str(scope or "project"),
        "queued_at": utc_now_iso(),
        "status": "queued",
    }
    if cwd is not None:
        job["cwd"] = str(cwd)
    if project_dir is not None:
        job["project_dir"] = str(project_dir)
    if global_dir is not None:
        job["global_dir"] = str(global_dir)
    _atomic_write_json(path, job)
    return {
        "session_id": job["session_id"],
        "status": "queued",
        "queued_at": job["queued_at"],
        "job_path": str(path),
    }


def list_queued_consolidations(scope_dir: Path | str) -> list[dict[str, Any]]:
    """Return the pending consolidation jobs of one scope, oldest first."""
    directory = queue_dir(scope_dir)
    if not directory.is_dir():
        return []
    jobs: list[dict[str, Any]] = []
    for path in sorted(directory.glob(f"*{JOB_SUFFIX}")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict):
            jobs.append(payload)
    jobs.sort(key=lambda item: str(item.get("queued_at") or ""))
    return jobs


def _clear_queued_consolidation(scope_dir: Path | str, session_id: str) -> None:
    """Remove the queue entry for one session (best effort)."""
    path = _job_path(scope_dir, session_id)
    with suppress(OSError):
        path.unlink()


def run_queued_consolidation(
    scope_dir: Path | str,
    session_id: str,
    *,
    agent: str = "hook",
    scope: str = "project",
    embedding_provider: Any = None,
) -> dict[str, Any]:
    """Run one queued consolidation job in the current process.

    Reads the session transcript, extracts atoms with the configured fallback
    tiers and ingests them through the normal L0 -> L1 -> L2 -> L3 gates.
    Returns the ingestion summary; failures are reported, never raised, so a
    detached worker cannot crash the hook that spawned it.
    """
    from agent_memory.store import ScopeStore

    scope_path = Path(scope_dir)
    try:
        store = ScopeStore(
            scope_path,
            scope="global" if scope == "global" else "project",
            is_project=scope != "global",
            embedding_provider=embedding_provider,
        )
        turns = read_transcript(scope_path, session_id)
        if not turns:
            _clear_queued_consolidation(scope_path, session_id)
            return {
                "session_id": session_id,
                "status": "skipped",
                "reason": "no_transcript",
                "created": [],
                "merged": [],
                "staged": [],
            }
        extracted = extract_atoms_fallback(turns)
        ingested = ingest_extracted_atoms(
            store,
            session_id=session_id,
            atoms=extracted.get("atoms") or [],
            open_loops=extracted.get("open_loops") or [],
            embedding_provider=embedding_provider,
            agent=agent,
            trust="transcript",
        )
        _clear_queued_consolidation(scope_path, session_id)
        return {
            "session_id": session_id,
            "status": "consolidated",
            "created": list(ingested.get("created") or []),
            "merged": list(ingested.get("merged") or []),
            "staged": list(ingested.get("staged") or []),
            "quarantined": list(ingested.get("quarantined") or []),
        }
    except Exception as exc:  # pragma: no cover - defensive worker boundary
        return {
            "session_id": session_id,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
        }


def _worker_scope_dir(job: dict[str, Any]) -> Path:
    """Resolve the scope directory a queued job belongs to."""
    scope = str(job.get("scope") or "project")
    if scope == "global":
        raw = job.get("global_dir")
        if raw:
            return Path(str(raw))
        config = load_config(cwd=job.get("cwd"))
        return Path(config.global_dir)
    raw = job.get("project_dir")
    if raw:
        return Path(str(raw))
    config = load_config(cwd=job.get("cwd"))
    if config.project_dir is not None:
        return Path(config.project_dir)
    return Path(config.global_dir)


def process_consolidation_queue(cwd: Path | str | None = None) -> dict[str, Any]:
    """Drain every pending consolidation job of the resolved scopes.

    This is the body of the detached worker. It is intentionally importable so
    the CLI can run it in-process for tests, while the Stop hook spawns it as
    a detached subprocess.
    """
    config = load_config(cwd=cwd)
    scope_dirs: list[Path] = []
    if config.project_dir is not None:
        scope_dirs.append(Path(config.project_dir))
    scope_dirs.append(Path(config.global_dir))

    processed: list[dict[str, Any]] = []
    for scope_path in scope_dirs:
        for job in list_queued_consolidations(scope_path):
            session_id = str(job.get("session_id") or "")
            if not session_id:
                continue
            processed.append(
                run_queued_consolidation(
                    scope_path,
                    session_id,
                    agent=str(job.get("agent") or "hook"),
                    scope=str(job.get("scope") or "project"),
                )
            )
    return {
        "ok": True,
        "processed": len(processed),
        "results": processed,
    }


def _main(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(prog="agent-memory-consolidate-worker")
        parser.add_argument("--cwd", type=str, default=None)
        parser.add_argument("--scope-dir", type=str, default=None)
        parser.add_argument("--session-id", type=str, default=None)
        parser.add_argument("--scope", choices=["project", "global"], default="project")
        args = parser.parse_args(argv)

        if args.scope_dir and args.session_id:
            result = run_queued_consolidation(
                Path(args.scope_dir),
                args.session_id,
                agent="hook-async",
                scope=args.scope,
            )
        else:
            result = process_consolidation_queue(cwd=args.cwd)
        print(json.dumps(result, indent=2, default=str))
        return 0
    except Exception as exc:
        try:
            from agent_memory.logging import capture_exception

            capture_exception(exc, operation="consolidate.worker")
        except Exception:
            pass
        raise


if __name__ == "__main__":
    sys.exit(_main())
