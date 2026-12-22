import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from psycopg2.pool import ThreadedConnectionPool

    PSYCOPG2_AVAILABLE = True
except ImportError:
    psycopg2 = None
    RealDictCursor = None
    ThreadedConnectionPool = None
    PSYCOPG2_AVAILABLE = False


class DatabaseEngine:
    """Database connection manager supporting PostgreSQL (pooled, zero per-query ping) and SQLite."""

    def __init__(
        self,
        db_path: str = "data/tracker.db",
        force_sqlite: bool = False,
        database_url: Optional[str] = None,
    ):
        if force_sqlite:
            raw_url = None
        elif database_url:
            raw_url = database_url
        elif db_path != "data/tracker.db" and os.environ.get("JOB_HELPER_DB") != db_path:
            # Caller explicitly passed a custom db_path (e.g., in unit tests).
            raw_url = None
        else:
            raw_url = os.getenv("DATABASE_URL")

        if raw_url and (raw_url.startswith("postgres://") or raw_url.startswith("postgresql://")):
            if not PSYCOPG2_AVAILABLE:
                raise RuntimeError("psycopg2 is required to connect to PostgreSQL / Neon.")
            if raw_url.startswith("postgres://"):
                raw_url = raw_url.replace("postgres://", "postgresql://", 1)
            self.database_url: Optional[str] = raw_url
            self.is_postgres: bool = True
            self.db_path: Optional[str] = None
            try:
                self.pool = ThreadedConnectionPool(minconn=1, maxconn=10, dsn=self.database_url)
            except Exception as e:
                print(
                    f"[WARN] Failed to initialize ThreadedConnectionPool: {e}, "
                    "falling back to direct connections."
                )
                self.pool = None
        else:
            self.database_url = None
            self.is_postgres = False
            self.pool = None
            self.db_path = db_path
            if db_path != ":memory:":
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
                init_conn = sqlite3.connect(self.db_path, timeout=30.0)
                try:
                    init_conn.execute("PRAGMA busy_timeout = 30000;")
                    init_conn.execute("PRAGMA journal_mode = WAL;")
                finally:
                    init_conn.close()

    @contextmanager
    def cursor(self):
        if self.is_postgres:
            if self.pool:
                conn = self.pool.getconn()
                if getattr(conn, "closed", 0):
                    try:
                        self.pool.putconn(conn, close=True)
                    except Exception:
                        pass
                    conn = psycopg2.connect(self.database_url)
                    try:
                        with conn:
                            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                                yield cur
                    finally:
                        conn.close()
                    return

                discarded = False
                try:
                    with conn:
                        with conn.cursor(cursor_factory=RealDictCursor) as cur:
                            yield cur
                except (psycopg2.OperationalError, psycopg2.InterfaceError):
                    discarded = True
                    try:
                        self.pool.putconn(conn, close=True)
                    except Exception:
                        pass
                    raise
                finally:
                    if not discarded:
                        try:
                            if getattr(conn, "closed", 0):
                                self.pool.putconn(conn, close=True)
                            else:
                                self.pool.putconn(conn)
                        except Exception:
                            pass
            else:
                conn = psycopg2.connect(self.database_url)
                try:
                    with conn:
                        with conn.cursor(cursor_factory=RealDictCursor) as cur:
                            yield cur
                finally:
                    conn.close()
        else:
            conn = sqlite3.connect(self.db_path, timeout=30.0)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout = 30000;")
                conn.execute("PRAGMA foreign_keys = ON;")
                with conn:
                    cur = conn.cursor()
                    yield cur
            finally:
                conn.close()

    @contextmanager
    def immediate_cursor(self):
        """Yields a cursor inside BEGIN IMMEDIATE for SQLite or a standard cursor for PostgreSQL."""
        if self.is_postgres:
            with self.cursor() as cur:
                yield cur
            return

        conn = sqlite3.connect(self.db_path, timeout=30.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.isolation_level = None
            conn.execute("PRAGMA busy_timeout = 30000;")
            conn.execute("PRAGMA foreign_keys = ON;")
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
                cur.execute("COMMIT")
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            conn.close()

    def format_sql(self, sql: str) -> str:
        if self.is_postgres:
            return sql.replace("%", "%%").replace("?", "%s")
        return sql

    def close(self) -> None:
        if self.is_postgres and self.pool:
            try:
                self.pool.closeall()
            except Exception:
                pass
