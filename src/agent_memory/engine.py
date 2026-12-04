"""High-level MemoryEngine facade coordinating global and project scopes."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import replace as dataclass_replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from agent_memory.category_index import category_namespace
from agent_memory.config import (
    DEFAULT_GITIGNORE,
    MemoryConfig,
    ensure_scope_layout,
    load_config,
    resolve_project_root,
)
from agent_memory.consolidate import (
    compute_record_heat,
    dispute_memory,
    drill_down_transcript,
    extract_atoms_fallback,
    get_extraction_prompt_and_schema,
    import_docs,
    import_transcripts,
    ingest_extracted_atoms,
    read_transcript,
    review_staging,
    run_gc,
)
from agent_memory.correction_surface import correct_memory
from agent_memory.disclosure import (
    DisclosureError,
    DisclosureTier,
    format_memory_record,
    slice_memory_content,
    validate_memory_id,
)
from agent_memory.embeddings import get_embedding_provider
from agent_memory.graph_surface import inspect_memory_graph
from agent_memory.grep_surface import MAX_RESULTS, grep_memories
from agent_memory.logging import record_analytics_event, trace_context
from agent_memory.models import (
    CandidateAtom,
    ConfidenceType,
    MemoryRecord,
    MemoryScope,
    MemorySource,
    MemoryStatus,
    MemoryType,
    SearchResult,
    TelemetryItem,
    TrustLevel,
    generate_memory_id,
)
from agent_memory.retrieval import (
    build_session_start_bundle,
    check_record_staleness,
    format_results_within_budget,
    hybrid_search,
)
from agent_memory.security import (
    apply_quarantine,
    has_current_payload_approval,
    has_current_scan,
    scan_record,
)
from agent_memory.skills import auto_evolve_skills_from_turns, create_skill, evolve_skill
from agent_memory.store import ScopeStore, tokenize_entities_and_terms
from agent_memory.ttl import validate_expires_at, validate_ttl_policy


class MemoryEngine:
    """Unified interface for project + global memory stores, retrieval, and lifecycle."""

    def __init__(
        self,
        cwd: Path | str | None = None,
        global_dir: Path | str | None = None,
        project_dir: Path | str | None = None,
        config: MemoryConfig | None = None,
    ) -> None:
        self.cwd = Path(cwd).resolve() if cwd else Path.cwd().resolve()
        self.config = config or load_config(
            cwd=self.cwd,
            global_dir=global_dir,
            project_dir=project_dir,
        )
        # Every store shares the configured provider so writes, rebuilds,
        # consolidation and queries agree on one effective embedding space.
        self.embedding_provider = get_embedding_provider(self.config.embedding)
        self.global_store = ScopeStore(
            self.config.global_dir,
            scope="global",
            is_project=False,
            embedding_provider=self.embedding_provider,
        )
        self.project_store: ScopeStore | None = None
        if self.config.project_dir is not None:
            self.project_store = ScopeStore(
                self.config.project_dir,
                scope="project",
                is_project=True,
                embedding_provider=self.embedding_provider,
            )

    def active_stores(self, scope: MemoryScope | Literal["all"] | None = None) -> list[ScopeStore]:
        if scope == "global":
            return [self.global_store]
        if scope == "project":
            return [self.project_store] if self.project_store else [self.global_store]
        stores: list[ScopeStore] = []
        if self.project_store is not None:
            stores.append(self.project_store)
        stores.append(self.global_store)
        return stores

    def target_store(self, scope: MemoryScope = "project") -> ScopeStore:
        if scope == "global" or self.project_store is None:
            return self.global_store
        return self.project_store

    def sync(self, rebuild: bool = False) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        if self.project_store is not None:
            out["project"] = self.project_store.sync(rebuild=rebuild)
        out["global"] = self.global_store.sync(rebuild=rebuild)
        return out

    def remote_sync(
        self,
        scope: MemoryScope = "global",
        remote: str = "origin",
        branch: str | None = None,
        remote_url: str | None = None,
        init: bool = False,
        pull: bool = True,
        push: bool = True,
        message: str | None = None,
    ) -> dict[str, Any]:
        """Synchronize canonical Markdown memories across machines via Git and rebuild SQLite."""
        store = self.target_store(scope)
        scope_dir = store.scope_dir

        def _git(
            *args: str, cwd: Path = scope_dir, env: dict[str, str] | None = None
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "-C", str(cwd), *args],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
                env=env,
            )

        top_proc = _git("rev-parse", "--show-toplevel")
        if top_proc.returncode != 0:
            if not init:
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "not_a_git_repo",
                }
            init_proc = _git("init", "-b", branch or "main")
            if init_proc.returncode != 0:
                init_proc = _git("init")
            if init_proc.returncode != 0:
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "git_init_failed",
                    "detail": init_proc.stderr.strip(),
                }
            initialized = True
            top_proc = _git("rev-parse", "--show-toplevel")
            if top_proc.returncode != 0:
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "not_a_git_repo",
                }
        else:
            initialized = False
        repo_root = Path(top_proc.stdout.strip()).resolve()

        gitignore = scope_dir / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(DEFAULT_GITIGNORE, encoding="utf-8")

        if remote_url:
            has_rem = _git("remote", "get-url", "--", remote, cwd=repo_root).returncode == 0
            rem_cmd = ("remote", "set-url" if has_rem else "add", remote, remote_url)
            rem_proc = _git(*rem_cmd, cwd=repo_root)
            if rem_proc.returncode != 0:
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "remote_config_failed",
                    "detail": rem_proc.stderr.strip(),
                }

        has_remote = _git("remote", "get-url", "--", remote, cwd=repo_root).returncode == 0
        branch_name = branch
        if not branch_name:
            sym_proc = _git("symbolic-ref", "--short", "HEAD", cwd=repo_root)
            branch_name = (
                sym_proc.stdout.strip()
                if sym_proc.returncode == 0 and sym_proc.stdout.strip()
                else "main"
            )

        has_head = _git("rev-parse", "--verify", "HEAD", cwd=repo_root).returncode == 0
        stage_paths = [
            str(p)
            for p in (scope_dir / "memories", scope_dir / "config.yaml", scope_dir / ".gitignore")
            if p.exists()
        ]

        def _git_error(error: str, detail: str) -> dict[str, Any]:
            return {
                "ok": False,
                "scope": store.scope,
                "scope_dir": str(scope_dir),
                "error": error,
                "detail": detail.strip(),
            }

        def _first_checkout(target_branch: str) -> dict[str, Any] | None:
            index_proc = _git("rev-parse", "--git-path", "index", cwd=repo_root)
            if index_proc.returncode != 0:
                return _git_error("pull_failed", index_proc.stderr)
            index_path = repo_root / index_proc.stdout.rstrip("\n")
            index_lock = index_path.with_name(index_path.name + ".lock")
            try:
                index_lock.touch(exist_ok=False)
            except OSError as exc:
                return _git_error("stage_failed", str(exc))
            try:
                with TemporaryDirectory(dir=index_path.parent) as temp_dir:
                    temp_index = Path(temp_dir) / "index"
                    if index_path.exists():
                        shutil.copyfile(index_path, temp_index)
                    env = {**os.environ, "GIT_INDEX_FILE": str(temp_index)}

                    def _first_git(*args: str) -> subprocess.CompletedProcess[str]:
                        return _git(*args, cwd=repo_root, env=env)

                    if stage_paths:
                        unstaged = _first_git("diff", "--name-only", "--", *stage_paths)
                        if unstaged.returncode != 0 or unstaged.stdout:
                            return _git_error(
                                "pull_conflict",
                                unstaged.stderr
                                or f"Local files differ from their staged versions:\n{unstaged.stdout.strip()}",
                            )
                        add_proc = _first_git("add", "--", *stage_paths)
                        if add_proc.returncode != 0:
                            return _git_error("stage_failed", add_proc.stderr)

                    defaults = ensure_scope_layout(Path(temp_dir) / "defaults", is_project=True)
                    pristine = []
                    for rel_path in ("memories/core.md", "config.yaml", ".gitignore"):
                        path = scope_dir / rel_path
                        if (
                            path.is_file()
                            and not path.is_symlink()
                            and not path.stat().st_mode & 0o111
                            and path.read_bytes() == (defaults / rel_path).read_bytes()
                        ):
                            repo_path = path.relative_to(repo_root).as_posix()
                            entry = _first_git("ls-tree", "FETCH_HEAD", "--", repo_path)
                            if entry.stdout.startswith("100644 blob "):
                                pristine.append(repo_path)

                    if pristine:
                        # Accept remote versions of generated placeholders in the index,
                        # but update the files only after checkout has checked for conflicts.
                        restore_proc = _first_git(
                            "restore", "--source=FETCH_HEAD", "--staged", "--", *pristine
                        )
                        if restore_proc.returncode != 0:
                            return _git_error("pull_failed", restore_proc.stderr)

                    co_proc = _first_git(
                        "checkout",
                        "--no-overwrite-ignore",
                        "-b",
                        target_branch,
                        "FETCH_HEAD",
                    )
                    checkout_failed = co_proc.returncode != 0
                    if (
                        checkout_failed
                        and _first_git("rev-parse", "--verify", "--quiet", "HEAD").returncode != 0
                    ):
                        return _git_error("pull_conflict", co_proc.stderr)
                    # A post-checkout hook can fail after Git has moved HEAD.
                    # Finish installing the matching index before surfacing that error.
                    if pristine:
                        restore_proc = _first_git("restore", "--worktree", "--", *pristine)
                        if restore_proc.returncode != 0:
                            return _git_error("pull_failed", restore_proc.stderr)
                    ignored = _first_git(
                        "ls-files",
                        "--cached",
                        "--ignored",
                        "--exclude-standard",
                        "-z",
                        "--",
                        *stage_paths,
                    )
                    if ignored.returncode != 0:
                        return _git_error("stage_failed", ignored.stderr)
                    if ignored.stdout:
                        additions = _first_git(
                            "diff",
                            "--cached",
                            "--name-only",
                            "--diff-filter=A",
                            "-z",
                            "--",
                            *stage_paths,
                        )
                        excluded = sorted(
                            set(ignored.stdout.rstrip("\0").split("\0"))
                            & set(additions.stdout.rstrip("\0").split("\0"))
                        )
                        unstaged_ignored = (
                            _first_git(
                                "--literal-pathspecs",
                                "restore",
                                "--staged",
                                "--",
                                *excluded,
                            )
                            if additions.returncode == 0 and excluded
                            else additions
                        )
                        if unstaged_ignored.returncode != 0:
                            return _git_error("stage_failed", unstaged_ignored.stderr)
                    temp_index.replace(index_path)
                    if checkout_failed:
                        return _git_error("pull_failed", co_proc.stderr)
            finally:
                index_lock.unlink()
            return None

        pulled = False
        if pull and has_remote and not has_head:
            ls_proc = _git("ls-remote", "--heads", "--", remote, branch_name, cwd=repo_root)
            if ls_proc.returncode != 0:
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "pull_failed",
                    "detail": ls_proc.stderr.strip(),
                }
            if ls_proc.stdout.strip():
                fetch_proc = _git("fetch", "--", remote, branch_name, cwd=repo_root)
                if fetch_proc.returncode != 0:
                    return {
                        "ok": False,
                        "scope": store.scope,
                        "scope_dir": str(scope_dir),
                        "error": "pull_failed",
                        "detail": fetch_proc.stderr.strip(),
                    }
                checkout_error = _first_checkout(branch_name)
                if checkout_error is not None:
                    return checkout_error
                has_head = True
                pulled = True
        elif pull and has_remote:
            # A non-initial pull rebases onto the remote; tracked local changes
            # would be stashed or conflict, so refuse before touching anything.
            status_proc = _git("status", "--porcelain", "--untracked-files=no", cwd=repo_root)
            if status_proc.returncode != 0:
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "pull_failed",
                    "detail": status_proc.stderr.strip(),
                }
            if status_proc.stdout.strip():
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "dirty_worktree",
                    "detail": "Commit or stash tracked changes before remote sync.",
                    "changes": status_proc.stdout.splitlines(),
                }

        if stage_paths and not pulled:
            add_proc = _git("add", "--", *stage_paths, cwd=repo_root)
            if add_proc.returncode != 0:
                return _git_error("stage_failed", add_proc.stderr)

        committed = False
        if stage_paths:
            diff_proc = _git("diff", "--cached", "--quiet", "--", *stage_paths, cwd=repo_root)
            if diff_proc.returncode == 1:
                commit_msg = message or f"chore(memory): sync {store.scope} memories"
                commit_proc = _git("commit", "-m", commit_msg, "--", *stage_paths, cwd=repo_root)
                if commit_proc.returncode != 0:
                    return {
                        "ok": False,
                        "scope": store.scope,
                        "scope_dir": str(scope_dir),
                        "error": "commit_failed",
                        "detail": commit_proc.stderr.strip(),
                    }
                committed = True
                has_head = True

        if pull and has_remote and not pulled:
            ls_proc = _git("ls-remote", "--heads", "--", remote, branch_name, cwd=repo_root)
            if ls_proc.returncode != 0:
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "pull_failed",
                    "detail": ls_proc.stderr.strip(),
                }
            if ls_proc.stdout.strip():
                pull_proc = _git("pull", "--rebase", "--", remote, branch_name, cwd=repo_root)
                if pull_proc.returncode != 0:
                    _git("rebase", "--abort", cwd=repo_root)
                    return {
                        "ok": False,
                        "scope": store.scope,
                        "scope_dir": str(scope_dir),
                        "error": "pull_conflict",
                        "detail": (pull_proc.stderr or pull_proc.stdout).strip(),
                    }
                pulled = True

        sync_stats = store.sync(rebuild=True)

        pushed = False
        if push and has_remote and has_head:
            push_proc = _git("push", "-u", "--", remote, f"HEAD:{branch_name}", cwd=repo_root)
            if push_proc.returncode != 0:
                return {
                    "ok": False,
                    "scope": store.scope,
                    "scope_dir": str(scope_dir),
                    "error": "push_failed",
                    "detail": push_proc.stderr.strip(),
                    "sync": sync_stats,
                }
            pushed = True

        return {
            "ok": True,
            "scope": store.scope,
            "scope_dir": str(scope_dir),
            "repo_root": str(repo_root),
            "remote": remote if has_remote else None,
            "branch": branch_name,
            "initialized": initialized,
            "committed": committed,
            "pulled": pulled,
            "pushed": pushed,
            "sync": sync_stats,
        }

    def search(
        self,
        query: str,
        type_filter: str | None = None,
        scope: MemoryScope | Literal["all"] | None = None,
        limit: int = 10,
        as_of: str | None = None,
        include_archived: bool = False,
        filters: Any = None,
        category: str | None = None,
    ) -> list[SearchResult]:
        with trace_context("engine.search", query_len=len(query), scope=scope or "all"):
            record_analytics_event("memory.search", {"scope": scope or "all", "type": type_filter})
            stores = self.active_stores(scope=scope)
            return hybrid_search(
                query=query,
                stores=stores,
                config=self.config.retrieval,
                embedding_provider=self.embedding_provider,
                type_filter=type_filter,
                limit=limit,
                as_of=as_of,
                include_archived=include_archived,
                filters=filters,
                category=category,
            )

    def search_formatted(
        self,
        query: str,
        type_filter: str | None = None,
        scope: MemoryScope | Literal["all"] | None = None,
        limit: int = 10,
        max_tokens: int | None = None,
        as_of: str | None = None,
        include_archived: bool = False,
        tier: DisclosureTier | None = None,
        filters: Any = None,
        category: str | None = None,
    ) -> str:
        results = self.search(
            query=query,
            type_filter=type_filter,
            scope=scope,
            limit=limit,
            as_of=as_of,
            include_archived=include_archived,
            filters=filters,
            category=category,
        )
        budget = max_tokens or self.config.retrieval.auto_recall_budget_tokens
        return format_results_within_budget(
            results=results,
            max_tokens=budget,
            project_name=self.config.project_name,
            tier=tier,
        )

    def graph(
        self,
        memory_id: str | None = None,
        *,
        scope: Literal["project", "global", "all"] = "all",
        direction: Literal["in", "out", "both"] = "both",
        record_recommendations: bool = False,
    ) -> dict[str, Any]:
        """Inspect derived memory-link edges or record owner-only recommendations.

        Without ``record_recommendations`` this is read-only with respect to
        canonical Markdown: it reconciles the derived index, then reports
        scoped direction, relation, origin, automatic score/backend identity
        and dangling authored targets. The explicit flag appends at most three
        redacted neighbor recommendations to the inspected record's own
        ``evolution`` history and never edits a neighbor file.
        """
        return inspect_memory_graph(
            self,
            memory_id,
            scope=scope,
            direction=direction,
            record_recommendations=record_recommendations,
        )

    def categories(
        self,
        prefix: str | None = None,
        *,
        scope: Literal["project", "global", "all"] = "all",
    ) -> dict[str, Any]:
        """List the derived category namespace, optionally scoped to a subtree.

        Reports each node's path, depth, how many records are filed directly at
        it and how many are anywhere inside it. Read-only: it reconciles the
        derived index and never touches canonical Markdown. An explicit project
        scope that does not exist is an error rather than a global fallback.
        """
        result: dict[str, Any] = {"ok": True, "scopes": []}
        for store in self.active_stores(scope=scope):
            nodes = category_namespace(store, prefix)
            result["scopes"].append({"scope": store.scope, "nodes": nodes, "count": len(nodes)})
        if not result["scopes"]:
            return {"ok": False, "error": "scope_unavailable"}
        result["total"] = sum(int(item["count"]) for item in result["scopes"])
        return result

    def grep(
        self,
        pattern: str,
        *,
        scope: Literal["project", "global", "all"] = "all",
        regex: bool = False,
        ignore_case: bool = False,
        limit: int = MAX_RESULTS,
        context: int = 0,
    ) -> dict[str, Any]:
        """Search canonical memory Markdown for a literal (or regex) pattern.

        Reads the files on disk rather than the derived index, so it works on a
        scope that was never synced and can never be stale. Matched lines are
        redacted before they are returned.
        """
        if not pattern:
            return {"ok": False, "error": "empty_pattern"}
        if scope == "all":
            scope_dirs = [store.scope_dir for store in self.active_stores(scope="all")]
        else:
            store = self.target_store(scope)
            if store is None:
                return {"ok": False, "error": "scope_unavailable", "scope": scope}
            scope_dirs = [store.scope_dir]

        merged: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        truncated = False
        for scope_dir in scope_dirs:
            try:
                report = grep_memories(
                    scope_dir,
                    pattern,
                    regex=regex,
                    ignore_case=ignore_case,
                    limit=limit,
                    context=context,
                )
            except ValueError as exc:
                return {"ok": False, "error": "invalid_pattern", "detail": str(exc)}
            merged.extend(report["matches"])
            skipped.extend(report["skipped"])
            truncated = truncated or bool(report["truncated"])
        merged.sort(key=lambda item: (str(item["memory_id"]), int(item["line"])))
        return {
            "ok": True,
            "pattern": pattern,
            "regex": bool(regex),
            "ignore_case": bool(ignore_case),
            "matches": merged[:limit],
            "truncated": truncated,
            "skipped": sorted(skipped, key=lambda item: item["path"]),
        }

    def recall(
        self,
        entity: str,
        limit: int = 20,
        tier: DisclosureTier | None = None,
        scope: MemoryScope | Literal["all"] | None = None,
    ) -> dict[str, Any]:
        records: list[MemoryRecord] = []
        related: list[str] = []
        seen_ids: set[str] = set()
        for store in self.active_stores(scope=scope):
            store.sync()
            for rec in store.recall_by_entity(entity, limit=limit):
                if rec.id not in seen_ids:
                    seen_ids.add(rec.id)
                    records.append(rec)
            for rel in store.get_related_entities([entity], limit=10):
                if rel not in related and rel != entity:
                    related.append(rel)
        repo_root = resolve_project_root(self.cwd) or self.cwd
        stale_warnings: list[dict[str, Any]] = []
        formatted_blocks: list[str] = []
        for r in records[:limit]:
            if tier is None:
                line = r.format_for_injection(self.config.project_name)
            else:
                line = format_memory_record(r, tier, project_name=self.config.project_name)
            info = check_record_staleness(r, repo_root)
            if info["stale"]:
                stale_warnings.append(
                    {
                        "id": r.id,
                        "summary": r.summary,
                        "missing_paths": info["missing_paths"],
                        "modified_paths": info["modified_paths"],
                        "reason": info["reason"],
                    }
                )
                line = f"{line} [STALE FILE WARNING: {info['reason']}]"
            formatted_blocks.append(line)
        return {
            "entity": entity,
            "related_entities": related[:10],
            "records": records[:limit],
            "stale_warnings": stale_warnings,
            "formatted": "\n\n".join(formatted_blocks),
        }

    def add(
        self,
        content: str,
        type: MemoryType = "semantic",
        scope: MemoryScope = "project",
        confidence: ConfidenceType = "user-stated",
        entities: list[str] | None = None,
        categories: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        expires_at: str | None = None,
        ttl_policy: str | None = None,
        session_id: str = "manual",
        agent: str = "cli",
        turn: int = 0,
        trigger: dict[str, Any] | None = None,
        trust: TrustLevel = "user",
    ) -> MemoryRecord:
        """Explicitly add a memory record.

        ``trust`` records the caller's provenance claim (``user`` for direct
        CLI/MCP input, ``verified_agent`` when an agent explicitly submits its
        own verified output). Trust is independent of confidence and is never
        an authentication proof. The complete payload is scanned before the
        write; scanner-positive content is staged with findings and returned
        with ``status="staged"`` instead of being indexed as active.
        """
        ttl_policy = validate_ttl_policy(ttl_policy)
        expires_at = validate_expires_at(expires_at)
        store = self.target_store(scope)
        lines = [ln for ln in content.strip().splitlines() if ln.strip()]
        summary = lines[0].lstrip("#").strip() if lines else content.strip()
        body = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""

        auto_entities, _ = tokenize_entities_and_terms(content)
        merged_entities = list(dict.fromkeys([*(entities or []), *auto_entities]))

        if type == "procedural":
            try:
                return create_skill(
                    store=store,
                    name=summary,
                    steps_markdown=content,
                    trigger=trigger or {},
                    confidence=confidence,
                    verified=(confidence in ("user-stated", "verified")),
                    agent=agent,
                    session_id=session_id,
                    trust=trust,
                )
            except TypeError:
                return create_skill(
                    store=store,
                    name=summary,
                    steps_markdown=content,
                    trigger=trigger or {},
                    confidence=confidence,
                    verified=(confidence in ("user-stated", "verified")),
                )

        status: MemoryStatus = (
            "verified" if confidence in ("user-stated", "verified") else "provisional"
        )
        extra_prov: list[dict[str, Any]] = []
        if store.scope == "project":
            repo_root = store.scope_dir.parent
            for ent in merged_entities:
                ent_str = str(ent).strip()
                if ent_str.lower().startswith("path:"):
                    rel_val = ent_str[5:].strip()
                    if rel_val and not Path(rel_val).is_absolute():
                        target_file = repo_root / rel_val
                        if target_file.is_file():
                            try:
                                digest = hashlib.sha256(target_file.read_bytes()).hexdigest()
                                extra_prov.append({"imported_from": rel_val, "file_sha256": digest})
                            except OSError:
                                pass
        rec = MemoryRecord(
            id=generate_memory_id(),
            type=type,
            summary=summary,
            body=body,
            level="L1",
            status=status,
            scope=store.scope,
            entities=merged_entities,
            categories=list(dict.fromkeys(categories or [])),
            metadata=dict(metadata or {}),
            expires_at=expires_at,
            ttl_policy=ttl_policy,
            source=MemorySource(
                agent=agent,
                session_id=session_id,
                turn=turn,
                confidence=confidence,
                trust=trust,
            ),
            extra_provenance=extra_prov,
            trigger=trigger,
        )
        findings = scan_record(rec)
        if findings:
            apply_quarantine(rec, findings)
        record_analytics_event("memory.add", {"type": type, "scope": store.scope})
        saved = store.upsert_record(rec)
        return saved if isinstance(saved, MemoryRecord) else rec

    def correct(
        self,
        target: str,
        content: str | None = None,
        *,
        mode: Literal["amend", "supersede"] = "amend",
        scope: MemoryScope | None = None,
        summary: str | None = None,
        body: str | None = None,
        entities: list[str] | None = None,
        categories: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        reason: str = "",
        actor: str = "user",
        session_id: str = "manual",
        agent: str = "cli",
        trust: TrustLevel = "user",
    ) -> dict[str, Any]:
        """Correct an existing memory through the shared correction surface.

        ``target`` is either an exact memory ID or a query that matches exactly
        one eligible record; ambiguous queries and cross-scope ID collisions
        fail without mutation. ``amend`` keeps the ID and appends a canonical
        revision; ``supersede`` creates a new ID and retires the predecessor
        only when the replacement is accepted. ``content`` uses the same
        first-line-summary convention as :meth:`add`; alternatively pass
        ``summary``/``body``. When ``entities`` is omitted the target's
        entities are preserved. Provenance trust is never upgraded.
        """
        return correct_memory(
            self,
            target,
            mode=mode,
            scope=scope,
            content=content,
            summary=summary,
            body=body,
            entities=entities,
            categories=categories,
            metadata=metadata,
            reason=reason,
            actor=actor,
            session_id=session_id,
            agent=agent,
            trust=trust,
        )

    def search_replace(
        self,
        target: str,
        search_pattern: str,
        replace_text: str,
        *,
        scope: MemoryScope | None = None,
        reason: str = "",
        actor: str = "user",
        session_id: str = "manual",
        agent: str = "mcp",
        trust: TrustLevel = "user",
    ) -> dict[str, Any]:
        from agent_memory.correction_surface import resolve_correction_target

        # Resolution is delegated to the shared correction surface so an exact
        # ID that exists in both scopes fails as ambiguous instead of silently
        # picking the first scope, and so an explicit scope is honored.
        store, record, resolution_error = resolve_correction_target(self, target, scope)
        if resolution_error is not None or store is None or record is None:
            return resolution_error or {"ok": False, "error": "not_found", "target": target}
        new_body = (record.body or "").replace(search_pattern, replace_text)
        if new_body == (record.body or ""):
            return {"ok": False, "error": "pattern_not_found", "target": target}
        return self.correct(
            target=record.id,
            body=new_body,
            scope=scope,
            reason=reason or f"search_replace:{search_pattern!r}",
            actor=actor,
            session_id=session_id,
            agent=agent,
            trust=trust,
        )

    def forget(self, memory_id: str) -> bool:
        for store in self.active_stores():
            if store.delete_record(memory_id):
                return True
        return False

    def promote(
        self,
        memory_id: str,
        to_scope: MemoryScope = "global",
        copy: bool = False,
    ) -> dict[str, Any]:
        """Move a record into the other scope (copy it instead when ``copy`` is True).

        Project memories that turn out to be general preferences belong in the
        global scope; the target store recomputes the canonical markdown path.
        Returns ``{"ok": False, "error": ...}`` on ``not_found``,
        ``already_in_scope``, or ``id_exists_in_target``.
        """
        source_store: ScopeStore | None = None
        record: MemoryRecord | None = None
        for store in self.active_stores():
            candidate = store.get_record(memory_id)
            if candidate is not None:
                source_store, record = store, candidate
                break
        if source_store is None or record is None:
            return {"ok": False, "error": "not_found", "id": memory_id}
        if source_store.scope == to_scope:
            return {
                "ok": False,
                "error": "already_in_scope",
                "id": memory_id,
                "scope": to_scope,
            }
        target = self.target_store(to_scope)
        if target.get_record(memory_id) is not None:
            return {"ok": False, "error": "id_exists_in_target", "id": memory_id}

        promoted = dataclass_replace(record, scope=target.scope, rel_path=None)
        # An already-reviewed (or already-quarantined) payload keeps its
        # payload-bound review state across a scope transfer. Fresh content
        # is scanned before it can become active in the target scope.
        approved = has_current_payload_approval(record) or (
            record.status != "staged" and has_current_scan(record)
        )
        findings = [] if approved else scan_record(promoted)
        if findings:
            # Never move suspicious content into the target as active memory,
            # and never remove the source record: the reviewable copy is
            # staged in the target and the original stays untouched.
            apply_quarantine(promoted, findings)
            staged = target.upsert_record(promoted)
            record_analytics_event(
                "memory.promote", {"from": source_store.scope, "to": target.scope, "copy": True}
            )
            return {
                "ok": False,
                "error": "quarantined",
                "id": staged.id,
                "from_scope": source_store.scope,
                "to_scope": target.scope,
                "rel_path": staged.rel_path,
                "status": staged.status,
                "quarantined": True,
                "source_preserved": True,
                "security_findings": [dict(item) for item in staged.security_findings],
            }
        saved = target.upsert_record(promoted)
        if not copy:
            source_store.delete_record(memory_id)
        record_analytics_event(
            "memory.promote", {"from": source_store.scope, "to": target.scope, "copy": copy}
        )
        return {
            "ok": True,
            "id": saved.id,
            "from_scope": source_store.scope,
            "to_scope": target.scope,
            "rel_path": saved.rel_path,
            "copied": copy,
        }

    def dispute(
        self, memory_id: str, reason: str, session_id: str = "manual"
    ) -> MemoryRecord | None:
        for store in self.active_stores():
            rec = store.get_record(memory_id)
            if rec is not None:
                return dispute_memory(
                    store, memory_id=memory_id, reason=reason, session_id=session_id
                )
        return None

    def consolidate(
        self,
        session_id: str = "default",
        atoms: Sequence[CandidateAtom | dict[str, Any]] | None = None,
        telemetry: Sequence[TelemetryItem | dict[str, Any]] | None = None,
        open_loops: list[str] | None = None,
        scope: MemoryScope = "project",
        agent: str = "unknown",
        run_fallback_extractor: bool = False,
    ) -> dict[str, Any]:
        store = self.target_store(scope)
        turns = read_transcript(store.scope_dir, session_id)
        working = store.load_working_state(session_id)
        injected_ids = working.injected_memory_ids if working else []

        if atoms is None and not run_fallback_extractor:
            return get_extraction_prompt_and_schema(turns, injected_ids=injected_ids)

        if atoms is None and run_fallback_extractor:
            extracted = extract_atoms_fallback(turns, config=self.config.extractor)
            atoms = extracted.get("atoms", [])
            if open_loops is None:
                open_loops = extracted.get("open_loops", [])
            if telemetry is None:
                telemetry = extracted.get("telemetry", [])

        result = ingest_extracted_atoms(
            store=store,
            session_id=session_id,
            atoms=atoms or [],
            open_loops=open_loops,
            telemetry=telemetry,
            config=self.config.retrieval,
            embedding_provider=self.embedding_provider,
            agent=agent,
            injected_ids=injected_ids,
        )
        evolved = (
            auto_evolve_skills_from_turns(store, turns, session_id=session_id) if turns else []
        )
        result["evolved_skills"] = [r.id for r in evolved]
        return result

    def review(
        self,
        action: Literal["list", "approve", "reject"] = "list",
        memory_id: str | None = None,
        promote_to_core: bool = False,
        scope: MemoryScope | None = None,
    ) -> dict[str, Any]:
        if scope is not None:
            return review_staging(
                self.target_store(scope),
                action=action,
                memory_id=memory_id,
                promote_to_core=promote_to_core,
            )
        if action == "list":
            items: list[dict[str, Any]] = []
            for store in self.active_stores():
                res = review_staging(store, action="list")
                items.extend(res.get("items", []))
            return {"action": "list", "count": len(items), "items": items}
        for store in self.active_stores():
            if memory_id and store.get_record(memory_id) is not None:
                return review_staging(
                    store,
                    action=action,
                    memory_id=memory_id,
                    promote_to_core=promote_to_core,
                )
        return review_staging(
            self.target_store("project"),
            action=action,
            memory_id=memory_id,
            promote_to_core=promote_to_core,
        )

    def session_start(
        self,
        touched_files: list[str] | None = None,
        task_hint: str | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        budget = max_tokens or self.config.retrieval.proactive_budget_tokens
        return build_session_start_bundle(
            project_store=self.project_store,
            global_store=self.global_store,
            touched_files=touched_files,
            task_hint=task_hint,
            max_tokens=budget,
        )

    def drill_down(
        self,
        memory_id: str,
        context_turns: int = 2,
        scope: MemoryScope | Literal["all"] | None = None,
    ) -> dict[str, Any] | None:
        for store in self.active_stores(scope=scope):
            dd = drill_down_transcript(store, memory_id, context_turns=context_turns)
            if dd is not None:
                return dd
        return None

    def slice_memory(
        self,
        memory_id: str,
        start_line: int | None = None,
        end_line: int | None = None,
        scope: MemoryScope | Literal["all"] | None = None,
    ) -> dict[str, Any]:
        """Slice canonical memory content (not transcript/frontmatter) for one ID.

        Resolution is exact-ID only inside the selected scope(s); IDs are never
        interpreted as paths. ``scope="project"`` with no project scope errors
        instead of falling back to global. The returned envelope carries the
        ID, scope, version, total line count and the 1-based inclusive range.
        """
        try:
            validate_memory_id(memory_id)
        except DisclosureError as exc:
            return {"ok": False, "error": exc.code, "id": memory_id}
        if scope == "project" and self.project_store is None:
            return {
                "ok": False,
                "error": "project_scope_unavailable",
                "id": memory_id,
                "scope": "project",
            }
        matches: list[MemoryRecord] = []
        for store in self.active_stores(scope=scope):
            store.sync()
            record = store.get_record(memory_id)
            if record is not None:
                matches.append(record)
        if not matches:
            return {"ok": False, "error": "not_found", "id": memory_id}
        if len({record.scope for record in matches}) > 1:
            return {
                "ok": False,
                "error": "ambiguous_scope",
                "id": memory_id,
                "scopes": sorted({record.scope for record in matches}),
            }
        try:
            return slice_memory_content(matches[0], start_line=start_line, end_line=end_line)
        except DisclosureError as exc:
            return {
                "ok": False,
                "error": exc.code,
                "id": memory_id,
                "detail": exc.detail,
            }

    def explain(self, memory_id: str) -> dict[str, Any] | None:
        for store in self.active_stores():
            rec = store.get_record(memory_id)
            if rec is not None:
                transcript_line: dict[str, Any] | None = None
                try:
                    turns = read_transcript(store.scope_dir, rec.source.session_id)
                except ValueError:
                    # Redacted or malformed legacy provenance is not a path.
                    turns = []
                for t in turns:
                    if int(t.get("turn", -1)) == rec.source.turn:
                        transcript_line = t
                        break
                chain: list[str] = []
                cur = rec.supersedes
                visited: set[str] = set()
                while cur and cur not in visited:
                    visited.add(cur)
                    chain.append(cur)
                    prev = store.get_record(cur)
                    cur = prev.supersedes if prev else None
                return {
                    "id": rec.id,
                    "summary": rec.summary,
                    "type": rec.type,
                    "level": rec.level,
                    "status": rec.status,
                    "scope": rec.scope,
                    "rel_path": rec.rel_path,
                    "file_path": str(store.scope_dir / rec.rel_path) if rec.rel_path else None,
                    "source": rec.source.to_dict(),
                    "extra_provenance": rec.extra_provenance,
                    "security_findings": [dict(item) for item in (rec.security_findings or [])],
                    "security_scan": rec.security_scan,
                    "quarantined": rec.is_quarantined,
                    "supersedes_chain": chain,
                    "superseded_by": rec.superseded_by,
                    "recall_count": rec.recall_count,
                    "ignored_count": rec.ignored_count,
                    "transcript_turn": transcript_line,
                    "heat": round(compute_record_heat(rec), 4),
                    "staleness": check_record_staleness(
                        rec, resolve_project_root(self.cwd) or self.cwd
                    ),
                    "drill_down": drill_down_transcript(store, memory_id, context_turns=2),
                }
        return None

    def evolve_skill(
        self,
        skill_id_or_name: str,
        pitfall_note: str | None = None,
        updated_steps: str | None = None,
        trigger_updates: dict[str, Any] | None = None,
        auto_approve: bool = False,
        scope: MemoryScope = "project",
        session_id: str = "cli",
        trust: TrustLevel = "user",
    ) -> MemoryRecord | None:
        return evolve_skill(
            self.target_store(scope),
            skill_id_or_name=skill_id_or_name,
            pitfall_note=pitfall_note,
            updated_steps=updated_steps,
            trigger_updates=trigger_updates,
            session_id=session_id,
            auto_approve=auto_approve,
            trust=trust,
        )

    def import_session_transcripts(
        self,
        source_paths: Sequence[Path | str] | None = None,
        max_sessions: int = 20,
        scope: MemoryScope = "project",
    ) -> dict[str, Any]:
        return import_transcripts(
            self.target_store(scope),
            source_paths=source_paths,
            max_sessions=max_sessions,
            embedding_provider=self.embedding_provider,
        )

    def gc(self, archive_days: int | None = None) -> dict[str, Any]:
        days = archive_days or self.config.retrieval.episodic_archive_days
        out: dict[str, Any] = {}
        if self.project_store is not None:
            out["project"] = run_gc(self.project_store, archive_days=days)
        out["global"] = run_gc(self.global_store, archive_days=days)
        return out

    def import_project_docs(self, repo_root: Path | None = None) -> list[MemoryRecord]:
        root = repo_root or resolve_project_root(self.cwd) or self.cwd
        store = self.target_store("project")
        return import_docs(store, root)
