"""High-level MemoryEngine facade coordinating global and project scopes."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from agent_memory.config import MemoryConfig, load_config, resolve_project_root
from agent_memory.consolidate import (
    dispute_memory,
    extract_atoms_fallback,
    get_extraction_prompt_and_schema,
    import_docs,
    ingest_extracted_atoms,
    read_transcript,
    review_staging,
    run_gc,
)
from agent_memory.embeddings import get_embedding_provider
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
    generate_memory_id,
)
from agent_memory.retrieval import (
    build_session_start_bundle,
    format_results_within_budget,
    hybrid_search,
)
from agent_memory.skills import create_skill
from agent_memory.store import ScopeStore, tokenize_entities_and_terms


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
        self.global_store = ScopeStore(self.config.global_dir, scope="global", is_project=False)
        self.project_store: ScopeStore | None = None
        if self.config.project_dir is not None:
            self.project_store = ScopeStore(
                self.config.project_dir, scope="project", is_project=True
            )
        self.embedding_provider = get_embedding_provider(self.config.embedding)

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

    def sync(self, rebuild: bool = False) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        if self.project_store is not None:
            out["project"] = self.project_store.sync(rebuild=rebuild)
        out["global"] = self.global_store.sync(rebuild=rebuild)
        return out

    def search(
        self,
        query: str,
        type_filter: str | None = None,
        scope: MemoryScope | Literal["all"] | None = None,
        limit: int = 10,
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
            )

    def search_formatted(
        self,
        query: str,
        type_filter: str | None = None,
        scope: MemoryScope | Literal["all"] | None = None,
        limit: int = 10,
        max_tokens: int | None = None,
    ) -> str:
        results = self.search(query=query, type_filter=type_filter, scope=scope, limit=limit)
        budget = max_tokens or self.config.retrieval.auto_recall_budget_tokens
        return format_results_within_budget(
            results=results,
            max_tokens=budget,
            project_name=self.config.project_name,
        )

    def recall(self, entity: str, limit: int = 20) -> dict[str, Any]:
        records: list[MemoryRecord] = []
        related: list[str] = []
        seen_ids: set[str] = set()
        for store in self.active_stores():
            store.sync()
            for rec in store.recall_by_entity(entity, limit=limit):
                if rec.id not in seen_ids:
                    seen_ids.add(rec.id)
                    records.append(rec)
            for rel in store.get_related_entities([entity], limit=10):
                if rel not in related and rel != entity:
                    related.append(rel)
        return {
            "entity": entity,
            "related_entities": related[:10],
            "records": records[:limit],
            "formatted": "\n\n".join(
                r.format_for_injection(self.config.project_name) for r in records[:limit]
            ),
        }

    def add(
        self,
        content: str,
        type: MemoryType = "semantic",
        scope: MemoryScope = "project",
        confidence: ConfidenceType = "user-stated",
        entities: list[str] | None = None,
        session_id: str = "manual",
        agent: str = "cli",
        turn: int = 0,
        trigger: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        store = self.target_store(scope)
        lines = [ln for ln in content.strip().splitlines() if ln.strip()]
        summary = lines[0].lstrip("#").strip() if lines else content.strip()
        body = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""

        auto_entities, _ = tokenize_entities_and_terms(content)
        merged_entities = list(dict.fromkeys([*(entities or []), *auto_entities]))

        if type == "procedural":
            slug = summary.lower().replace(" ", "-")[:40]
            # Pass provenance through to the skill-capture path. Its signature
            # is being extended by the lifecycle worker; fall back to the
            # provenance-free call (raised as TypeError at the call boundary,
            # before any side effects) if the new parameters have not landed.
            try:
                return create_skill(
                    store=store,
                    name=slug,
                    steps_markdown=content,
                    trigger=trigger or {},
                    confidence=confidence,
                    verified=(confidence in ("user-stated", "verified")),
                    agent=agent,
                    session_id=session_id,
                )
            except TypeError:
                return create_skill(
                    store=store,
                    name=slug,
                    steps_markdown=content,
                    trigger=trigger or {},
                    confidence=confidence,
                    verified=(confidence in ("user-stated", "verified")),
                )

        status: MemoryStatus = (
            "verified" if confidence in ("user-stated", "verified") else "provisional"
        )
        rec = MemoryRecord(
            id=generate_memory_id(),
            type=type,
            summary=summary,
            body=body,
            level="L1",
            status=status,
            scope=store.scope,
            entities=merged_entities,
            source=MemorySource(
                agent=agent,
                session_id=session_id,
                turn=turn,
                confidence=confidence,
            ),
        )
        vec = None
        if self.embedding_provider is not None:
            vec = self.embedding_provider.embed_query(rec.summary)
        record_analytics_event("memory.add", {"type": type, "scope": store.scope})
        return store.upsert_record(rec, embedding=vec)

    def forget(self, memory_id: str) -> bool:
        for store in self.active_stores():
            if store.delete_record(memory_id):
                return True
        return False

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

        return ingest_extracted_atoms(
            store=store,
            session_id=session_id,
            atoms=atoms or [],
            open_loops=open_loops,
            telemetry=telemetry,
            config=self.config.retrieval,
            embedding_provider=self.embedding_provider,
            agent=agent,
        )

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

    def explain(self, memory_id: str) -> dict[str, Any] | None:
        for store in self.active_stores():
            rec = store.get_record(memory_id)
            if rec is not None:
                transcript_line: dict[str, Any] | None = None
                turns = read_transcript(store.scope_dir, rec.source.session_id)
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
                    "type": rec.type,
                    "level": rec.level,
                    "status": rec.status,
                    "scope": rec.scope,
                    "rel_path": rec.rel_path,
                    "file_path": str(store.scope_dir / rec.rel_path) if rec.rel_path else None,
                    "source": rec.source.to_dict(),
                    "extra_provenance": rec.extra_provenance,
                    "supersedes_chain": chain,
                    "superseded_by": rec.superseded_by,
                    "recall_count": rec.recall_count,
                    "ignored_count": rec.ignored_count,
                    "transcript_turn": transcript_line,
                }
        return None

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
