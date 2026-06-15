"""
database/connection.py

In-memory SQLite database lifecycle manager.

All state is stored in a single :memory: SQLite connection that persists for
the full lifetime of the FastAPI process. A module-level connection object is
used so that every database/models.py call shares the same in-process store.

Design notes:
  - sqlite3.connect(":memory:", check_same_thread=False) enables multi-thread
    access from FastAPI's async thread pool.
  - Row-factory is set to sqlite3.Row for dict-like access.
  - The `get_db()` function returns the shared connection (no pooling needed
    for an in-memory single-process POC).
"""

import sqlite3
import logging
from typing import Generator

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level singleton connection — lifetime = process lifetime
# ---------------------------------------------------------------------------
_CONNECTION: sqlite3.Connection | None = None


def _build_connection() -> sqlite3.Connection:
    """Create and configure the in-memory SQLite connection."""
    conn = sqlite3.connect(
        ":memory:",
        check_same_thread=False,   # required for FastAPI thread pool
        isolation_level=None,      # autocommit mode for simplicity
    )
    conn.row_factory = sqlite3.Row  # enables dict-like row access
    conn.execute("PRAGMA journal_mode=WAL;")  # better concurrency
    conn.execute("PRAGMA foreign_keys=ON;")
    log.info("[DB] In-memory SQLite connection established.")
    return conn


def get_connection() -> sqlite3.Connection:
    """
    Return the singleton in-memory SQLite connection.

    Raises RuntimeError if called before `init_db()` has been invoked
    (i.e., before the FastAPI lifespan startup hook runs).
    """
    global _CONNECTION
    if _CONNECTION is None:
        raise RuntimeError(
            "Database not initialized. Call init_db() first (FastAPI lifespan startup)."
        )
    return _CONNECTION


def init_db() -> sqlite3.Connection:
    """
    Initialize the singleton connection on application startup.

    Called exactly once from the FastAPI lifespan context manager.
    Idempotent — safe to call multiple times (e.g., in tests).
    """
    global _CONNECTION
    if _CONNECTION is None:
        _CONNECTION = _build_connection()
    return _CONNECTION


def close_db() -> None:
    """Close and discard the in-memory connection on application shutdown."""
    global _CONNECTION
    if _CONNECTION is not None:
        _CONNECTION.close()
        _CONNECTION = None
        log.info("[DB] In-memory SQLite connection closed.")


def get_db() -> Generator[sqlite3.Connection, None, None]:
    """
    FastAPI dependency injector that yields the shared connection.

    Usage::

        @app.get("/example")
        def my_endpoint(db: sqlite3.Connection = Depends(get_db)):
            ...
    """
    yield get_connection()
