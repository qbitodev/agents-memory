"""Markdown-backed SQLite scope store for Agent Memory.

The :class:`ScopeStore` is the persistence boundary: every ``MemoryRecord`` is
written to disk as a canonical Markdown file (atomic ``tempfile + os.replace``)
and indexed into SQLite for hybrid retrieval (FTS5 over summary/body/entities,
an entity co-occurrence graph, and an optional sqlite-vec ANN). The contract
honoured by this module is the Worker 1 slice of ``INTERFACES.md``.

SQLite is opened in WAL mode with a 5 s busy timeout so multiple MCP ``stdio``
servers or CLI invocations can share the same database without lock-step
serialisation, and writes to the canonical Markdown files are atomic on POSIX
filesystems, so a crash mid-write cannot corrupt the on-disk source of truth.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
from collections.abc import Iterable, Iterator, Sequence
from operator import mul
from pathlib import Path
from typing import Any

from . import category_index, derived_rebuild, embedding_index, memory_links
from .config import ensure_scope_layout
from .core_ownership import reconcile_core_ownership
from .eligibility import is_eligible
from .embeddings import EmbeddingProvider, HashEmbeddingProvider
from .models import (
    MemoryRecord,
    MemoryScope,
    SessionWorkingState,
    utc_now_iso,
)
from .redaction import redact_secrets, redact_structure
from .security import (
    apply_quarantine,
    bind_payload_approval,
    enforce_payload_approval,
    has_current_scan,
    invalidate_payload_approval,
    merge_findings,
    payload_approval_matches,
    scan_record,
)
from .skill_sidecars import carry_script_on_relocation, reconcile_skill_artifacts

__all__ = ["ScopeStore", "tokenize_entities_and_terms"]


# ============================================================================
# Entity tokenization
# ============================================================================

# Recognised file extensions when scanning for paths. Conservative so that
# natural prose like "see bar.doc" still matches while "1.2.3" does not.
_PATH_PATTERN: re.Pattern[str] = re.compile(
    r"(?:"
    r"(?:~|\.{1,2})?/(?:[\w.\-]+/)+[\w.\-]+\.[A-Za-z]{1,5}"  # /-anchored paths
    r"|"
    r"(?<![\w/])(?:[\w.\-]+/)+[\w.\-]+\.[A-Za-z]{1,5}"  # relative/dotted paths
    r")"
)

_STRUCTURED_ENTITY: re.Pattern[str] = re.compile(
    r"\b(path|symbol|error|tool|repo|topic):([A-Za-z0-9_\-./]+)"
)

_SYMBOL_BACKTICK: re.Pattern[str] = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*)`")

# Error tokens: ClassNameError, ERR_xxxx, E12345.
_ERROR_PATTERN: re.Pattern[str] = re.compile(
    r"\b([A-Z][A-Za-z0-9_]*Error|ERR_[A-Z0-9_]+|E\d{4,5})\b"
)

# Shell / dev tool names commonly referenced in coding-agent transcripts.
# Sorted longest-first so the alternation prefers "docker compose" over
# "docker", "apt-get" over "apt", etc.
_TOOL_NAMES: tuple[str, ...] = tuple(
    sorted(
        {
            "git",
            "gh",
            "pytest",
            "unittest",
            "npm",
            "npx",
            "pnpm",
            "yarn",
            "pnpx",
            "docker",
            "docker-compose",
            "docker compose",
            "make",
            "cmake",
            "cargo",
            "go",
            "rustc",
            "python",
            "python3",
            "node",
            "deno",
            "bun",
            "bash",
            "sh",
            "zsh",
            "fish",
            "powershell",
            "curl",
            "wget",
            "ssh",
            "scp",
            "rsync",
            "tar",
            "kubectl",
            "helm",
            "terraform",
            "ansible",
            "systemctl",
            "journalctl",
            "apt",
            "apt-get",
            "brew",
            "yum",
            "dnf",
            "pacman",
            "pip",
            "uv",
            "poetry",
            "pipx",
            "ruff",
            "black",
            "mypy",
            "eslint",
            "prettier",
            "jest",
            "vitest",
            "ls",
            "cat",
            "grep",
            "rg",
            "fd",
            "find",
            "sed",
            "awk",
            "jq",
            "tmux",
            "screen",
            "htop",
            "top",
            "ps",
            "memory",
        },
        key=len,
        reverse=True,
    )
)
_TOOL_PATTERN: re.Pattern[str] = re.compile(
    r"(?<![\w\-./])(" + "|".join(re.escape(t) for t in _TOOL_NAMES) + r")(?![\w\-./])"
)

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "or",
        "a",
        "an",
        "of",
        "to",
        "for",
        "in",
        "on",
        "at",
        "by",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "as",
        "with",
        "from",
        "this",
        "that",
        "it",
        "its",
        "i",
        "you",
        "we",
        "they",
        "he",
        "she",
        "do",
        "does",
        "did",
        "have",
        "has",
        "had",
        "but",
        "if",
        "so",
        "not",
        "no",
        "yes",
        "can",
        "could",
        "should",
        "would",
        "will",
        "shall",
        "may",
        "might",
        "must",
        "than",
        "then",
        "there",
        "here",
        "what",
        "when",
        "where",
        "why",
        "how",
        "who",
        "which",
        "these",
        "those",
        "such",
        "into",
        "also",
        "any",
        "all",
        "each",
        "every",
        "some",
        "most",
        "more",
        "less",
        "much",
        "many",
        "few",
        "other",
        "another",
        "same",
        "about",
        "above",
        "below",
        "after",
        "before",
        "during",
        "until",
        "while",
        "between",
        "through",
        "use",
        "used",
        "using",
        "uses",
        "just",
        "only",
        "even",
        "still",
        "again",
        "once",
        "your",
        "our",
        "their",
        "his",
        "her",
        "make",
        "makes",
        "made",
    }
)


def tokenize_entities_and_terms(text: str) -> tuple[list[str], list[str]]:
    """Extract structured entities and normalised search tokens from ``text``.

    The function is intentionally regex-only (no model, no I/O) so it can run
    inside the hot retrieval path on every query.

    Returns:
        (entities, terms): entities are ``kind:value`` strings (for example
        ``path:src/auth/jwt.py`` or ``tool:git``); terms are lowercased
        alphanumeric tokens with English stop words filtered out.
    """
    if not text:
        return [], []

    entities: list[str] = []
    seen: set[str] = set()

    def add(ent: str) -> None:
        if ent and ent not in seen:
            seen.add(ent)
            entities.append(ent)

    # Explicit ``kind:value`` annotations in the input take priority — they
    # represent the user's (or caller's) intent and should override implicit
    # detection.
    for m in _STRUCTURED_ENTITY.finditer(text):
        add(f"{m.group(1)}:{m.group(2)}")

    for m in _PATH_PATTERN.finditer(text):
        candidate = m.group(0)
        # Reject version-like suffixes ("v1.2", "1.2.3") which the regex can
        # accidentally pick up. A trailing non-numeric extension is required.
        ext = candidate.rsplit(".", 1)[-1]
        if not ext or ext.isdigit():
            continue
        # Strip surrounding whitespace artifacts.
        candidate = candidate.strip(" \t\n,;\"'")
        add(f"path:{candidate}")

    for m in _SYMBOL_BACKTICK.finditer(text):
        add(f"symbol:{m.group(1)}")

    for m in _ERROR_PATTERN.finditer(text):
        add(f"error:{m.group(1)}")

    for m in _TOOL_PATTERN.finditer(text):
        add(f"tool:{m.group(1)}")

    terms: list[str] = []
    seen_terms: set[str] = set()
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9_\-]{2,}", text):
        word = m.group(0).lower()
        if word in _STOP_WORDS or word in seen_terms:
            continue
        seen_terms.add(word)
        terms.append(word)

    return entities, terms


# ============================================================================
# Helpers
# ============================================================================


def _split_year_month(iso_ts: str) -> tuple[str, str]:
    """Extract ``YYYY`` and ``MM`` from an ISO timestamp, defaulting if missing."""
    if not iso_ts:
        return "1970", "01"
    head = iso_ts[:10]  # "2026-10-20..."
    parts = head.split("-")
    if len(parts) >= 2:
        return parts[0] or "1970", parts[1] or "01"
    return "1970", "01"


def _sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write_text(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` atomically via ``tempfile`` + ``os.replace``.

    The temporary file lives in the destination directory so the final rename
    is a single-filesystem operation (atomic on POSIX) and never leaves a
    half-written file visible. ``fsync`` is called before ``os.replace`` to
    limit the window in which a power-cut could leave an empty destination.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                # Some filesystems / environments don't support fsync; safe
                # to skip rather than fail the entire write.
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _fts_stem_prefix(token: str) -> str | None:
    """Return a safe >=3-char alphabetic stem for FTS5 prefix matching, or None."""
    low = token.lower()
    if not low.isalpha() or len(low) < 3 or low in _STOP_WORDS:
        return None
    for suffix in ("ation", "tion", "ing", "ied", "ies", "ed", "es", "s"):
        if low.endswith(suffix) and len(low) - len(suffix) >= 4:
            return low[: -len(suffix)]
    if low.endswith("s") and len(low) - 1 >= 3:
        return low[:-1]
    return low


def _sanitize_fts5(query: str) -> str:
    """Convert free-text into a safe FTS5 MATCH expression with stem prefixes.

    FTS5's MATCH parser treats ``AND`` / ``OR`` / ``NOT`` / ``NEAR`` as
    operators and unquoted tokens may be reinterpreted as column filters
    when they look like identifier references (e.g. ``-alpha`` triggers
    ``no such column: alpha``). Tokens are quoted literally, deduplicated
    case-insensitively, and expanded with safe morphological stem prefixes
    (``"stem"*``) for non-stopword alphabetic words.
    """
    if not query or not query.strip():
        return ""
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    if not tokens:
        return ""
    terms: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        low = tok.lower()
        if low in seen:
            continue
        seen.add(low)
        terms.append(f'"{tok}"')
        stem = _fts_stem_prefix(tok)
        if stem and stem not in _STOP_WORDS:
            pref = f'"{stem}"*'
            if stem != low:
                terms.extend([pref, pref])
            elif pref not in seen:
                seen.add(pref)
                terms.append(pref)
    return " OR ".join(terms)


def _canonical_entity_pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    from operator import mul

    dot = float(sum(map(mul, a, b)))
    norm_a = float(sum(map(mul, a, a)))
    norm_b = float(sum(map(mul, b, b)))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return float(dot / ((norm_a**0.5) * (norm_b**0.5)))


class QueryCounter:
    """SQLite query profiler and N+1 query detector via ``set_trace_callback``."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        max_queries: int | None = None,
        max_n_plus_one: int = 10,
    ) -> None:
        self.conn = conn
        self.max_queries = max_queries
        self.max_n_plus_one = max_n_plus_one
        self.statements: list[str] = []
        self.pattern_counts: dict[str, int] = {}

    def _on_sql(self, sql: str) -> None:
        cleaned = " ".join(sql.strip().split())
        if not cleaned or cleaned.upper().startswith(("BEGIN", "COMMIT", "ROLLBACK", "PRAGMA")):
            return
        self.statements.append(cleaned)
        normalized = re.sub(r"'[^']*'|\"[^\"]*\"|\b\d+\b", "?", cleaned)
        self.pattern_counts[normalized] = self.pattern_counts.get(normalized, 0) + 1

    @property
    def count(self) -> int:
        return len(self.statements)

    @property
    def n_plus_one_patterns(self) -> dict[str, int]:
        return {pat: cnt for pat, cnt in self.pattern_counts.items() if cnt > self.max_n_plus_one}

    def __enter__(self) -> QueryCounter:
        self.conn.set_trace_callback(self._on_sql)
        return self

    def __exit__(self, *exc: Any) -> None:
        self.conn.set_trace_callback(None)
        if exc[0] is not None:
            return
        if self.max_queries is not None and self.count > self.max_queries:
            raise AssertionError(f"SQLite query budget exceeded: {self.count} > {self.max_queries}")
        offenders = self.n_plus_one_patterns
        if offenders:
            raise AssertionError(f"Detected N+1 SQLite query pattern: {offenders}")


# ============================================================================
# ScopeStore
# ============================================================================


class ScopeStore:
    """A single scope (project or global) memory store.

    A scope is a directory rooted at ``scope_dir`` containing:

    * ``memory.db`` — SQLite WAL index (FTS5, entity graph, vectors).
    * ``memories/{semantic,episodic,skills,staging,archive}/`` — canonical Markdown.
    * ``working/`` — per-session crash-recovery JSON state.
    * ``transcripts/`` — append-only L0 JSONL (used by ``consolidate``).
    * ``config.yaml`` — scope configuration.
    * ``core.md`` — hand-curated L3 core memory (≤ 20 lines).

    The Markdown is the source of truth; SQLite is rebuildable via
    :meth:`sync`. ``is_project=True`` scopes also receive a ``.gitignore``
    covering ephemeral index files so the canonical memories can be committed.
    """

    MEMORY_FOLDERS = ("semantic", "episodic", "skills", "staging", "archive")
    """Markdown subdirectories scanned by :meth:`sync`."""

    def __init__(
        self,
        scope_dir: Path | str,
        scope: MemoryScope = "project",
        is_project: bool = True,
        embedding_provider: EmbeddingProvider | None = None,
        initialize_layout: bool = True,
    ) -> None:
        self.scope = scope
        self.scope_dir = Path(scope_dir).resolve()
        # Maintenance rebuilds (for example a snapshot restore that captured
        # the absence of ``config.yaml``) must be able to index an existing
        # scope without recreating default layout files.
        if initialize_layout:
            ensure_scope_layout(self.scope_dir, is_project=is_project)
        self.db_path = self.scope_dir / "memory.db"
        # Standalone stores (tests, eval seeding, maintenance) get the offline
        # deterministic provider. Engine-owned stores inject the configured
        # provider so every surface shares one effective embedding space.
        self.embedding_provider: EmbeddingProvider = (
            embedding_provider if embedding_provider is not None else HashEmbeddingProvider()
        )

        # ``isolation_level=None`` puts sqlite3 in autocommit, but we still
        # wrap write groups with explicit ``with self.conn:`` transactions.
        self.conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self.conn.row_factory = sqlite3.Row
        self._configure_connection()
        self._vec_available = self._attempt_sqlite_vec()
        self._vector_cache: dict[str, tuple[str, list[float], float]] = {}
        self._vector_seq_counter: int = 0
        self._vector_seqs: dict[str, int] = {}
        self._fingerprint_cache: dict[str, tuple[str, str, str]] = {}
        self._pair_cosine_cache: dict[tuple[str, str, int, str, int], float] = {}
        self._stat_hash_cache: dict[str, tuple[int, int, str]] = {}
        self._init_schema()

    # ------------------------------------------------------------------ setup

    def _configure_connection(self) -> None:
        with self.conn:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA foreign_keys=ON")

    def _attempt_sqlite_vec(self) -> bool:
        """Try to load the ``sqlite-vec`` extension. Falls back cleanly."""
        try:
            import sqlite_vec

            self.conn.enable_load_extension(True)
            sqlite_vec.load(self.conn)
            self.conn.enable_load_extension(False)
            return True
        except Exception:
            with contextlib.suppress(Exception):
                self.conn.enable_load_extension(False)
            return False

    def _init_schema(self) -> None:
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_version (
                    version INTEGER PRIMARY KEY
                );

                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    level TEXT NOT NULL,
                    status TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    entities TEXT NOT NULL DEFAULT '[]',
                    source TEXT NOT NULL DEFAULT '{}',
                    rel_path TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_recalled_at TEXT,
                    recall_count INTEGER NOT NULL DEFAULT 0,
                    ignored_count INTEGER NOT NULL DEFAULT 0,
                    supersedes TEXT,
                    superseded_by TEXT,
                    ttl_policy TEXT NOT NULL DEFAULT 'permanent',
                    trigger_json TEXT,
                    success_rate REAL,
                    extra_provenance TEXT NOT NULL DEFAULT '[]',
                    version INTEGER NOT NULL DEFAULT 1,
                    security_findings TEXT NOT NULL DEFAULT '[]',
                    security_scan TEXT,
                    effective_from TEXT,
                    effective_to TEXT,
                    revisions TEXT NOT NULL DEFAULT '[]',
                    pending_amendment TEXT,
                    correction_kind TEXT,
                    links TEXT NOT NULL DEFAULT '[]',
                    evolution TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_memories_status ON memories(status);
                CREATE INDEX IF NOT EXISTS idx_memories_type ON memories(type);
                CREATE INDEX IF NOT EXISTS idx_memories_rel_path ON memories(rel_path);

                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    id UNINDEXED,
                    summary,
                    body,
                    entities,
                    rel_path
                );

                CREATE TABLE IF NOT EXISTS file_index (
                    rel_path TEXT PRIMARY KEY,
                    mtime_ns INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    memory_id TEXT NOT NULL,
                    FOREIGN KEY(memory_id) REFERENCES memories(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_file_index_memory ON file_index(memory_id);

                CREATE TABLE IF NOT EXISTS memory_categories (
                    memory_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    leaf INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (memory_id, path)
                );

                CREATE INDEX IF NOT EXISTS idx_memory_categories_path ON memory_categories(path);

                CREATE TABLE IF NOT EXISTS entity_graph (
                    entity_a TEXT NOT NULL,
                    entity_b TEXT NOT NULL,
                    weight INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (entity_a, entity_b)
                );

                CREATE TABLE IF NOT EXISTS recall_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    memory_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_recall_events_memory ON recall_events(memory_id);
                CREATE INDEX IF NOT EXISTS idx_recall_events_session ON recall_events(session_id);

                CREATE TABLE IF NOT EXISTS vector_embeddings (
                    memory_id TEXT PRIMARY KEY,
                    dim INTEGER NOT NULL,
                    vector_json TEXT NOT NULL,
                    space_key TEXT,
                    space_json TEXT,
                    content_fingerprint TEXT,
                    embedded_at TEXT,
                    FOREIGN KEY(memory_id) REFERENCES memories(id) ON DELETE CASCADE
                );
                """
            )
            # Best-effort vec0 table. Created inside its own try block so a
            # missing sqlite-vec does not break schema init.
            if self._vec_available:
                try:
                    dim = 384
                    self.conn.execute(
                        f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_memories USING vec0("
                        f"memory_id TEXT PRIMARY KEY, embedding float[{dim}])"
                    )
                except sqlite3.OperationalError:
                    # Extension loaded but the vec0 module name is not
                    # available in this sqlite build; fall back to JSON.
                    self._vec_available = False
            self._ensure_security_columns()
            self._ensure_vector_columns()
            self._ensure_revision_columns()
            self._ensure_link_columns()
            self._ensure_record_attribute_columns()
            self._ensure_category_index()
            memory_links.ensure_memory_links_schema(self.conn)

    def _ensure_link_columns(self) -> None:
        """Additively add authored link/evolution columns to older databases."""
        columns = {
            str(row["name"]) for row in self.conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        additions = {
            "links": "TEXT NOT NULL DEFAULT '[]'",
            "evolution": "TEXT NOT NULL DEFAULT '[]'",
        }
        with self.conn:
            for name, kind in additions.items():
                if name not in columns:
                    # security: allow SQL_FSTRING -- name/kind come from the
                    # hardcoded additions dict above, never from user input;
                    # SQLite DDL cannot bind identifiers.
                    self.conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}")

    def _ensure_category_index(self) -> None:
        """Additively create the derived category index on older databases."""
        category_index.ensure_category_index_schema(self.conn)

    def _ensure_record_attribute_columns(self) -> None:
        """Additively add categories/metadata/expires_at columns to older DBs."""
        columns = {
            str(row["name"]) for row in self.conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        additions = {
            "categories": "TEXT NOT NULL DEFAULT '[]'",
            "metadata": "TEXT",
            "expires_at": "TEXT",
        }
        with self.conn:
            for name, kind in additions.items():
                if name not in columns:
                    # security: allow SQL_FSTRING -- name/kind come from the
                    # hardcoded additions dict above, never from user input;
                    # SQLite DDL cannot bind identifiers.
                    self.conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}")

    def _ensure_revision_columns(self) -> None:
        """Additively add canonical revision/validity columns to older databases.

        The Markdown files remain authoritative; these columns only let the
        derived index answer ``get_record`` without re-reading every file.
        Legacy rows default to no history, no pending proposal, and a validity
        interval that starts at ``created_at``.
        """
        columns = {
            str(row["name"]) for row in self.conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        additions = {
            "effective_from": "TEXT",
            "effective_to": "TEXT",
            "revisions": "TEXT NOT NULL DEFAULT '[]'",
            "pending_amendment": "TEXT",
            "correction_kind": "TEXT",
        }
        with self.conn:
            for name, kind in additions.items():
                if name not in columns:
                    # security: allow SQL_FSTRING -- name/kind come from the
                    # hardcoded additions dict above, never from user input;
                    # SQLite DDL cannot bind identifiers.
                    self.conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}")

    def _ensure_security_columns(self) -> None:
        """Additively migrate pre-0.3 databases with the security metadata columns.

        ``CREATE TABLE IF NOT EXISTS`` does not add columns to an existing
        database, so a store created before provenance findings existed must
        be upgraded in place. Defaults keep legacy rows readable without
        rewriting their Markdown.
        """
        columns = {
            str(row["name"]) for row in self.conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        with self.conn:
            if "security_findings" not in columns:
                self.conn.execute(
                    "ALTER TABLE memories ADD COLUMN security_findings TEXT NOT NULL DEFAULT '[]'"
                )
            if "security_scan" not in columns:
                self.conn.execute("ALTER TABLE memories ADD COLUMN security_scan TEXT")

    def _ensure_vector_columns(self) -> None:
        """Additively add effective-space and content-fingerprint metadata.

        Legacy rows keep ``NULL`` space/fingerprint values. They are treated as
        unknown (never comparable) and refreshed by ``refresh_embeddings`` or
        the next sync pass instead of being assumed to match the configured
        provider.
        """
        columns = {
            str(row["name"])
            for row in self.conn.execute("PRAGMA table_info(vector_embeddings)").fetchall()
        }
        additions = {
            "space_key": "TEXT",
            "space_json": "TEXT",
            "content_fingerprint": "TEXT",
            "embedded_at": "TEXT",
        }
        with self.conn:
            for name, kind in additions.items():
                if name not in columns:
                    # security: allow SQL_FSTRING -- name/kind come from the
                    # hardcoded additions dict above, never from user input;
                    # SQLite DDL cannot bind identifiers.
                    self.conn.execute(f"ALTER TABLE vector_embeddings ADD COLUMN {name} {kind}")

    # ----------------------------------------------------------------- lifecycle

    def count_queries(
        self,
        max_queries: int | None = None,
        max_n_plus_one: int = 10,
    ) -> QueryCounter:
        """Context manager that counts executed SQL queries and detects N+1 loops."""
        return QueryCounter(
            self.conn,
            max_queries=max_queries,
            max_n_plus_one=max_n_plus_one,
        )

    def close(self) -> None:
        if getattr(self, "conn", None) is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> ScopeStore:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ----------------------------------------------------------------- paths

    def target_rel_path(self, record: MemoryRecord) -> str:
        """Return the canonical relative path under ``memories/`` for ``record``.

        The order of checks is significant: status-based overrides take
        precedence over type-based folders so that staged records never end
        up under ``semantic/`` and archived records always land under
        ``archive/`` regardless of type.
        """
        if record.status == "staged":
            if record.type == "procedural" and self._is_skill_record(record):
                # Staged *skills* live under ``memories/staging/skills/<slug>/SKILL.md``
                # (see ``skills._skill_rel_path``), not ``memories/staging/<id>.md``.
                # Using the wrong layout makes ``sync()`` re-index the file on
                # every pass, so the index never converges. Other staged
                # procedural records keep the flat ``<id>.md`` layout.
                slug = self._skill_slug(record)
                if (
                    record.supersedes
                    and record.version > 1
                    and not slug.endswith(f"-v{record.version}")
                ):
                    slug = f"{slug}-v{record.version}"
                return f"memories/staging/skills/{slug}/SKILL.md"
            return f"memories/staging/{record.id}.md"
        if record.status == "archived" or record.superseded_by:
            return f"memories/archive/{record.id}.md"
        if record.type == "procedural":
            slug = self._skill_slug(record)
            return f"memories/skills/{slug}/SKILL.md"
        if record.type == "episodic":
            yyyy, mm = _split_year_month(record.created_at)
            return f"memories/episodic/{yyyy}/{mm}/{record.id}.md"
        return f"memories/semantic/{record.id}.md"

    @staticmethod
    def _is_skill_record(record: MemoryRecord) -> bool:
        """True for records created through the skill writer.

        The skill writer tags its records with a ``skill:<slug>`` entity and
        lays them out as ``<scope>/skills/<slug>/SKILL.md``; every other
        procedural record uses the flat ``<id>.md`` layout.
        """
        return any(
            str(entity).strip().lower().startswith("skill:") for entity in (record.entities or [])
        )

    @staticmethod
    def _skill_slug(record: MemoryRecord) -> str:
        """Derive a stable directory slug for a procedural record.

        Prefers the ``skill:<slug>`` entity (set by the skill creator and used
        by ``skills._skill_slug``), then an explicit ``trigger['name']``, then
        falls back to the record id. The result is always filesystem-safe and
        must agree with the directory the skill file actually lives in.
        """
        for entity in record.entities or []:
            text = str(entity).strip().lower()
            if text.startswith("skill:"):
                slug = re.sub(r"[^A-Za-z0-9_\-]+", "-", text[len("skill:") :]).strip("-").lower()
                if slug:
                    return slug
        trigger = record.trigger or {}
        candidate: Any = trigger.get("name") if isinstance(trigger, dict) else None
        if not candidate:
            candidate = record.id
        slug = re.sub(r"[^A-Za-z0-9_\-]+", "-", str(candidate)).strip("-").lower()
        return slug or record.id

    # --------------------------------------------------------------- record ops

    def upsert_record(
        self,
        record: MemoryRecord,
        embedding: list[float] | None = None,
    ) -> MemoryRecord:
        """Insert or update a memory record, keeping markdown + SQLite in sync.

        Secrets in ``summary`` and ``body`` are redacted before persistence.
        The canonical on-disk location is always derived from
        :meth:`target_rel_path` (based on status / type / superseded_by),
        so a status flip from ``provisional`` to ``archived`` (or any other
        field that triggers a different folder) is followed by a physical
        file move: the new file is written, then the previous one is removed.
        """
        # 1. Redact secrets first so they never touch the index.
        #    ``summary`` and ``body`` cover the human-readable surfaces; the
        #    ``entities`` list also lands in Markdown YAML frontmatter and in
        #    the ``entity_graph`` rows, so each entry must be redacted too —
        #    otherwise a token appearing as ``path:src/foo.sk-abcdef...``
        #    would be persisted in cleartext on disk and indexed for graph
        #    expansion. We redact each entity in-place (preserving the typed
        #    ``kind:value`` prefix) before any code reads them.
        record.summary = redact_secrets(record.summary or "")
        record.body = redact_secrets(record.body or "")
        record.entities = [
            redact_secrets(str(entity)) if isinstance(entity, str) else entity
            for entity in (record.entities or [])
        ]
        record.categories = [
            redact_secrets(str(c)) if isinstance(c, str) else c for c in (record.categories or [])
        ]
        if isinstance(record.metadata, dict):
            record.metadata = redact_structure(record.metadata)  # type: ignore[assignment]
        # Nested frontmatter (trigger, provenance, findings, scan metadata)
        # can also carry secret material — a recovered command in a trigger or
        # a merged summary in provenance. Redact the whole structure.
        if record.trigger is not None:
            record.trigger = redact_structure(record.trigger)  # type: ignore[assignment]
        record.extra_provenance = redact_structure(list(record.extra_provenance or []))  # type: ignore[assignment]
        record.security_findings = redact_structure(list(record.security_findings or []))  # type: ignore[assignment]
        if record.security_scan is not None:
            record.security_scan = redact_structure(record.security_scan)  # type: ignore[assignment]
        # Canonical revision snapshots and pending proposals are persisted in
        # frontmatter, so they need the same recursive redaction as triggers
        # and provenance. This is the last line of defence if a caller built a
        # proposal by hand.
        record.revisions = redact_structure(list(record.revisions or []))  # type: ignore[assignment]
        if record.pending_amendment is not None:
            record.pending_amendment = redact_structure(record.pending_amendment)  # type: ignore[assignment]
        record.links = redact_structure(list(record.links or []))  # type: ignore[assignment]
        record.evolution = redact_structure(list(record.evolution or []))  # type: ignore[assignment]

        # 1b. Payload-bound review. An approval covers the exact payload the
        #     reviewer accepted; a meaningful edit restages it. Telemetry,
        #     scope relocation and rebuilds do not participate in the
        #     fingerprint, so unchanged approvals survive them.
        enforce_payload_approval(record)

        # 2. Resolve canonical path (always — callers may set
        #    ``record.rel_path`` for round-tripping, but the canonical path
        #    is dictated by status/type).
        new_rel = self.target_rel_path(record)
        previous_rel = self._existing_rel_path(record.id)
        prior_graph = self._entity_graph_state(record.id)
        record.rel_path = new_rel

        # 3. Write the new markdown file atomically.
        target_abs = self.scope_dir / new_rel
        _atomic_write_text(target_abs, record.to_markdown())

        # 4. Remove the previous file if the canonical path differs and no
        #    other record owns previous_rel.
        other_owner_row = (
            self.conn.execute(
                "SELECT id FROM memories WHERE rel_path = ? AND id != ?",
                (previous_rel, record.id),
            ).fetchone()
            if (previous_rel and previous_rel != new_rel)
            else None
        )
        if previous_rel and previous_rel != new_rel and other_owner_row is None:
            old_abs = self.scope_dir / previous_rel
            if old_abs.exists() and old_abs != target_abs:
                with contextlib.suppress(OSError):
                    old_abs.unlink()

        # 5. Update SQLite.
        self._replace_db_row(record)
        self._replace_fts_row(record)
        # Clean up stale file_index rows from the previous location so
        # subsequent sync() passes don't see a deleted file entry pointing
        # at the (now gone) old path and purge the live memory row.
        if previous_rel and previous_rel != new_rel and other_owner_row is None:
            with self.conn:
                self.conn.execute("DELETE FROM file_index WHERE rel_path = ?", (previous_rel,))
        self._replace_file_index_row(record, target_abs)
        self._update_entity_graph(record, prior_graph)

        # 6. Embedding. Derived vectors are always produced from the single
        #    normalized redacted document input. A fresh vector survives
        #    telemetry-only writes; meaningful content changes, legacy rows
        #    without space/fingerprint metadata and backend changes are
        #    recomputed. An explicit vector is accepted for compatibility but
        #    still tagged with the store's effective space and content
        #    fingerprint so it cannot masquerade as another space.
        if embedding is not None:
            self._store_explicit_embedding(record, embedding)
        else:
            self.refresh_embedding(record)

        # 7. Derived graph edges. Authored links resolve by exact same-scope
        #    ID; automatic neighbors are selected scope-wide because this
        #    record's content, entities or lifecycle can change *other*
        #    records' top-three rankings. Nothing here writes Markdown.
        self.refresh_memory_links()

        return record

    def get_record(self, memory_id: str) -> MemoryRecord | None:
        row = self.conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return self._row_to_record(row) if row else None

    def get_records(self, memory_ids: Sequence[str]) -> dict[str, MemoryRecord]:
        """Fetch several records in one batched query, keyed by ID.

        Missing IDs are simply absent from the mapping. Graph expansion and
        inspection use this to recheck every endpoint without a per-neighbor
        SQLite round trip.
        """
        ordered = list(dict.fromkeys(str(memory_id) for memory_id in memory_ids if memory_id))
        if not ordered:
            return {}
        out: dict[str, MemoryRecord] = {}
        chunk = 500
        for start in range(0, len(ordered), chunk):
            batch = ordered[start : start + chunk]
            placeholders = ",".join("?" for _ in batch)
            rows = self.conn.execute(
                f"SELECT * FROM memories WHERE id IN ({placeholders})",
                tuple(batch),
            ).fetchall()
            for row in rows:
                record = self._row_to_record(row)
                out[record.id] = record
        return out

    def list_records(
        self,
        status: str | None = None,
        type: str | None = None,
        include_archived: bool = False,
        filters: Any = None,
        filter: Any = None,
    ) -> list[MemoryRecord]:
        if filter is not None and filters is None:
            filters = filter
        clauses: list[str] = []
        params: list[Any] = []
        if not include_archived:
            clauses.append("status != 'archived'")
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if type is not None:
            clauses.append("type = ?")
            params.append(type)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM memories{where} ORDER BY created_at DESC",
            tuple(params),
        ).fetchall()
        records = [self._row_to_record(row) for row in rows]
        if filters is not None:
            from .filters import matches

            records = [r for r in records if matches(r, filters)]
        return records

    def list_ranking_records(self) -> list[MemoryRecord]:
        """Return non-archived records, newest first, with only their ranking columns.

        Session-start ranking reads identity, text, entities, recall count and
        lifecycle fields (status, supersession, TTL, expiry) for every record
        but needs provenance and history only for the few it injects. These
        records leave the JSON-heavy columns (source, metadata, revisions,
        links, provenance, security) at their defaults: hydrate the selected
        IDs with :meth:`get_records` before formatting or returning them.
        """
        rows = self.conn.execute(
            "SELECT id, type, level, status, scope, summary, body, entities, created_at, "
            "recall_count, supersedes, superseded_by, ttl_policy, expires_at "
            "FROM memories WHERE status != 'archived' ORDER BY created_at DESC"
        ).fetchall()
        return [
            MemoryRecord(
                id=row["id"],
                type=row["type"],
                summary=row["summary"],
                body=row["body"] or "",
                level=row["level"],
                status=row["status"],
                scope=row["scope"],
                entities=[str(e) for e in self._parse_json_list(row["entities"])],
                created_at=row["created_at"] or utc_now_iso(),
                recall_count=int(row["recall_count"] or 0),
                supersedes=row["supersedes"],
                superseded_by=row["superseded_by"],
                ttl_policy=row["ttl_policy"],
                expires_at=row["expires_at"],
            )
            for row in rows
        ]

    @contextlib.contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """Serve every read inside the block from one consistent WAL snapshot.

        Opens a deferred read transaction unless one is already active, in
        which case the caller's transaction already pins the snapshot. Do not
        write inside the block.
        """
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN")
        try:
            yield
        finally:
            if self.conn.in_transaction:
                self.conn.execute("COMMIT")

    def delete_record(self, memory_id: str) -> bool:
        """Remove a record, its Markdown file, and all related DB rows.

        Returns ``True`` when a record was actually deleted (and ``False``
        when no row with ``memory_id`` existed). File deletion is
        best-effort: a missing file is treated as success.
        """
        record = self.get_record(memory_id)
        if record is None:
            return False
        rel = record.rel_path or self.target_rel_path(record)
        abs_path = self.scope_dir / rel
        with self.conn:
            self.conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            # ``memories_fts`` is not a foreign-keyed table since it's a
            # virtual FTS5 module; delete from it explicitly.
            self.conn.execute("DELETE FROM memories_fts WHERE id = ?", (memory_id,))
            self.conn.execute("DELETE FROM vector_embeddings WHERE memory_id = ?", (memory_id,))
            self.conn.execute("DELETE FROM recall_events WHERE memory_id = ?", (memory_id,))
            self.conn.execute("DELETE FROM memory_categories WHERE memory_id = ?", (memory_id,))
            # Decrement entity_graph weights for the co-occurring pairs to
            # keep the graph from drifting upward across deletes. Staged or
            # superseded records never contributed, so leave the graph alone.
            if is_eligible(record):
                entities = list(dict.fromkeys(record.entities))
                pairs = [
                    _canonical_entity_pair(entities[i], entities[j])
                    for i in range(len(entities))
                    for j in range(i + 1, len(entities))
                ]
                if pairs:
                    self.conn.executemany(
                        "UPDATE entity_graph SET weight = MAX(0, weight - 1) "
                        "WHERE entity_a = ? AND entity_b = ?",
                        pairs,
                    )
                    self.conn.executemany(
                        "DELETE FROM entity_graph WHERE weight = 0 AND entity_a = ? AND entity_b = ?",
                        pairs,
                    )
        # File removal last so partial DB deletes do not orphan files.
        other_owner = self.conn.execute(
            "SELECT id FROM memories WHERE rel_path = ? AND id != ?",
            (rel, memory_id),
        ).fetchone()
        if other_owner is None:
            with self.conn:
                self.conn.execute("DELETE FROM file_index WHERE rel_path = ?", (rel,))
            self._stat_hash_cache.pop(rel, None)
            with contextlib.suppress(OSError):
                if abs_path.exists():
                    abs_path.unlink()
        with contextlib.suppress(Exception):
            reconcile_core_ownership(self)
        # Derived endpoints must never retain a deleted record, and authored
        # links from other records to it become dangling rather than wrong.
        self.refresh_memory_links()
        return True

    def archive_record(
        self,
        memory_id: str,
        superseded_by: str | None = None,
    ) -> MemoryRecord | None:
        """Move ``memory_id`` to ``memories/archive/`` and mark ``status=archived``.

        ``superseded_by`` is propagated to the record's frontmatter and the
        file is moved via :meth:`upsert_record`, which handles the previous
        rel-path transition (remove old file, write new file, update index)
        uniformly.
        """
        record = self.get_record(memory_id)
        if record is None:
            return None
        record.status = "archived"
        record.superseded_by = superseded_by
        record.version = int(record.version) + 1
        return self.upsert_record(record)

    # ----------------------------------------------------------------- sync

    def sync(self, rebuild: bool = False) -> dict[str, Any]:
        """Reconcile ``memories/`` with ``memory.db``.

        - On a ``rebuild=True`` call, the entire ``memories``, ``memories_fts``,
          ``file_index``, ``entity_graph``, ``recall_events``, and
          ``vector_embeddings`` state is cleared and rebuilt from disk.
        - On an incremental call, only files whose ``mtime_ns`` or ``sha256``
          changed are re-parsed, and rows whose files no longer exist are
          removed.

        Returns ``{"added", "updated", "removed"}`` counts.
        """
        if rebuild:
            self._stat_hash_cache.clear()
            self._pair_cosine_cache.clear()
            self._vector_cache.clear()
            self._vector_seqs.clear()
            with self.conn:
                self.conn.execute("DELETE FROM memories")
                self.conn.execute("DELETE FROM file_index")
                # memories_fts and entity_graph rebuilt fresh below.
                self.conn.execute("DELETE FROM memories_fts")
                self.conn.execute("DELETE FROM entity_graph")
                self.conn.execute("DELETE FROM vector_embeddings")
                self.conn.execute("DELETE FROM memory_links")
                self.conn.execute("DELETE FROM memory_categories")

        existing: dict[str, tuple[int, str]] = {
            row["rel_path"]: (row["mtime_ns"], row["sha256"])
            for row in self.conn.execute(
                "SELECT rel_path, mtime_ns, sha256 FROM file_index"
            ).fetchall()
        }

        seen_rel_paths: set[str] = set()
        added = 0
        updated = 0
        markdown_updated = 0
        touched_rel_paths: set[str] = set()
        touched_ids: set[str] = set()
        now_ns = time.time_ns()
        for abs_path, rel in self._walk_markdown():
            seen_rel_paths.add(rel)
            try:
                stat = abs_path.stat()
            except OSError:
                continue
            mtime_ns = stat.st_mtime_ns
            size = stat.st_size
            prior = existing.get(rel)
            cached_stat = self._stat_hash_cache.get(rel)
            if (
                not rebuild
                and prior is not None
                and prior[0] == mtime_ns
                and cached_stat is not None
                and cached_stat[0] == mtime_ns
                and cached_stat[1] == size
                and cached_stat[2] == prior[1]
            ):
                sha = cached_stat[2]
            else:
                try:
                    sha = _sha256_file(abs_path)
                except OSError:
                    continue
                if now_ns - mtime_ns > 100_000_000:
                    self._stat_hash_cache[rel] = (mtime_ns, size, sha)
                else:
                    self._stat_hash_cache.pop(rel, None)
            if prior is None:
                if self._is_duplicate_of_indexed_record(abs_path, rel):
                    # The same record is already indexed under another path
                    # that still exists on disk (a skill writes both a
                    # canonical file and a SKILL.md, or a legacy layout left a
                    # second copy behind). Indexing it again would flip the
                    # record's canonical path on every pass, so the index
                    # would never converge.
                    continue
                if self._index_markdown_file(abs_path, rel):
                    added += 1
                    touched_rel_paths.add(rel)
            elif prior[0] != mtime_ns or prior[1] != sha:
                # A file that cannot be parsed (corrupt frontmatter) is left
                # alone rather than counted as a change on every pass.
                if self._index_markdown_file(abs_path, rel, replace=True):
                    updated += 1
                    markdown_updated += 1
                    touched_rel_paths.add(rel)

        removed = 0
        # Delete DB rows for files that no longer exist on disk.
        for rel in list(existing.keys()):
            if rel in seen_rel_paths:
                continue
            row = self.conn.execute(
                "SELECT memory_id FROM file_index WHERE rel_path = ?", (rel,)
            ).fetchone()
            if row is None:
                continue
            memory_id = row["memory_id"]
            touched_ids.add(memory_id)
            # The record may have moved (staging/archive) and left this stale
            # file_index row behind. Only purge the record itself when this
            # rel_path is still its canonical location, or when no other
            # file_index row references it; the stale row is always removed.
            current = self.conn.execute(
                "SELECT rel_path FROM memories WHERE id = ?", (memory_id,)
            ).fetchone()
            current_rel = current["rel_path"] if current is not None else None
            other_refs = self.conn.execute(
                "SELECT COUNT(*) AS n FROM file_index WHERE memory_id = ? AND rel_path != ?",
                (memory_id, rel),
            ).fetchone()["n"]
            with self.conn:
                if current_rel == rel or other_refs == 0:
                    gone = self.get_record(memory_id)
                    if gone is not None and is_eligible(gone):
                        self._adjust_entity_graph(gone.entities, -1)
                    self.conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
                    self.conn.execute("DELETE FROM memories_fts WHERE id = ?", (memory_id,))
                    self.conn.execute(
                        "DELETE FROM vector_embeddings WHERE memory_id = ?", (memory_id,)
                    )
                    removed += 1
                self.conn.execute("DELETE FROM file_index WHERE rel_path = ?", (rel,))
            self._stat_hash_cache.pop(rel, None)

        for _rel in touched_rel_paths:
            _row = self.conn.execute(
                "SELECT memory_id FROM file_index WHERE rel_path = ?", (_rel,)
            ).fetchone()
            if _row is not None:
                touched_ids.add(_row["memory_id"])

        # Sidecar-only changes never alter SKILL.md's mtime/hash, so scan the
        # exact owning skill's sibling check.sh after the Markdown pass.
        artifacts = reconcile_skill_artifacts(self)
        updated += int(artifacts.get("updated", 0))
        errors = [str(item) for item in artifacts.get("errors", [])]
        core = reconcile_core_ownership(self)
        errors.extend(str(item) for item in core.get("errors", []))
        refreshed = self.refresh_embeddings()
        # One pass per sync/rebuild, not per indexed file. Read-only passes
        # over an unchanged scope skip the rebuild entirely so search latency
        # does not scale with the derived graph. Embeddings were just
        # reconciled above.
        full_refresh_needed = (
            rebuild or bool(refreshed) or bool(errors) or memory_links.links_pending(self)
        )
        markdown_changed = bool(added or markdown_updated or removed)
        if full_refresh_needed:
            self.refresh_memory_links(refresh_embeddings=False)
        elif markdown_changed:
            if touched_ids:
                self._refresh_touched_memory_links(touched_ids)
            else:
                self.refresh_memory_links(refresh_embeddings=False)

        result: dict[str, Any] = {"added": added, "updated": updated, "removed": removed}
        if refreshed:
            result["embeddings_refreshed"] = refreshed
        if errors:
            result["errors"] = errors
        return result

    def _refresh_touched_memory_links(self, touched_ids: set[str]) -> None:
        """Rebuild derived edges only for records touched by an incremental sync.

        This avoids a scope-wide link rebuild on small incremental changes.
        Removed records are detached from the graph; touched survivors have
        their authored and outgoing automatic edges recomputed against the
        current scope, and stale dangling state is repaired.
        """
        ids = [str(value) for value in (touched_ids or set()) if value]
        if not ids:
            memory_links._mark_links_current(self)
            return

        touched_set = set(ids)
        placeholders = ",".join("?" for _ in ids)
        with self.conn:
            self.conn.execute(
                f"DELETE FROM memory_links WHERE source_id IN ({placeholders}) "
                f"OR target_id IN ({placeholders})",
                tuple(ids + ids),
            )

        records = [
            self._row_to_record(row)
            for row in self.conn.execute("SELECT * FROM memories").fetchall()
        ]
        known_ids = {record.id for record in records}
        touched_records = [record for record in records if record.id in touched_set]

        # Repair dangling markers for authored rows that reference touched targets.
        with self.conn:
            self.conn.execute(
                f"UPDATE memory_links SET dangling = CASE WHEN target_id IN "
                f"(SELECT id FROM memories) THEN 0 ELSE 1 END "
                f"WHERE origin = ? AND target_id IN ({placeholders})",
                (memory_links.ORIGIN_EXPLICIT, *ids),
            )

        # Rebuild authored edges for surviving touched records.
        edges = list(
            memory_links._merge_edges(
                edge
                for record in touched_records
                for edge in memory_links.authored_edges(record, known_ids)
            )
        )
        memory_links._insert_edges(self, edges)

        # Rebuild outgoing automatic edges for touched survivors only.
        space = self.current_embedding_space()
        if space is not None:
            try:
                candidates = memory_links._fresh_vector_rows(
                    self,
                    space_key=space.key,
                    dimensions=int(space.dimensions),
                )
            except Exception:
                candidates = []
            by_id = {
                record.id: (record, vector, norm, fingerprint)
                for record, vector, norm, fingerprint in candidates
            }
            auto_edges: list[Any] = []
            touched_sources = [source_id for source_id in ids if source_id in by_id]
            for source_id in touched_sources:
                source_record, source_vector, source_norm, source_fp = by_id[source_id]
                source_entities = memory_links.normalized_entities(source_record)
                ranked: list[tuple[float, str]] = []
                for target_id, (target_record, target_vector, target_norm, _target_fp) in (
                    (tid, by_id[tid]) for tid in by_id if tid != source_id
                ):
                    if not (source_entities & memory_links.normalized_entities(target_record)):
                        continue
                    dot = float(sum(map(mul, source_vector, target_vector)))
                    denom = source_norm * target_norm
                    if denom <= 0:
                        continue
                    score = dot / denom
                    if not math.isfinite(score) or score < memory_links.AUTOMATIC_THRESHOLD:
                        continue
                    ranked.append((score, target_id))
                ranked.sort(key=lambda item: (-item[0], item[1]))
                for score, target_id in ranked[: memory_links.AUTOMATIC_LIMIT]:
                    target_record, _tvec, _tnorm, target_fp = by_id[target_id]
                    auto_edges.append(
                        memory_links.DerivedEdge(
                            source_id=source_id,
                            target_id=target_id,
                            relation="similar",
                            origin=memory_links.ORIGIN_AUTOMATIC,
                            via=memory_links.VIA_EMBEDDING,
                            score=score,
                            backend=space.backend,
                            model=space.model,
                            dimensions=int(space.dimensions),
                            algorithm=space.algorithm,
                            space_key=space.key,
                            source_fingerprint=source_fp,
                            target_fingerprint=target_fp,
                        )
                    )
            memory_links._insert_edges(self, auto_edges)

        memory_links._mark_links_current(self)

    # --------------------------------------------------------------- search

    def search_fts(
        self,
        query: str,
        type_filter: str | None = None,
        limit: int = 30,
    ) -> list[tuple[MemoryRecord, float]]:
        """Full-text search over indexed memory content via FTS5 BM25.

        Archived and staged records are excluded by default, as are any
        records that have been superseded.
        """
        sanitized = _sanitize_fts5(query)
        if not sanitized:
            return []

        # ``bm25(memories_fts)`` returns a negative score (lower = better).
        # We negate so callers receive a higher-is-better float familiar
        # from common search-engine APIs.
        sql = """
            SELECT m.*, bm25(memories_fts) AS _score
            FROM memories_fts
            JOIN memories AS m ON m.id = memories_fts.id
            WHERE memories_fts MATCH ?
              AND m.status NOT IN ('archived', 'staged')
              AND m.superseded_by IS NULL
              {type_clause}
            ORDER BY _score ASC
            LIMIT ?
        """
        params: list[Any] = [sanitized]
        type_clause = ""
        if type_filter is not None:
            type_clause = "AND m.type = ?"
            params.append(type_filter)
        params.append(int(limit))

        rows = self.conn.execute(sql.format(type_clause=type_clause), params).fetchall()
        results: list[tuple[MemoryRecord, float]] = []
        for row in rows:
            score = -float(row["_score"])
            # ``Row`` supports both tuple-style and mapping-style access; copy
            # data into a plain tuple for ``_row_to_record``.
            rec = self._row_to_record(row)
            results.append((rec, score))
        return results

    def get_related_entities(
        self,
        entities: list[str],
        limit: int = 10,
    ) -> list[str]:
        """Return the top-``limit`` 1-hop neighbours of ``entities`` by weight."""
        if not entities:
            return []
        placeholders = ",".join("?" for _ in entities)
        rows = self.conn.execute(
            f"""
            SELECT entity_a, entity_b, weight FROM entity_graph
            WHERE entity_a IN ({placeholders}) OR entity_b IN ({placeholders})
            ORDER BY weight DESC
            LIMIT ?
            """,
            (*entities, *entities, int(limit)),
        ).fetchall()
        out: list[str] = []
        seen: set[str] = set()
        for row in rows:
            for value in (row["entity_a"], row["entity_b"]):
                if value not in entities and value not in seen:
                    seen.add(value)
                    out.append(value)
                    if len(out) >= limit:
                        return out
        return out

    def recall_by_entity(self, entity: str, limit: int = 20) -> list[MemoryRecord]:
        """Return all non-archived, non-staged records tagging ``entity``."""
        return self.recall_by_entities([entity], limit=limit).get(entity.strip(), [])

    def recall_by_entities(
        self, entities: Sequence[str], limit: int = 20
    ) -> dict[str, list[MemoryRecord]]:
        """Fetch entity candidates in batches, with an independent limit per entity."""
        needles = list(dict.fromkeys(entity.strip() for entity in entities if entity.strip()))
        out: dict[str, list[MemoryRecord]] = {}
        chunk = min(500, self.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - 1)
        for start in range(0, len(needles), chunk):
            batch = needles[start : start + chunk]
            values = ", ".join("(?)" for _ in batch)
            rows = self.conn.execute(
                f"""
                WITH requested(needle) AS (VALUES {values})
                SELECT m.*, requested.needle AS _needle
                FROM requested CROSS JOIN memories AS m
                WHERE m.rowid IN (
                    SELECT rowid FROM memories
                    WHERE status NOT IN ('archived', 'staged')
                      AND superseded_by IS NULL
                      AND entities LIKE '%"' || requested.needle || '"%'
                    ORDER BY created_at DESC, rowid
                    LIMIT ?
                )
                ORDER BY requested.needle, m.created_at DESC, m.rowid
                """,
                (*batch, int(limit)),
            )
            # Preserve exact JSON membership checks after the per-entity SQL limit.
            for row in rows:
                needle = row["_needle"]
                if needle in json.loads(row["entities"]):
                    out.setdefault(needle, []).append(self._row_to_record(row))
        return out

    # ---------------------------------------------------------------- vectors
    # Vector-index operations live in ``embedding_index`` so this module
    # stays focused on canonical Markdown/SQLite persistence. Assigning the
    # functions as methods keeps the public store API unchanged.

    _store_explicit_embedding = embedding_index.store_explicit_embedding
    current_embedding_space = embedding_index.current_embedding_space
    upsert_embedding = embedding_index.upsert_embedding
    refresh_embedding = embedding_index.refresh_embedding
    refresh_embeddings = embedding_index.refresh_embeddings
    embedding_status = embedding_index.embedding_status
    search_vectors = embedding_index.search_vectors
    # Derived-only repair (doctor ``--fix``): rebuild index/vector/link rows
    # without any canonical Markdown, core or skill-script side effects.
    rebuild_derived_state = derived_rebuild.rebuild_derived_state

    # ---------------------------------------------------------------- links
    # Derived explicit/automatic graph edges live in ``memory_links`` so this
    # module stays focused on canonical Markdown/SQLite persistence.
    refresh_memory_links = memory_links.refresh_scope_links
    recompute_automatic_links = memory_links.recompute_automatic_links
    get_memory_links = memory_links.get_memory_links
    get_automatic_neighbors = memory_links.get_automatic_neighbors
    get_dangling_memory_links = memory_links.get_dangling_memory_links
    link_status = memory_links.link_status

    # ------------------------------------------------------------ categories
    # Derived category namespace paths live in ``memory_categories`` so this
    # module stays focused on canonical Markdown/SQLite persistence.
    replace_category_index = category_index.replace_category_index
    category_subtree_ids = category_index.category_subtree_ids
    category_namespace = category_index.category_namespace

    # ------------------------------------------------------------------ core

    def read_core_md(self) -> str:
        path = self.scope_dir / "memories" / "core.md"
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    def write_core_md(self, content: str) -> None:
        """Persist the L3 core memory file.

        ``content`` is written verbatim. A soft warning is logged for callers
        pushing more than 20 non-comment lines but the write proceeds — the
        human curator is the final authority and ``write_core_md`` should
        never lose their work.
        """
        path = self.scope_dir / "memories" / "core.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(path, content)

    # -------------------------------------------------------- working state

    def save_working_state(self, state: SessionWorkingState) -> Path:
        """Mirror the given ``SessionWorkingState`` to ``working/<session_id>.json``.

        Returns the path the state was written to. The JSON is also updated
        by hooks on a periodic cadence for crash-recovery purposes.
        """
        state.updated_at = utc_now_iso()
        working = self.scope_dir / "working"
        working.mkdir(parents=True, exist_ok=True)
        path = working / f"{state.session_id}.json"
        payload = redact_structure(state.to_dict())
        _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=False))
        return path

    @staticmethod
    def _sorted_working_files(working: Path) -> list[Path]:
        candidates = [p for p in working.iterdir() if p.suffix == ".json" and p.is_file()]
        candidates.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        return candidates

    @staticmethod
    def _read_working_state_file(path: Path) -> SessionWorkingState | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        return SessionWorkingState.from_dict(data)

    def load_working_state(self, session_id: str = "latest") -> SessionWorkingState | None:
        """Load a session's working state.

        ``session_id="latest"`` resolves to the most-recently-modified
        ``working/*.json`` file. Otherwise the file matching
        ``working/<session_id>.json`` is loaded.
        """
        working = self.scope_dir / "working"
        if not working.is_dir():
            return None
        if session_id == "latest":
            candidates = self._sorted_working_files(working)
            if not candidates:
                return None
            path = candidates[0]
        else:
            path = working / f"{session_id}.json"
            if not path.exists():
                return None
        return self._read_working_state_file(path)

    def list_working_states(self, limit: int = 5) -> list[SessionWorkingState]:
        """Return up to ``limit`` most-recent working states across sessions."""
        if limit <= 0:
            return []
        working = self.scope_dir / "working"
        if not working.is_dir():
            return []
        out: list[SessionWorkingState] = []
        for path in self._sorted_working_files(working):
            state = self._read_working_state_file(path)
            if state is not None:
                out.append(state)
                if len(out) >= limit:
                    break
        return out

    # ---------------------------------------------------------------- telemetry

    def log_recall_event(
        self,
        session_id: str,
        memory_id: str,
        label: str,
        reason: str | None = None,
    ) -> None:
        """Append a recall telemetry row to ``recall_events``.

        See ``models.TelemetryLabel`` for the three valid ``label`` values
        (``used``, ``ignored``, ``harmful``). Unknown labels are accepted as
        raw strings so future pipelines can extend the taxonomy.
        """
        with self.conn:
            self.conn.execute(
                "INSERT INTO recall_events(session_id, memory_id, label, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (session_id, memory_id, label, reason, utc_now_iso()),
            )

    def get_recent_ignored_ids(self, last_n_sessions: int = 2) -> set[str]:
        """Distinct set of memory IDs labelled ``ignored`` in the last N sessions.

        "Recent" is operationalised as: of all sessions that have at least
        one recall event, take the ``last_n_sessions`` distinct sessions
        whose **latest recall event** has the highest ``rowid`` (the
        autoincrement primary key). Ordering by ``MAX(rowid) DESC`` is used
        in preference to ordering by ``MAX(created_at) DESC`` because
        back-to-back calls within the same millisecond can share an
        ISO-8601 timestamp; ``rowid`` is strictly monotonic within a
        SQLite connection and therefore gives a deterministic recency
        ordering even under tight test loops.
        """
        if last_n_sessions <= 0:
            return set()

        recent_sessions = [
            row["session_id"]
            for row in self.conn.execute(
                "SELECT session_id FROM recall_events "
                "GROUP BY session_id "
                "ORDER BY MAX(rowid) DESC "
                "LIMIT ?",
                (last_n_sessions,),
            ).fetchall()
        ]
        if not recent_sessions:
            return set()
        placeholders = ",".join("?" for _ in recent_sessions)
        rows = self.conn.execute(
            f"SELECT DISTINCT memory_id FROM recall_events "
            f"WHERE label = 'ignored' AND session_id IN ({placeholders})",
            tuple(recent_sessions),
        ).fetchall()
        return {row["memory_id"] for row in rows if row["memory_id"]}

    # =================================================================== internals

    def _existing_rel_path(self, memory_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT rel_path FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        return row["rel_path"] if row else None

    def _replace_db_row(self, record: MemoryRecord) -> None:
        """Persist ``record`` to ``memories`` via INSERT-or-REPLACE on ``id``."""
        trigger_payload: str | None = None
        if record.trigger is not None:
            trigger_payload = json.dumps(record.trigger, default=str)
        success_rate = record.success_rate
        extra = json.dumps(list(record.extra_provenance), default=str)
        findings = json.dumps(list(record.security_findings or []), default=str)
        scan_payload = (
            json.dumps(record.security_scan, default=str) if record.security_scan else None
        )
        revisions_payload = json.dumps(list(record.revisions or []), default=str)
        pending_payload = (
            json.dumps(record.pending_amendment, default=str) if record.pending_amendment else None
        )
        links_payload = json.dumps(list(record.links or []), default=str)
        evolution_payload = json.dumps(list(record.evolution or []), default=str)
        category_rows = category_index.category_rows_for(record.id, record.categories)
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO memories(
                    id, type, level, status, scope, summary, body,
                    entities, categories, metadata, expires_at, source, rel_path, created_at, last_recalled_at,
                    recall_count, ignored_count, supersedes, superseded_by,
                    ttl_policy, trigger_json, success_rate, extra_provenance,
                    version, security_findings, security_scan, effective_from,
                    effective_to, revisions, pending_amendment, correction_kind,
                    links, evolution, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                ON CONFLICT(id) DO UPDATE SET
                    type = excluded.type,
                    level = excluded.level,
                    status = excluded.status,
                    scope = excluded.scope,
                    summary = excluded.summary,
                    body = excluded.body,
                    entities = excluded.entities,
                    categories = excluded.categories,
                    metadata = excluded.metadata,
                    expires_at = excluded.expires_at,
                    source = excluded.source,
                    rel_path = excluded.rel_path,
                    created_at = excluded.created_at,
                    last_recalled_at = excluded.last_recalled_at,
                    recall_count = excluded.recall_count,
                    ignored_count = excluded.ignored_count,
                    supersedes = excluded.supersedes,
                    superseded_by = excluded.superseded_by,
                    ttl_policy = excluded.ttl_policy,
                    trigger_json = excluded.trigger_json,
                    success_rate = excluded.success_rate,
                    extra_provenance = excluded.extra_provenance,
                    version = excluded.version,
                    security_findings = excluded.security_findings,
                    security_scan = excluded.security_scan,
                    effective_from = excluded.effective_from,
                    effective_to = excluded.effective_to,
                    revisions = excluded.revisions,
                    pending_amendment = excluded.pending_amendment,
                    correction_kind = excluded.correction_kind,
                    links = excluded.links,
                    evolution = excluded.evolution,
                    updated_at = excluded.updated_at
                """,
                (
                    record.id,
                    record.type,
                    record.level,
                    record.status,
                    record.scope,
                    record.summary,
                    record.body,
                    json.dumps(list(dict.fromkeys(record.entities))),
                    json.dumps(list(dict.fromkeys(record.categories))),
                    json.dumps(record.metadata) if record.metadata else None,
                    record.expires_at,
                    json.dumps(record.source.to_dict()),
                    record.rel_path or self.target_rel_path(record),
                    record.created_at,
                    record.last_recalled_at,
                    int(record.recall_count),
                    int(record.ignored_count),
                    record.supersedes,
                    record.superseded_by,
                    record.ttl_policy,
                    trigger_payload,
                    success_rate,
                    extra,
                    int(record.version),
                    findings,
                    scan_payload,
                    record.effective_from,
                    record.effective_to,
                    revisions_payload,
                    pending_payload,
                    record.correction_kind,
                    links_payload,
                    evolution_payload,
                    utc_now_iso(),
                ),
            )
            # Derived category paths are maintained here rather than in a
            # separate refresh pass so a single write can never leave the
            # index describing a record that no longer exists in ``memories``.
            self.conn.execute("DELETE FROM memory_categories WHERE memory_id = ?", (record.id,))
            if category_rows:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO memory_categories(memory_id, path, leaf) "
                    "VALUES (?, ?, ?)",
                    category_rows,
                )

    def _replace_fts_row(self, record: MemoryRecord) -> None:
        entities_blob = " ".join(record.entities)
        with self.conn:
            self.conn.execute("DELETE FROM memories_fts WHERE id = ?", (record.id,))
            self.conn.execute(
                "INSERT INTO memories_fts(id, summary, body, entities, rel_path) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    record.id,
                    record.summary,
                    record.body,
                    entities_blob,
                    record.rel_path or self.target_rel_path(record),
                ),
            )

    def _replace_file_index_row(
        self,
        record: MemoryRecord,
        abs_path: Path,
        *,
        prune_previous: bool = True,
    ) -> None:
        try:
            stat = abs_path.stat()
            sha = _sha256_file(abs_path)
        except OSError:
            return
        rel = record.rel_path or self.target_rel_path(record)
        if time.time_ns() - stat.st_mtime_ns > 100_000_000:
            self._stat_hash_cache[rel] = (stat.st_mtime_ns, stat.st_size, sha)
        else:
            self._stat_hash_cache.pop(rel, None)
        with self.conn:
            self.conn.execute(
                "INSERT INTO file_index(rel_path, mtime_ns, sha256, memory_id) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(rel_path) DO UPDATE SET "
                "mtime_ns = excluded.mtime_ns, sha256 = excluded.sha256, memory_id = excluded.memory_id",
                (rel, stat.st_mtime_ns, sha, record.id),
            )
            if prune_previous:
                # Drop rows left at the record's previous location (e.g. after a
                # move to staging/archive) so a later sync() never treats the
                # moved record as deleted-from-disk and purges it. A derived
                # rebuild keeps every canonical mirror path instead, because
                # deleting one would report an intentional skill mirror as
                # index drift immediately after repair.
                self.conn.execute(
                    "DELETE FROM file_index WHERE memory_id = ? AND rel_path != ?",
                    (record.id, rel),
                )

    def _entity_graph_state(self, memory_id: str) -> tuple[bool, list[str]]:
        """Prior graph contribution: (was eligible, entities) for ``memory_id``."""
        row = self.conn.execute(
            "SELECT status, superseded_by, entities FROM memories WHERE id = ?",
            (memory_id,),
        ).fetchone()
        if row is None:
            return False, []
        try:
            entities = [str(entity) for entity in json.loads(row["entities"] or "[]")]
        except (TypeError, ValueError):
            entities = []
        eligible = row["status"] not in ("archived", "staged") and not row["superseded_by"]
        return eligible, entities

    def _adjust_entity_graph(self, entities: Iterable[str], delta: int) -> None:
        unique = list(dict.fromkeys(entities))
        if len(unique) < 2 or delta == 0:
            return
        pairs = list(
            {
                _canonical_entity_pair(unique[i], unique[j])
                for i in range(len(unique))
                for j in range(i + 1, len(unique))
                if unique[i] != unique[j]
            }
        )
        if not pairs:
            return
        with self.conn:
            if delta > 0:
                self.conn.executemany(
                    "INSERT INTO entity_graph(entity_a, entity_b, weight) VALUES (?, ?, ?) "
                    "ON CONFLICT(entity_a, entity_b) DO UPDATE SET weight = weight + ?",
                    [(a, b, delta, delta) for a, b in pairs],
                )
            else:
                self.conn.executemany(
                    "UPDATE entity_graph SET weight = MAX(0, weight + ?) "
                    "WHERE entity_a = ? AND entity_b = ?",
                    [(delta, a, b) for a, b in pairs],
                )
                self.conn.executemany(
                    "DELETE FROM entity_graph WHERE weight = 0 AND entity_a = ? AND entity_b = ?",
                    pairs,
                )

    def _update_entity_graph(
        self, record: MemoryRecord, prior_state: tuple[bool, list[str]] | None = None
    ) -> None:
        """Keep only eligible records' co-occurrences in the derived graph.

        ``prior_state`` is captured before the SQLite row is replaced. Each
        update removes the record's previous contribution and adds the new one
        only when the record is eligible, so repeated upserts no longer inflate
        weights and a quarantined/archived record cannot steer expansion.
        """
        if prior_state is None:
            prior_state = self._entity_graph_state(record.id)
        was_eligible, prior_entities = prior_state
        if was_eligible:
            self._adjust_entity_graph(prior_entities, -1)
        if is_eligible(record):
            self._adjust_entity_graph(record.entities, 1)

    def _walk_markdown(self) -> Iterator[tuple[Path, str]]:
        memories_root = self.scope_dir / "memories"
        prefix_length = len(self.scope_dir.as_posix().rstrip("/")) + 1
        for sub in self.MEMORY_FOLDERS:
            folder = memories_root / sub
            if not folder.is_dir():
                continue
            for path in sorted(folder.rglob("*.md")):
                if path.name == "core.md":
                    continue
                rel = path.as_posix()[prefix_length:]
                yield path, rel

    def _is_duplicate_of_indexed_record(self, abs_path: Path, rel: str) -> bool:
        """True when this file holds a record already indexed under another path.

        A single record can legitimately exist at two paths: the skill writer
        emits both a canonical file and a ``SKILL.md``, and older layouts left
        a second copy behind. ``file_index`` keeps one path per record, so
        re-indexing the second copy would move the record's canonical path on
        every ``sync()`` pass and the index would never settle.

        A record that *moved* (e.g. promoted into ``memories/staging/``) is not
        a duplicate: its previous file is gone, and the new path must become
        canonical. So the other indexed path only counts as a duplicate while
        its file still exists on disk.
        """
        try:
            text = abs_path.read_text(encoding="utf-8")
            record = MemoryRecord.from_markdown(text, rel_path=rel)
        except Exception:
            return False
        if not record.id:
            return False
        rows = self.conn.execute(
            "SELECT rel_path FROM file_index WHERE memory_id = ? AND rel_path != ?",
            (record.id, rel),
        ).fetchall()
        for row in rows:
            other = Path(self.scope_dir) / row[0]
            if other.is_file():
                return True
        return False

    @staticmethod
    def _redact_record_fields(record: MemoryRecord) -> None:
        """Scrub secrets from every field that reaches disk or the index.

        A manual edit or another concurrent writer can insert cleartext
        secrets into frontmatter values, so the sync/rebuild boundary applies
        the same belt-and-braces redaction before persisting a record.
        """
        record.summary = redact_secrets(record.summary or "")
        record.body = redact_secrets(record.body or "")
        record.entities = [
            redact_secrets(str(entity)) if isinstance(entity, str) else entity
            for entity in (record.entities or [])
        ]
        record.categories = [
            redact_secrets(str(c)) if isinstance(c, str) else c for c in (record.categories or [])
        ]
        if isinstance(record.metadata, dict):
            record.metadata = redact_structure(record.metadata)  # type: ignore[assignment]
        if record.trigger is not None:
            record.trigger = redact_structure(record.trigger)  # type: ignore[assignment]
        record.extra_provenance = redact_structure(list(record.extra_provenance or []))  # type: ignore[assignment]
        record.security_findings = redact_structure(list(record.security_findings or []))  # type: ignore[assignment]
        if record.security_scan is not None:
            record.security_scan = redact_structure(record.security_scan)  # type: ignore[assignment]
        record.revisions = redact_structure(list(record.revisions or []))  # type: ignore[assignment]
        if record.pending_amendment is not None:
            record.pending_amendment = redact_structure(record.pending_amendment)  # type: ignore[assignment]
        record.links = redact_structure(list(record.links or []))  # type: ignore[assignment]
        record.evolution = redact_structure(list(record.evolution or []))  # type: ignore[assignment]

    def _index_markdown_file(
        self,
        abs_path: Path,
        rel: str,
        replace: bool = False,
    ) -> bool:
        """Index one Markdown file. Returns True when a record was written.

        A corrupted or stray file returns False without touching the index;
        ``sync()`` then leaves it alone instead of counting it as a change on
        every pass (which would leave the index permanently non-converged).
        """
        try:
            text = abs_path.read_text(encoding="utf-8")
        except OSError:
            return False
        try:
            record = MemoryRecord.from_markdown(text, rel_path=rel)
        except Exception:
            # A corrupted or stray .md file in memories/ must not crash sync().
            return False
        self._redact_record_fields(record)
        # External Markdown (a git pull, a hand-edited file, or a legacy
        # record) enters the active index through this path. A scanner-positive
        # payload must be quarantined before it can affect retrieval, so the
        # canonical file is rewritten under staging/ with its findings.
        if self._apply_ingress_security(record):
            if record.status == "staged":
                self._quarantine_indexed_file(record, abs_path, rel)
            else:
                # A legacy approval was bound to its current payload; rewrite
                # the canonical file so the binding survives rebuilds.
                self.upsert_record(record)
            return True
        # Re-tokenise if ``record.entities`` is empty so FTS5 has something to
        # search; otherwise trust the persisted frontmatter.
        if not record.entities:
            auto_entities, _ = tokenize_entities_and_terms(f"{record.summary}\n{record.body}")
            record.entities = auto_entities
        prior_graph = self._entity_graph_state(record.id)
        self._replace_db_row(record)
        self._replace_fts_row(record)
        self._replace_file_index_row(record, abs_path)
        self._update_entity_graph(record, prior_graph)
        # Ensure every indexed record has a vector produced by the shared
        # preparation boundary. Legacy/unknown or content-changed rows are
        # recomputed under the current effective space; fresh vectors survive.
        self.refresh_embedding(record)
        return True

    def _apply_ingress_security(self, record: MemoryRecord) -> bool:
        """Apply payload-bound review rules to a record found on disk.

        Returns ``True`` when the record must be persisted again (quarantined,
        a stale approval invalidated, or a legacy approval backfilled).

        - A matching payload-bound approval is left exactly as stored, so
          ordinary telemetry and rebuilds do not restage reviewed content.
        - A meaningful edit invalidates the approval, restages the record and
          records which payload fields changed.
        - Current findings without an approval are quarantined once; a scanner
          version bump deliberately re-scans them.
        """
        approval = (record.security_scan or {}).get("approval")
        if record.status == "archived":
            # Archived records are never eligible; editing one on disk must not
            # resurrect it into staging or active retrieval.
            return False
        if isinstance(approval, dict):
            if payload_approval_matches(record):
                return False
            invalidate_payload_approval(record, "payload-changed")
            record.status = "staged"
            record.security_findings = [finding.to_dict() for finding in scan_record(record)]
            return True
        stored = list(record.security_findings or [])
        if has_current_scan(record):
            if record.status != "staged" and stored:
                # Approval created by the earlier ingress milestone: bind it
                # to the current payload once so unchanged content stays
                # approved through this migration and later rebuilds.
                bind_payload_approval(record)
                return True
            return False
        findings = scan_record(record)
        if not findings:
            return False
        apply_quarantine(record, merge_findings(stored, findings))
        return True

    def _quarantine_indexed_file(self, record: MemoryRecord, abs_path: Path, rel: str) -> None:
        """Persist a quarantined record and remove the original active file.

        For a skill, the exact sibling script moves with the record so no
        active owned ``check.sh`` is orphaned by a combined payload/script
        change. A carry failure is recorded on the record instead of silently
        leaving the script active.
        """
        self.upsert_record(record)
        if record.rel_path and record.rel_path != rel:
            carry_script_on_relocation(self, rel, record)
            if abs_path.is_file():
                with contextlib.suppress(OSError):
                    abs_path.unlink()

    def _row_to_record(self, row: sqlite3.Row | dict[str, Any] | None) -> MemoryRecord:
        if row is None:
            raise ValueError("row is None")
        # ``row`` may be a sqlite3.Row, which is both tuple- and map-like.
        data = {key: row[key] for key in row.keys()}
        return self._record_from_data(data)

    @staticmethod
    def _parse_json_list(raw: Any) -> list[Any]:
        if not raw or raw == "[]":
            return []
        if isinstance(raw, list):
            return raw
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []

    def _record_from_data(self, data: dict[str, Any]) -> MemoryRecord:
        from .models import MemorySource

        trigger = None
        if data.get("trigger_json"):
            try:
                trigger = json.loads(data["trigger_json"])
            except json.JSONDecodeError:
                trigger = None
        source = MemorySource.from_dict(json.loads(data.get("source") or "{}"))
        entities = self._parse_json_list(data.get("entities"))
        categories = self._parse_json_list(data.get("categories"))
        metadata_raw = data.get("metadata")
        metadata: dict[str, Any] = {}
        if isinstance(metadata_raw, str) and metadata_raw and metadata_raw != "{}":
            try:
                parsed_metadata = json.loads(metadata_raw)
            except (TypeError, json.JSONDecodeError):
                parsed_metadata = {}
            if isinstance(parsed_metadata, dict):
                metadata = dict(parsed_metadata)
        elif isinstance(metadata_raw, dict):
            metadata = dict(metadata_raw)
        extra_provenance = [
            item
            for item in self._parse_json_list(data.get("extra_provenance"))
            if isinstance(item, dict)
        ]
        security_findings = [
            item
            for item in self._parse_json_list(data.get("security_findings"))
            if isinstance(item, dict)
        ]
        security_scan_raw = data.get("security_scan")
        security_scan: dict[str, Any] | None = None
        if isinstance(security_scan_raw, str) and security_scan_raw:
            try:
                parsed_scan = json.loads(security_scan_raw)
            except json.JSONDecodeError:
                parsed_scan = None
            if isinstance(parsed_scan, dict):
                security_scan = parsed_scan
        elif isinstance(security_scan_raw, dict):
            security_scan = dict(security_scan_raw)
        revisions = [
            dict(item)
            for item in self._parse_json_list(data.get("revisions"))
            if isinstance(item, dict)
        ]
        links: list[dict[str, Any]] = []
        for item in self._parse_json_list(data.get("links")):
            if isinstance(item, dict):
                links.append(dict(item))
            elif isinstance(item, str):
                links.append({"target": item})
        evolution: list[dict[str, Any]] = []
        for item in self._parse_json_list(data.get("evolution")):
            if isinstance(item, dict):
                evolution.append(dict(item))
            elif isinstance(item, str):
                evolution.append({"target": item})
        pending_raw = data.get("pending_amendment")
        pending_amendment: dict[str, Any] | None = None
        if isinstance(pending_raw, str) and pending_raw:
            try:
                parsed_pending = json.loads(pending_raw)
            except json.JSONDecodeError:
                parsed_pending = None
            if isinstance(parsed_pending, dict):
                pending_amendment = parsed_pending
        elif isinstance(pending_raw, dict):
            pending_amendment = dict(pending_raw)
        return MemoryRecord(
            id=data["id"],
            type=data["type"],
            summary=data["summary"],
            body=data.get("body") or "",
            level=data.get("level", "L1"),
            status=data.get("status", "provisional"),
            scope=data.get("scope", "project"),
            entities=[str(e) for e in entities],
            categories=[str(c) for c in categories],
            metadata=metadata,
            expires_at=data.get("expires_at"),
            source=source,
            created_at=data.get("created_at") or utc_now_iso(),
            last_recalled_at=data.get("last_recalled_at"),
            recall_count=int(data.get("recall_count") or 0),
            ignored_count=int(data.get("ignored_count") or 0),
            supersedes=data.get("supersedes"),
            superseded_by=data.get("superseded_by"),
            ttl_policy=data.get("ttl_policy", "permanent"),
            trigger=trigger,
            success_rate=data.get("success_rate"),
            version=int(data.get("version") or 1),
            extra_provenance=[dict(e) for e in extra_provenance if isinstance(e, dict)],
            security_findings=[dict(e) for e in security_findings if isinstance(e, dict)],
            security_scan=security_scan,
            rel_path=data.get("rel_path"),
            effective_from=data.get("effective_from"),
            effective_to=data.get("effective_to"),
            revisions=revisions,
            pending_amendment=pending_amendment,
            correction_kind=data.get("correction_kind"),
            links=links,
            evolution=evolution,
        )

    @staticmethod
    def _pack_vector(vec: list[float]) -> bytes:
        """Pack a Python list of floats into sqlite-vec's row-major float32 blob."""
        import struct

        return struct.pack(f"{len(vec)}f", *vec)
