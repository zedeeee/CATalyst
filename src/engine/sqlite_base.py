"""
Shared SQLite base engine and query helper utilities for CATalyst.
Provides thread-local connection pooling, lifecycle cleanup, safe schema inspection,
LIKE escaping, and FTS5 MATCH query sanitization.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional, Set, Union

logger = logging.getLogger(__name__)

_VALID_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FTS_PUNCT_RE = re.compile(r'["\'\*\^\:\(\)\{\}\[\]\+\-\~\?\\/\.]+')
_FTS_BOOL_KEYWORDS = frozenset({"AND", "OR", "NOT", "NEAR"})


def escape_like(value: str) -> str:
    """Escape SQLite LIKE wildcard characters (%, _, \\) for use with ESCAPE '\\'."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def build_fts5_query(
    query: str,
    operator: str = "AND",
    *,
    preserve_explicit_or: bool = False,
) -> str:
    """
    Sanitize and format a raw user query into a valid SQLite FTS5 MATCH expression.
    - Strips FTS5 syntax punctuation and boolean keywords (AND/OR/NOT/NEAR).
    - Optionally preserves explicit uppercase ' OR ' disjunctions when requested.
    - Uses quoted prefix matching ("token"*) for each remaining term.
    """
    raw = (query or "").strip()
    if not raw:
        return ""

    if preserve_explicit_or and " OR " in raw:
        parts = [p.strip() for p in raw.split(" OR ") if p.strip()]
        formatted = []
        for part in parts:
            sub = build_fts5_query(part, operator="AND", preserve_explicit_or=False)
            if sub:
                formatted.append(f"({sub})")
        return " OR ".join(formatted)

    op_norm = (operator or "AND").strip().upper()
    if op_norm not in ("AND", "OR"):
        op_norm = "AND"
    joiner = f" {op_norm} "

    cleaned = _FTS_PUNCT_RE.sub(" ", raw)
    tokens = [
        tok.strip()
        for tok in cleaned.split()
        if tok.strip() and tok.strip().upper() not in _FTS_BOOL_KEYWORDS
    ]
    if not tokens:
        return ""
    return joiner.join(f'"{t}"*' for t in tokens)


def has_column(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    """Safely check whether a column exists on a SQLite table using strict identifier validation."""
    if not _VALID_SQL_IDENT_RE.match(table_name or ""):
        raise ValueError(f"Invalid SQL table identifier: {table_name!r}")
    cursor = conn.cursor()
    cursor.execute(f"PRAGMA table_info({table_name})")
    return any(row[1] == column_name for row in cursor.fetchall())


class BaseSQLiteEngine:
    """
    Thread-safe SQLite engine base class with:
    - Thread-local connections tracked in a synchronized registry for deterministic close_all()
    - Automatic busy_timeout=5000 and WAL configuration (gracefully ignored on read-only DBs)
    - Context manager & __del__ cleanup
    - Shared table/column inspection helpers
    """

    def __init__(self, db_path: Union[str, Path]) -> None:
        self.db_path = Path(db_path)
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: Set[sqlite3.Connection] = set()

    def _on_new_connection(self, conn: sqlite3.Connection) -> None:
        """Hook called once whenever a new thread-local connection is created."""
        return None

    def _get_conn(self) -> sqlite3.Connection:
        """Return (or lazily create) the current thread's SQLite connection."""
        conn_instance = getattr(self._local, "conn", None)
        if conn_instance is None:
            conn_instance = sqlite3.connect(self.db_path, check_same_thread=False)
            conn_instance.row_factory = sqlite3.Row
            try:
                conn_instance.execute("PRAGMA busy_timeout=5000")
            except sqlite3.OperationalError:
                pass
            try:
                conn_instance.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                # Read-only databases or restricted filesystems cannot switch journal mode
                pass
            self._local.conn = conn_instance
            with self._conns_lock:
                self._conns.add(conn_instance)
            self._on_new_connection(conn_instance)
        return conn_instance

    @property
    def conn(self) -> sqlite3.Connection:
        """Thread-local SQLite connection property."""
        return self._get_conn()

    def _has_table(
        self,
        table_name: str,
        conn: Optional[sqlite3.Connection] = None,
    ) -> bool:
        """Check if a table exists in the SQLite database."""
        target_conn = conn or self._get_conn()
        cursor = target_conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        return cursor.fetchone() is not None

    def _has_column(
        self,
        first: Union[sqlite3.Connection, str],
        second: str,
        third: Optional[Union[str, sqlite3.Connection]] = None,
    ) -> bool:
        """
        Check if a column exists on a SQLite table with identifier whitelist validation.
        Supports both signatures:
        - _has_column(conn, table_name, column_name)
        - _has_column(table_name, column_name, conn=None)
        """
        if isinstance(first, sqlite3.Connection):
            if not isinstance(third, str):
                raise TypeError("_has_column(conn, table_name, column_name) requires column_name: str")
            return has_column(first, second, third)
        target_conn = third if isinstance(third, sqlite3.Connection) else self._get_conn()
        return has_column(target_conn, first, second)

    def close(self) -> None:
        """Close the current thread's SQLite connection."""
        local = getattr(self, "_local", None)
        conn_instance = getattr(local, "conn", None) if local is not None else None
        if conn_instance is not None:
            conns_lock = getattr(self, "_conns_lock", None)
            if conns_lock is not None:
                with conns_lock:
                    self._conns.discard(conn_instance)
            try:
                conn_instance.close()
            except Exception:
                pass
            local.conn = None

    def close_all(self) -> None:
        """Close all tracked thread-local SQLite connections."""
        conns_lock = getattr(self, "_conns_lock", None)
        if conns_lock is not None:
            with conns_lock:
                conns = list(self._conns)
                self._conns.clear()
            for c in conns:
                try:
                    c.close()
                except Exception:
                    pass
        local = getattr(self, "_local", None)
        if local is not None:
            local.conn = None

    def __enter__(self) -> "BaseSQLiteEngine":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close_all()

    def __del__(self) -> None:
        self.close_all()
