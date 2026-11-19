"""SQLite connection setup and additive migrations for the scope index."""

from __future__ import annotations

import contextlib
import sqlite3

from . import category_index, memory_links


def configure_connection(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")


def attempt_sqlite_vec(conn: sqlite3.Connection) -> bool:
    """Try to load the ``sqlite-vec`` extension. Falls back cleanly."""
    try:
        import sqlite_vec

        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        return True
    except Exception:
        with contextlib.suppress(Exception):
            conn.enable_load_extension(False)
        return False


def init_schema(conn: sqlite3.Connection, vec_available: bool) -> bool:
    with conn:
        conn.executescript(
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
        if vec_available:
            try:
                dim = 384
                conn.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_memories USING vec0("
                    f"memory_id TEXT PRIMARY KEY, embedding float[{dim}])"
                )
            except sqlite3.OperationalError:
                # Extension loaded but the vec0 module name is not
                # available in this sqlite build; fall back to JSON.
                vec_available = False
        _ensure_security_columns(conn)
        _ensure_vector_columns(conn)
        _ensure_revision_columns(conn)
        _ensure_link_columns(conn)
        _ensure_record_attribute_columns(conn)
        _ensure_category_index(conn)
        memory_links.ensure_memory_links_schema(conn)
    return vec_available


def _ensure_link_columns(conn: sqlite3.Connection) -> None:
    """Additively add authored link/evolution columns to older databases."""
    columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
    additions = {
        "links": "TEXT NOT NULL DEFAULT '[]'",
        "evolution": "TEXT NOT NULL DEFAULT '[]'",
    }
    with conn:
        for name, kind in additions.items():
            if name not in columns:
                # security: allow SQL_FSTRING -- name/kind come from the
                # hardcoded additions dict above, never from user input;
                # SQLite DDL cannot bind identifiers.
                conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}")


def _ensure_category_index(conn: sqlite3.Connection) -> None:
    """Additively create the derived category index on older databases."""
    category_index.ensure_category_index_schema(conn)


def _ensure_record_attribute_columns(conn: sqlite3.Connection) -> None:
    """Additively add categories/metadata/expires_at columns to older DBs."""
    columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
    additions = {
        "categories": "TEXT NOT NULL DEFAULT '[]'",
        "metadata": "TEXT",
        "expires_at": "TEXT",
    }
    with conn:
        for name, kind in additions.items():
            if name not in columns:
                # security: allow SQL_FSTRING -- name/kind come from the
                # hardcoded additions dict above, never from user input;
                # SQLite DDL cannot bind identifiers.
                conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}")


def _ensure_revision_columns(conn: sqlite3.Connection) -> None:
    """Additively add canonical revision/validity columns to older databases.

    The Markdown files remain authoritative; these columns only let the
    derived index answer ``get_record`` without re-reading every file.
    Legacy rows default to no history, no pending proposal, and a validity
    interval that starts at ``created_at``.
    """
    columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
    additions = {
        "effective_from": "TEXT",
        "effective_to": "TEXT",
        "revisions": "TEXT NOT NULL DEFAULT '[]'",
        "pending_amendment": "TEXT",
        "correction_kind": "TEXT",
    }
    with conn:
        for name, kind in additions.items():
            if name not in columns:
                # security: allow SQL_FSTRING -- name/kind come from the
                # hardcoded additions dict above, never from user input;
                # SQLite DDL cannot bind identifiers.
                conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}")


def _ensure_security_columns(conn: sqlite3.Connection) -> None:
    """Additively migrate pre-0.3 databases with the security metadata columns.

    ``CREATE TABLE IF NOT EXISTS`` does not add columns to an existing
    database, so a store created before provenance findings existed must
    be upgraded in place. Defaults keep legacy rows readable without
    rewriting their Markdown.
    """
    columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
    with conn:
        if "security_findings" not in columns:
            conn.execute(
                "ALTER TABLE memories ADD COLUMN security_findings TEXT NOT NULL DEFAULT '[]'"
            )
        if "security_scan" not in columns:
            conn.execute("ALTER TABLE memories ADD COLUMN security_scan TEXT")


def _ensure_vector_columns(conn: sqlite3.Connection) -> None:
    """Additively add effective-space and content-fingerprint metadata.

    Legacy rows keep ``NULL`` space/fingerprint values. They are treated as
    unknown (never comparable) and refreshed by ``refresh_embeddings`` or
    the next sync pass instead of being assumed to match the configured
    provider.
    """
    columns = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(vector_embeddings)").fetchall()
    }
    additions = {
        "space_key": "TEXT",
        "space_json": "TEXT",
        "content_fingerprint": "TEXT",
        "embedded_at": "TEXT",
    }
    with conn:
        for name, kind in additions.items():
            if name not in columns:
                # security: allow SQL_FSTRING -- name/kind come from the
                # hardcoded additions dict above, never from user input;
                # SQLite DDL cannot bind identifiers.
                conn.execute(f"ALTER TABLE vector_embeddings ADD COLUMN {name} {kind}")
