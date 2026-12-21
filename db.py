"""
Shared Postgres/TimescaleDB connection layer for api.py.

Unlike scripts/migration/migrate_to_postgres.py (which exits if no DB is
configured, because it has no other job to do), this module must NEVER
raise on import or make the API unusable when Postgres isn't configured or
isn't reachable — every endpoint that uses it is expected to catch a
connection/query failure and fall back to the existing file-based logic.
Postgres here is a performance/feature upgrade layered on top of a system
that already works without it, not a hard dependency.

Same connection precedence as migrate_to_postgres.py: discrete PGHOST/
PGPORT/PGUSER/PGPASSWORD/PGDATABASE/PGSSLMODE (no URL-encoding pitfalls)
take priority over TSDB_URL as a single connection string.

Usage:
    from db import db_available, get_conn

    if db_available():
        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute("SELECT ...")
                ...
        except Exception:
            logger.warning("Postgres query failed, falling back to file read")
            # fall through to the existing file-based code path
"""

import os
import threading
import time

try:
    import psycopg2
    from psycopg2 import pool as pg_pool
    PSYCOPG2_AVAILABLE = True
except ImportError:
    PSYCOPG2_AVAILABLE = False

DB_URL = os.environ.get("TSDB_URL")
PG_DISCRETE_VARS_SET = (
    os.environ.get("PGHOST") is not None and os.environ.get("PGPASSWORD") is not None
)
CONFIGURED = PSYCOPG2_AVAILABLE and (bool(DB_URL) or PG_DISCRETE_VARS_SET)

_pool = None
_pool_lock = threading.Lock()
_pool_init_failed = False
_pool_failed_at = 0.0
POOL_RETRY_SECONDS = 300   # after a failed start, try again 5 minutes later


def db_available() -> bool:
    """
    Cheap, no-network check: is there anything configured that would even
    let us try to connect? Does NOT verify the DB is actually reachable —
    callers must still handle connection/query failures themselves, since
    a briefly-unreachable DB shouldn't be distinguished from "not
    configured" by callers (both mean "use the file fallback").
    """
    if _pool_init_failed and time.monotonic() - _pool_failed_at < POOL_RETRY_SECONDS:
        return False
    return CONFIGURED


def _get_pool():
    global _pool, _pool_init_failed, _pool_failed_at
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is not None:
            return _pool
        try:
            # Threaded: FastAPI runs these handlers in a thread pool, and
            # SimpleConnectionPool must not be shared between threads.
            if PG_DISCRETE_VARS_SET:
                _pool = pg_pool.ThreadedConnectionPool(minconn=1, maxconn=5)
            else:
                _pool = pg_pool.ThreadedConnectionPool(minconn=1, maxconn=5, dsn=DB_URL)
            _pool_init_failed = False
        except Exception:
            # Pool creation itself failed (bad credentials, unreachable host
            # at startup, etc.) — mark unavailable so db_available() short-
            # circuits future calls instead of retrying a broken pool on
            # every request.
            _pool_init_failed = True
            _pool_failed_at = time.monotonic()
            raise
        return _pool


class _PooledConnection:
    """Context manager: returns the connection to the pool on exit instead
    of closing it, and rolls back on error so a failed query never leaves
    a broken transaction sitting in the pool for the next borrower."""

    def __enter__(self):
        self._pool = _get_pool()
        self._conn = self._pool.getconn()
        return self._conn

    def __exit__(self, exc_type, exc, tb):
        # Roll back whatever is still open (callers commit their own writes),
        # so a read never leaves the connection "idle in transaction".
        try:
            self._conn.rollback()
        except Exception:
            pass
        self._pool.putconn(self._conn)
        return False


def get_conn():
    """Context manager yielding a pooled connection. Raises if not
    configured or if the pool can't be created — callers must wrap in
    try/except and fall back, per the module docstring."""
    if not CONFIGURED:
        raise RuntimeError("No database configured (set TSDB_URL or PGHOST/PGPASSWORD/...)")
    return _PooledConnection()
