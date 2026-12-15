"""
Database Connection Factory — PostgreSQL-only

Provides pooled PostgreSQL connections via Cloud SQL Auth Proxy or direct TCP.
All 4 agent databases live in a single Cloud SQL instance.

Usage:
    from db.connection import get_connection, ConnectionManager

    conn = get_connection("om")
    rows = conn.execute("SELECT * FROM incident_tracker").fetchall()
    conn.close()

    # Context manager (auto-commits on clean exit, rolls back on exception)
    with get_connection("ar") as conn:
        conn.execute("INSERT INTO ... VALUES (%s)", (...,))

    # Shutdown all pools on app teardown
    from db.connection import shutdown_pool
    shutdown_pool()
"""

import os
import structlog
from pathlib import Path
from typing import Optional, Any

# Auto-load .env when running locally (Cloud Run sets env vars natively)
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logger = structlog.get_logger(__name__)

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor  # noqa: F401 — availability probe
    from psycopg2 import pool as pg_pool
    PSYCOPG2_AVAILABLE = True
except ImportError:
    PSYCOPG2_AVAILABLE = False
    pg_pool = None

# ── DB name map: module → Cloud SQL database name ────────────────────────────
_DB_NAME_MAP = {
    "om":             "om_db",
    "ar":             "ar_db",
    "ap":             "ap_db",
    "office_manager": "office_manager_db",
    "finance":        "finance_db",
}

# ── Connection pools (one per DSN so each database gets its own pool) ─────────
_pools: dict = {}                # DSN → ThreadedConnectionPool
_pool_max: int = int(os.environ.get("DB_POOL_MAX", "5"))

class CompatibleConnection:
    """
    Wraps a psycopg2 connection with a sqlite3-compatible execute() interface.

    NOTE (A5): agent SQL targets the sqlite3 COMPATIBILITY dialect — the
    ``?``/``:name`` placeholder conversion in ``_convert_sql`` (and its guard
    tests in tests/unit/test_convert_sql.py) is the single authority on what
    the compatibility dialect accepts; do not write raw Postgres-only SQL into
    agent scripts.

    Allows agent scripts written for sqlite3 to work with psycopg2 unmodified:
    - conn.execute(sql, params)  — creates internal RealDictCursor, returns it
    - ? placeholders auto-converted to %s (skips content inside string literals)
    - :named placeholders auto-converted to %(name)s
    - row["column"] access works (RealDictCursor)
    - conn.commit() / rollback() / close() delegate to the underlying pg connection
    - Context manager support (with conn: ...)
    - If a pool reference is provided, close() returns the connection to the pool
      instead of closing it.
    """

    def __init__(self, pg_conn, pool_ref=None):
        self._conn = pg_conn
        self._pool = pool_ref  # ThreadedConnectionPool or None

    @staticmethod
    def _convert_sql(sql: str) -> str:
        """Convert sqlite3-style placeholders to psycopg2 style.

        ?  → %s   (but NOT inside single-quoted string literals,
                   double-quoted identifiers, or dollar-quoted bodies)
        :name → %(name)s  (but not :: which is PostgreSQL type cast,
                           and NOT inside any quoted region)
        %  → %%   inside quoted regions only (psycopg2 must not treat a
                   literal % — e.g. a LIKE pattern — as a format specifier)

        Quoted-region handling (A2 guard-tested): SQL-standard '' escapes AND
        backslash \' escapes inside single quotes; double-quoted identifiers
        (a "?" there is part of the identifier); dollar-quoted bodies
        ($$...$$ and $tag$...$tag$). Everything outside quotes keeps the
        sqlite3 → psycopg2 placeholder conversion.
        """
        import re
        # :name must be rewritten in the same quote-aware scan as ? — a
        # trailing regex pass over the whole string rewrote colons inside
        # literals too ('api:2026-…' → 'api%(2026)s-…'), which surfaces as an
        # opaque psycopg2 TypeError at execute time.
        named_re = re.compile(r':(\w+)')
        result = []
        i = 0
        while i < len(sql):
            ch = sql[i]
            # Double-quoted identifier — a ?/: inside is identifier content.
            if ch == '"':
                result.append(ch)
                i += 1
                while i < len(sql):
                    if sql[i] == '%':
                        result.append('%%')  # keep psycopg2 from parsing it
                        i += 1
                        continue
                    result.append(sql[i])
                    if sql[i] == '"':
                        i += 1
                        if i < len(sql) and sql[i] == '"':   # "" escaped quote
                            result.append(sql[i])
                            i += 1
                            continue
                        break
                    i += 1
                continue
            # Dollar-quoted body — $$...$$ or $tag$...$tag$.
            if ch == '$':
                m = re.match(r'\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$', sql[i:])
                if m:
                    tag = m.group(0)
                    result.append(tag)
                    i += len(tag)
                    end = sql.find(tag, i)
                    if end == -1:
                        result.append(sql[i:])
                        i = len(sql)
                    else:
                        body = sql[i:end].replace('%', '%%')
                        result.append(body + tag)
                        i = end + len(tag)
                    continue
                result.append(ch)
                i += 1
                continue
            if ch == "'":
                # Copy everything inside single quotes, but escape % → %%
                # so psycopg2 doesn't interpret literal % as a format specifier
                result.append(ch)
                i += 1
                while i < len(sql):
                    c = sql[i]
                    if c == '%':
                        result.append('%%')  # escape for psycopg2
                        i += 1
                        continue
                    if c == '\\':
                        # backslash-escaped next char (\\' is an escaped quote)
                        result.append(c)
                        if i + 1 < len(sql):
                            result.append(sql[i + 1])
                            i += 2
                        else:
                            i += 1
                        continue
                    result.append(c)
                    if c == "'":
                        i += 1
                        # '' is an escaped quote inside the string
                        if i < len(sql) and sql[i] == "'":
                            result.append(sql[i])
                            i += 1
                            continue
                        break
                    i += 1
                continue
            if ch == '?':
                result.append('%s')
                i += 1
                continue
            if ch == ':':
                if i + 1 < len(sql) and sql[i + 1] == ':':
                    result.append('::')  # PostgreSQL type cast
                    i += 2
                    continue
                m = named_re.match(sql, i)
                if m:
                    result.append(f'%({m.group(1)})s')
                    i = m.end()
                else:
                    result.append(':')
                    i += 1
                continue
            result.append(ch)
            i += 1

        return ''.join(result)

    def execute(self, sql: str, params=None):
        from psycopg2.extras import RealDictCursor
        cur = self._conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(self._convert_sql(sql), params or ())
        return cur

    def executemany(self, sql: str, params_list):
        from psycopg2.extras import RealDictCursor
        cur = self._conn.cursor(cursor_factory=RealDictCursor)
        cur.executemany(self._convert_sql(sql), params_list)
        return cur

    def cursor(self, cursor_factory=None):
        """Return a cursor. Defaults to RealDictCursor for dict-row consistency."""
        if cursor_factory is None:
            from psycopg2.extras import RealDictCursor
            cursor_factory = RealDictCursor
        return self._conn.cursor(cursor_factory=cursor_factory)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        """Close connection or return it to the pool."""
        if self._pool is not None:
            try:
                self._pool.putconn(self._conn)
            except Exception:
                pass
        else:
            self._conn.close()

    @property
    def closed(self):
        """True if the underlying connection is closed."""
        return self._conn.closed

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.commit()
        elif not self._conn.closed:
            # A rollback that fails must not replace the error that got us
            # here. Rolling back a connection the server already dropped
            # raised "InterfaceError: connection already closed" from inside
            # the handler, and that — not "server closed the connection
            # unexpectedly" — is what the dashboard logged (2026-12-08).
            try:
                self.rollback()
            except Exception as rb_exc:  # noqa: BLE001
                logger.warning("rollback after %s failed: %s", exc_type.__name__, rb_exc)
        self.close()

class _SQLiteCompatConnection:
    """Wraps an sqlite3 connection, converting %s placeholders to ? for compatibility.

    The dashboard code uses %s (psycopg2-style) placeholders in SQL queries.
    This wrapper converts them transparently so the same code works with SQLite.
    """

    def __init__(self, sqlite_conn):
        self._conn = sqlite_conn

    @staticmethod
    def _convert_sql(sql: str) -> str:
        """Convert PostgreSQL SQL to SQLite-compatible SQL."""
        import re

        # 1. Remove ::text, ::integer, ::numeric type casts
        converted = re.sub(r'::\w+', '', sql)

        # 2. Convert %(name)s → ? (positional)
        converted = re.sub(r'%\(\w+\)s', '?', converted)

        # 3. Convert bare %s → ?
        converted = converted.replace('%s', '?')

        # 4. Handle %% → % (escaped percent)
        converted = converted.replace('%%', '%')

        # 5. Convert CURRENT_DATE → date('now')
        converted = converted.replace('CURRENT_DATE', "date('now')")

        # 6. Convert DISTINCT ON (col) → remove (SQLite doesn't support it)
        converted = re.sub(
            r'SELECT\s+DISTINCT\s+ON\s*\([^)]+\)\s*',
            'SELECT ',
            converted,
            flags=re.IGNORECASE
        )

        # 7. Convert TRUE/FALSE → 1/0
        converted = re.sub(r'\bTRUE\b', '1', converted, flags=re.IGNORECASE)
        converted = re.sub(r'\bFALSE\b', '0', converted, flags=re.IGNORECASE)

        # 8. Convert ILIKE → LIKE (SQLite LIKE is case-insensitive for ASCII)
        converted = converted.replace('ILIKE', 'LIKE')

        return converted

    @staticmethod
    def _convert_params(params):
        """Convert dict params to tuple for %(name)s placeholders."""
        if isinstance(params, dict):
            return tuple(params.values())
        return params

    def execute(self, sql: str, params=None):
        converted_sql = self._convert_sql(sql)
        if params is not None:
            params = self._convert_params(params)
            return self._conn.execute(converted_sql, params)
        return self._conn.execute(converted_sql)

    def executemany(self, sql: str, params_list):
        converted_sql = self._convert_sql(sql)
        return self._conn.executemany(converted_sql, params_list)

    def cursor(self, **kwargs):
        return self._conn.cursor()

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    @property
    def closed(self):
        return False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        self.close()

class ConnectionType:
    """Database connection type — kept for import backward-compatibility."""
    POSTGRESQL = "postgresql"

# The host port the production Cloud SQL Auth Proxy listens on
# (scripts/cloud-sql-proxy.py). Deliberately NOT 5432, Postgres's default, so
# that nothing reaches production by defaulting to it; a caller that means
# production asks for this port by name. Override: SIPP_PROXY_PORT.
CLOUD_SQL_PROXY_PORT_DEFAULT = 15432


def cloud_sql_proxy_port() -> int:
    """The port the production Cloud SQL proxy listens on (see above)."""
    return int((os.environ.get("SIPP_PROXY_PORT") or "").strip()
               or CLOUD_SQL_PROXY_PORT_DEFAULT)


def require_db_port() -> str:
    """``DB_PORT`` from the environment, or a RuntimeError naming the choices.

    There is no default: 127.0.0.1:5432 is not "the local database" on a
    workstation that may run the production proxy, the DR copy (15433) and
    the test stack (15434) side by side.
    """
    port = (os.environ.get("DB_PORT") or "").strip()
    if not port:
        raise RuntimeError(
            "DB_PORT is not set, and a TCP DB_HOST has no default port. "
            "Set it to the database you mean: 15433 local DR copy, 15434 test "
            f"stack, {cloud_sql_proxy_port()} production (through "
            "scripts/cloud-sql-proxy.py), 5432 inside docker compose.")
    return port


def _get_postgres_dsn(module: str) -> str:
    """
    Get PostgreSQL connection string for a module.

    Reads from environment variables (standard for GCP Cloud SQL):
    - DB_HOST: Cloud SQL connection name or IP
    - DB_PORT: Port — REQUIRED for a TCP host (require_db_port); a Unix
      socket host keeps 5432
    - DB_USER: Database user
    - DB_PASSWORD: Database password

    Args:
        module: Module name (e.g., "om", "ar", "ap", "office_manager").

    Returns:
        PostgreSQL DSN string.
    """
    host = os.environ.get("DB_HOST", "localhost")
    # A Unix socket (Cloud Run's /cloudsql/...) ignores the port, so 5432 is
    # harmless there. A TCP host must NAME its port: the silent 5432 default
    # pointed every host-side tool without DB_PORT at whatever listened on
    # 127.0.0.1:5432 — for weeks that was a production Cloud SQL proxy, and
    # tools carrying the test-stack password failed to log in to PRODUCTION
    # (2026-11-09 .. 12-08). A correct password would have let them in.
    port = os.environ.get("DB_PORT", "5432") if host.startswith("/") else require_db_port()
    user = os.environ.get("DB_USER", "sipp_app")
    password = os.environ.get("DB_PASSWORD", "")

    # Database name: use explicit map, then env var, then bare module name
    db_name_env = f"DB_NAME_{module.upper().replace('-', '_')}"
    database = _DB_NAME_MAP.get(module, os.environ.get(db_name_env, module))

    # Determine SSL mode:
    #   - explicit DB_SSLMODE env var wins
    #   - Unix socket, localhost, 127.0.0.1, or single-label Docker hostnames → no SSL
    #   - everything else (Cloud SQL IP/FQDN) → require
    sslmode = os.environ.get("DB_SSLMODE", "")
    if not sslmode:
        no_ssl = host.startswith("/") or host in ("127.0.0.1", "localhost") or "." not in host
        sslmode = "disable" if no_ssl else "require"
    ssl_suffix = f" sslmode={sslmode}" if sslmode else ""
    return f"host={host} port={port} user={user} password={password} dbname={database}{ssl_suffix}"

# Cloud SQL's smallest tier allows 25 connections. Jobs that start together
# (a schedule cluster, or a manual sweep) can briefly exhaust them; Postgres
# answers "remaining connection slots are reserved" / "too many clients", which
# is transient — a neighbour finishing frees a slot within seconds. Measured
# 2026-11-10: 13 concurrent jobs, three crashed on this with no retry, and one
# carried on after the pool failed to build.
_SLOT_ERRORS = ("remaining connection slots are reserved", "too many clients",
                "sorry, too many clients")
_CONNECT_RETRY_DELAYS = (2, 4, 8, 16)          # ~30 s in all


def _is_slot_exhaustion(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(s in text for s in _SLOT_ERRORS)


def _with_slot_retry(fn, what: str, sleep=None):
    """Call ``fn``; on connection-slot exhaustion wait and retry, then raise."""
    import time as _time
    sleep = sleep or _time.sleep
    for delay in (*_CONNECT_RETRY_DELAYS, None):
        try:
            return fn()
        except Exception as exc:
            if delay is None or not _is_slot_exhaustion(exc):
                raise
            logger.warning("%s: database connection slots exhausted; retrying in %ds",
                           what, delay)
            sleep(delay)


def _init_pool(dsn: str):
    """Initialize a per-DSN connection pool (lazy, once per database)."""
    global _pools
    if dsn in _pools:
        return
    if not PSYCOPG2_AVAILABLE or pg_pool is None:
        return
    try:
        _pools[dsn] = _with_slot_retry(
            lambda: pg_pool.ThreadedConnectionPool(minconn=1, maxconn=_pool_max, dsn=dsn),
            "connection pool")
        logger.info("Connection pool initialized for dsn=%s (max=%d)", dsn[:40], _pool_max)
    except Exception as exc:
        logger.warning("Failed to create connection pool: %s", exc)

def shutdown_pool():
    """Close all pooled connections. Call on app teardown."""
    global _pools
    for dsn, pool in list(_pools.items()):
        try:
            pool.closeall()
            logger.info("Connection pool closed for dsn=%s", dsn[:40])
        except Exception:
            pass
    _pools.clear()

def is_unavailable_error(exc: BaseException) -> bool:
    """True when `exc` means "no database to talk to", not "the write is wrong".

    Best-effort writers (the audit logs) must stay quiet when a workstation
    simply has no database up, and stay LOUD for a broken statement — schema
    drift, a bad column, a type mismatch. Logging both at ERROR with a full
    traceback trains the reader to skim past the one that matters: a host
    shell that sourced the compose env file (DB_HOST=postgres, resolvable only
    on the compose network) printed a traceback that read as a failed run
    while the command had in fact succeeded.

    The two shapes both originate here, which is why the predicate does too:
      * psycopg2.OperationalError — cannot connect (host unresolvable, port
        closed, server down, auth refused).
      * RuntimeError("SQLite database not found: ...") — the DB_HOST-unset
        fallback with no seeded file.
    """
    if PSYCOPG2_AVAILABLE and isinstance(exc, psycopg2.OperationalError):
        return True
    return isinstance(exc, RuntimeError) and "SQLite database not found" in str(exc)


def _is_alive(pg_conn) -> bool:
    """True when ``pg_conn`` answers a query: one round trip, no transaction.

    psycopg2's ``autocommit`` is client-side state, so flipping it costs
    nothing and keeps ``SELECT 1`` from opening a transaction that would
    need a second round trip to end. A connection the pool hands out is idle
    (``putconn`` rolls back), so the flip is legal; anything that raises
    means the connection is not usable and is reported dead.
    """
    if pg_conn.closed:
        return False
    try:
        prev = pg_conn.autocommit
        pg_conn.autocommit = True
        try:
            with pg_conn.cursor() as cur:
                cur.execute("SELECT 1")
        finally:
            if not pg_conn.closed:
                pg_conn.autocommit = prev
        return True
    except Exception:  # noqa: BLE001
        return False


def get_connection(module: str, conn_type=None, base_dir=None, fallback=False) -> Any:
    """Return a database connection for the given module.

    When DB_HOST is set → PostgreSQL (pooled).
    When DB_HOST is unset → SQLite fallback (local development / testing).

    conn_type, base_dir, and fallback are accepted but ignored for backwards compatibility.
    """
    if not os.environ.get("DB_HOST"):
        # ── SQLite fallback ────────────────────────────────────────
        db_name = _DB_NAME_MAP.get(module, module)
        db_path = Path(__file__).parent / f"{db_name}.db"
        if not db_path.exists():
            raise RuntimeError(
                f"SQLite database not found: {db_path}\n"
                f"Run: python tests/seed-test-data.py"
            )
        import sqlite3
        raw_conn = sqlite3.connect(str(db_path))
        raw_conn.row_factory = sqlite3.Row
        raw_conn.execute("PRAGMA journal_mode=WAL")
        raw_conn.execute("PRAGMA foreign_keys=ON")
        return _SQLiteCompatConnection(raw_conn)
        # ── end SQLite fallback ────────────────────────────────────

    if not PSYCOPG2_AVAILABLE:
        raise ImportError(
            "psycopg2 package not installed. "
            "Install with: pip install psycopg2-binary"
        )

    dsn = _get_postgres_dsn(module)

    # Try per-DSN pool first
    try:
        _init_pool(dsn)
    except Exception:
        pass

    if dsn in _pools:
        try:
            # The pool keeps an idle connection between requests and never
            # checks it. Cloud SQL drops idle connections (and a Cloud Run
            # instance is frozen between requests), so the next checkout got
            # a dead one and the request failed on its first query
            # (2026-12-08: /api/run-configs, auth.load_user_by_id). Ping at
            # checkout and replace what does not answer; a discard leaves the
            # pool with nothing idle, so the next getconn opens a fresh
            # connection and this ends within maxconn + 1 tries.
            for _attempt in range(_pool_max + 1):
                pg_conn = _with_slot_retry(_pools[dsn].getconn, f"getconn '{module}'")
                if _is_alive(pg_conn):
                    return CompatibleConnection(pg_conn, pool_ref=_pools[dsn])
                logger.info("Discarding a dead pooled connection for '%s'", module)
                _pools[dsn].putconn(pg_conn, close=True)
            raise psycopg2.OperationalError(
                f"no live database connection for '{module}' after "
                f"{_pool_max + 1} attempts")
        except Exception as exc:
            logger.warning("Pool getconn failed for '%s': %s", module, exc)
            raise

    # Direct connection (no pool available)
    pg_conn = _with_slot_retry(lambda: psycopg2.connect(dsn), f"connect '{module}'")
    pg_conn.autocommit = False
    return CompatibleConnection(pg_conn)

class ConnectionManager:
    """
    Context manager for database connections with automatic cleanup.

    Usage:
        with ConnectionManager("om") as conn:
            rows = conn.execute("SELECT * FROM incidents").fetchall()
    """

    def __init__(self, module: str, conn_type=None, base_dir=None, fallback=False):
        self.module = module
        self._connection = None

    def __enter__(self):
        self._connection = get_connection(self.module)
        return self._connection

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._connection:
            if exc_type is None:
                self._connection.commit()
            else:
                self._connection.rollback()
            self._connection.close()

def create_tables_from_sql(conn: Any, schema_sql: str):
    """
    Create database tables from SQL schema string.

    Uses conn.execute() for CompatibleConnection to ensure placeholder
    conversion is applied.

    Args:
        conn: Database connection (CompatibleConnection).
        schema_sql: SQL DDL statements.
    """
    statements = [s.strip() for s in schema_sql.split(';') if s.strip()]

    for statement in statements:
        if statement:
            try:
                conn.execute(statement)
            except Exception as e:
                print(f"Warning: Failed to execute statement: {e}")

    conn.commit()

# Convenience functions for common patterns

def fetch_all(conn: Any, query: str, params: Optional[tuple] = None) -> list:
    """Execute query and return all results as list of dicts."""
    return list(conn.execute(query, params).fetchall())

def fetch_one(conn: Any, query: str, params: Optional[tuple] = None) -> Optional[dict]:
    """Execute query and return first result as dict, or None."""
    return conn.execute(query, params).fetchone()

def execute(conn: Any, query: str, params: Optional[tuple] = None) -> None:
    """Execute query (INSERT, UPDATE, DELETE) and commit."""
    conn.execute(query, params)
    conn.commit()