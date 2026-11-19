"""Query counting and N+1 detection for scope-store query budgets."""

from __future__ import annotations

import re
import sqlite3
from typing import Any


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
