import sqlite3
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from backend.db.engine import DatabaseEngine
from backend.db.migrate import (
    downgrade_migrations,
    get_sqlalchemy_url,
    run_migrations,
)

BASELINE_TABLES = {
    "users",
    "applications",
    "resumes",
    "attachments",
    "auth_tokens",
    "settings",
    "user_settings",
    "provider_profiles",
    "rate_limits",
    "resource_leases",
}

VAULT_TABLES = {
    "vault_sources",
    "vault_contact_profile",
    "vault_entries",
    "vault_facts",
    "vault_fact_alternatives",
    "vault_fact_sources",
}

BASELINE_INDEXES = {
    "idx_resumes_user_id",
    "idx_applications_user_id",
    "idx_applications_user_canonical_url",
    "idx_attachments_user_id",
    "idx_provider_profiles_user_id",
    "idx_auth_tokens_hash",
    "idx_users_google_sub",
    "idx_resource_leases_user_kind",
    "idx_resource_leases_expires",
}

VAULT_INDEXES = {
    "idx_vault_sources_user_id",
    "idx_vault_entries_user_id",
    "idx_vault_facts_user_id",
    "idx_vault_facts_entry_id",
    "idx_vault_facts_user_dedup",
    "idx_vault_fact_alternatives_fact_id",
    "idx_vault_fact_sources_alt_id",
    "idx_vault_fact_sources_source_id",
}


def _sqlite_objects(db_path: Path):
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        return tables, indexes, version
    finally:
        conn.close()


def _table_columns(db_path: Path, table: str):
    conn = sqlite3.connect(str(db_path))
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    finally:
        conn.close()


def _foreign_keys(db_path: Path, table: str):
    conn = sqlite3.connect(str(db_path))
    try:
        return [
            (row[2], row[3], row[4], row[6])
            for row in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
        ]
    finally:
        conn.close()


def test_get_sqlalchemy_url_normalization(tmp_path):
    assert (
        get_sqlalchemy_url(database_url="postgres://user:pass@localhost:5432/db")
        == "postgresql://user:pass@localhost:5432/db"
    )
    assert (
        get_sqlalchemy_url(database_url="postgresql://user:pass@localhost:5432/db")
        == "postgresql://user:pass@localhost:5432/db"
    )
    assert (
        get_sqlalchemy_url(database_url="postgresql+psycopg2://user:pass@localhost:5432/db")
        == "postgresql+psycopg2://user:pass@localhost:5432/db"
    )
    assert (
        get_sqlalchemy_url(database_url="postgresql+asyncpg://user:pass@localhost:5432/db")
        == "postgresql+asyncpg://user:pass@localhost:5432/db"
    )
    db_file = tmp_path / "nested" / "app.db"
    assert get_sqlalchemy_url(db_path=str(db_file)) == f"sqlite:///{db_file.resolve().as_posix()}"
    assert get_sqlalchemy_url(db_path=":memory:") == "sqlite:///:memory:"


def test_upgrade_head_creates_all_tables_columns_indexes_and_fks(tmp_path):
    db_path = tmp_path / "fresh.db"
    run_migrations(db_path=str(db_path), revision="head")

    tables, indexes, version = _sqlite_objects(db_path)
    assert version == "0002_v3_fact_vault"
    assert BASELINE_TABLES.issubset(tables)
    assert VAULT_TABLES.issubset(tables)
    assert BASELINE_INDEXES.issubset(indexes)
    assert VAULT_INDEXES.issubset(indexes)

    app_cols = _table_columns(db_path, "applications")
    assert "canonical_url" in app_cols
    assert "user_id" in app_cols

    assert _table_columns(db_path, "vault_sources") == {
        "id",
        "user_id",
        "name",
        "attachment_id",
        "raw_text",
        "extraction_warnings_json",
        "import_status",
        "completed_batches",
        "total_batches",
        "created_at",
        "updated_at",
    }
    assert _table_columns(db_path, "vault_contact_profile") == {
        "user_id",
        "full_name",
        "phone",
        "email",
        "location",
        "work_authorization",
        "linkedin_url",
        "github_url",
        "portfolio_url",
        "updated_at",
    }
    assert _table_columns(db_path, "vault_entries") == {
        "id",
        "user_id",
        "kind",
        "title",
        "organization",
        "location",
        "start_date",
        "end_date",
        "is_current",
        "project_url",
        "sort_order",
        "created_at",
        "updated_at",
    }
    assert _table_columns(db_path, "vault_facts") == {
        "id",
        "user_id",
        "entry_id",
        "kind",
        "dedup_key",
        "status",
        "chosen_alternative_id",
        "exclusion_note",
        "created_at",
        "updated_at",
    }
    assert _table_columns(db_path, "vault_fact_alternatives") == {
        "id",
        "fact_id",
        "value_text",
        "created_at",
    }
    assert _table_columns(db_path, "vault_fact_sources") == {
        "id",
        "alternative_id",
        "source_kind",
        "vault_source_id",
        "quote_text",
        "block_index",
    }

    assert ("users", "user_id", "id", "CASCADE") in _foreign_keys(db_path, "vault_sources")
    assert ("attachments", "attachment_id", "id", "SET NULL") in _foreign_keys(db_path, "vault_sources")
    assert ("users", "user_id", "id", "CASCADE") in _foreign_keys(db_path, "vault_contact_profile")
    assert ("users", "user_id", "id", "CASCADE") in _foreign_keys(db_path, "vault_entries")
    assert ("users", "user_id", "id", "CASCADE") in _foreign_keys(db_path, "vault_facts")
    assert ("vault_entries", "entry_id", "id", "CASCADE") in _foreign_keys(db_path, "vault_facts")
    assert ("vault_facts", "fact_id", "id", "CASCADE") in _foreign_keys(db_path, "vault_fact_alternatives")
    assert ("vault_fact_alternatives", "alternative_id", "id", "CASCADE") in _foreign_keys(
        db_path, "vault_fact_sources"
    )
    assert ("vault_sources", "vault_source_id", "id", "SET NULL") in _foreign_keys(
        db_path, "vault_fact_sources"
    )


def test_downgrade_and_reupgrade_0002(tmp_path):
    db_path = tmp_path / "cycle.db"
    run_migrations(db_path=str(db_path), revision="head")

    downgrade_migrations(db_path=str(db_path), revision="0001_baseline_and_indexes")
    tables, indexes, version = _sqlite_objects(db_path)
    assert version == "0001_baseline_and_indexes"
    assert BASELINE_TABLES.issubset(tables)
    assert VAULT_TABLES.isdisjoint(tables)
    assert BASELINE_INDEXES.issubset(indexes)
    assert VAULT_INDEXES.isdisjoint(indexes)

    run_migrations(db_path=str(db_path), revision="head")
    tables, indexes, version = _sqlite_objects(db_path)
    assert version == "0002_v3_fact_vault"
    assert VAULT_TABLES.issubset(tables)
    assert VAULT_INDEXES.issubset(indexes)


def test_idempotent_upgrade_on_legacy_sqlite_db_with_existing_rows(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE users (
                id TEXT PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                hashed_password TEXT,
                name TEXT NOT NULL,
                avatar_url TEXT,
                provider TEXT NOT NULL DEFAULT 'email',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE applications (
                id TEXT PRIMARY KEY,
                company TEXT NOT NULL,
                role TEXT NOT NULL,
                status TEXT NOT NULL,
                location TEXT,
                salary TEXT,
                url TEXT,
                required_skills TEXT,
                ats_keywords TEXT,
                date_added TEXT NOT NULL,
                application_date TEXT,
                follow_up_date TEXT,
                notes TEXT,
                best_resume_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE resumes (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE attachments (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                storage_backend TEXT NOT NULL,
                object_key TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO users (id, email, name, created_at, updated_at)
            VALUES ('u-1', 'legacy@example.test', 'Legacy User', '2025-01-01T00:00:00+00:00', '2025-01-01T00:00:00+00:00');
            INSERT INTO applications (id, company, role, status, url, date_added, created_at, updated_at)
            VALUES ('a-1', 'Acme', 'Engineer', 'Saved', 'https://example.test/job', '2025-01-01', '2025-01-01T00:00:00+00:00', '2025-01-01T00:00:00+00:00');
            INSERT INTO resumes (id, name, content, created_at, updated_at)
            VALUES ('r-1', 'Master', 'Resume body', '2025-01-01T00:00:00+00:00', '2025-01-01T00:00:00+00:00');
            """
        )
        conn.commit()
    finally:
        conn.close()

    run_migrations(db_path=str(db_path), revision="head")
    run_migrations(db_path=str(db_path), revision="head")

    tables, indexes, version = _sqlite_objects(db_path)
    assert version == "0002_v3_fact_vault"
    assert BASELINE_TABLES.issubset(tables)
    assert VAULT_TABLES.issubset(tables)
    assert BASELINE_INDEXES.issubset(indexes)
    assert VAULT_INDEXES.issubset(indexes)

    assert {"email_verified", "session_version", "google_sub"}.issubset(_table_columns(db_path, "users"))
    assert {"user_id", "canonical_url"}.issubset(_table_columns(db_path, "applications"))
    assert {"user_id", "file_key", "attachment_id"}.issubset(_table_columns(db_path, "resumes"))
    assert {"original_filename", "content_type", "size_bytes", "deletion_state"}.issubset(
        _table_columns(db_path, "attachments")
    )

    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("SELECT email FROM users WHERE id='u-1'").fetchone()[0] == "legacy@example.test"
        assert conn.execute("SELECT company FROM applications WHERE id='a-1'").fetchone()[0] == "Acme"
        assert conn.execute("SELECT name FROM resumes WHERE id='r-1'").fetchone()[0] == "Master"
    finally:
        conn.close()


def test_postgres_cursor_executes_zero_select_1(monkeypatch):
    import backend.db.engine as engine_mod

    executed = []

    class FakeOperationalError(Exception):
        pass

    class FakeInterfaceError(Exception):
        pass

    class FakeCursor:
        def __init__(self, fail_with=None):
            self.fail_with = fail_with

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, params))
            if self.fail_with is not None:
                raise self.fail_with

    class FakeConn:
        def __init__(self, closed=0, fail_with=None):
            self.closed = closed
            self.fail_with = fail_with
            self.cursor_factories = []
            self.closed_explicitly = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def cursor(self, cursor_factory=None):
            self.cursor_factories.append(cursor_factory)
            return FakeCursor(fail_with=self.fail_with)

        def close(self):
            self.closed_explicitly = True
            self.closed = 1

    real_dict_marker = object()
    fake_psycopg2 = types.SimpleNamespace(
        OperationalError=FakeOperationalError,
        InterfaceError=FakeInterfaceError,
        connect=MagicMock(),
    )

    healthy_conn = FakeConn(closed=0)
    stale_conn = FakeConn(closed=1)
    broken_conn = FakeConn(closed=0, fail_with=FakeOperationalError("connection reset"))
    iface_conn = FakeConn(closed=0, fail_with=FakeInterfaceError("cursor already closed"))
    fresh_conn = FakeConn(closed=0)
    fake_psycopg2.connect.return_value = fresh_conn

    pool_conns = [healthy_conn, stale_conn, broken_conn, iface_conn]
    fake_pool = MagicMock()
    fake_pool.getconn.side_effect = lambda: pool_conns.pop(0)
    pool_cls = MagicMock(return_value=fake_pool)

    monkeypatch.setattr(engine_mod, "PSYCOPG2_AVAILABLE", True)
    monkeypatch.setattr(engine_mod, "psycopg2", fake_psycopg2, raising=False)
    monkeypatch.setattr(engine_mod, "RealDictCursor", real_dict_marker, raising=False)
    monkeypatch.setattr(engine_mod, "ThreadedConnectionPool", pool_cls)

    engine = DatabaseEngine(database_url="postgres://user:pass@fake-host/dbname")
    assert engine.is_postgres is True
    assert engine.database_url == "postgresql://user:pass@fake-host/dbname"
    assert engine.db_path is None
    assert engine.format_sql("SELECT * FROM t WHERE a LIKE '%x%' AND b = ?") == (
        "SELECT * FROM t WHERE a LIKE '%%x%%' AND b = %s"
    )

    # 1. Healthy pooled connection: ZERO SELECT 1, uses RealDictCursor, returned normally.
    with engine.cursor() as cur:
        cur.execute("SELECT id FROM users WHERE id = %s", ("u-1",))
    assert not any("SELECT 1" in sql.upper() for sql, _ in executed)
    assert healthy_conn.cursor_factories == [real_dict_marker]
    fake_pool.putconn.assert_called_with(healthy_conn)
    fake_psycopg2.connect.assert_not_called()

    # 2. Closed pooled connection: discarded with close=True, reconnects cleanly, ZERO SELECT 1.
    with engine.cursor() as cur:
        cur.execute("SELECT id FROM vault_entries")
    fake_pool.putconn.assert_any_call(stale_conn, close=True)
    fake_psycopg2.connect.assert_called_once_with("postgresql://user:pass@fake-host/dbname")
    assert fresh_conn.cursor_factories == [real_dict_marker]
    assert fresh_conn.closed_explicitly is True
    assert not any("SELECT 1" in sql.upper() for sql, _ in executed)

    # 3. OperationalError / InterfaceError during execution: discard broken conn with close=True.
    fake_pool.putconn.reset_mock()
    with pytest.raises(FakeOperationalError, match="connection reset"):
        with engine.cursor() as cur:
            cur.execute("SELECT id FROM vault_facts")
    fake_pool.putconn.assert_called_once_with(broken_conn, close=True)

    fake_pool.putconn.reset_mock()
    with pytest.raises(FakeInterfaceError, match="cursor already closed"):
        with engine.cursor() as cur:
            cur.execute("SELECT id FROM vault_facts")
    fake_pool.putconn.assert_called_once_with(iface_conn, close=True)

    # 4. close() closes pool.
    engine.close()
    fake_pool.closeall.assert_called_once()


def test_sqlite_engine_wal_foreign_keys_and_cascades(tmp_path):
    db_path = tmp_path / "vault.db"
    run_migrations(db_path=str(db_path), revision="head")

    engine = DatabaseEngine(db_path=str(db_path), force_sqlite=True)
    assert engine.is_postgres is False
    assert engine.format_sql("SELECT * FROM users WHERE a LIKE '%x%' AND id = ?") == (
        "SELECT * FROM users WHERE a LIKE '%x%' AND id = ?"
    )

    with engine.cursor() as cur:
        assert cur.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert cur.execute("PRAGMA foreign_keys;").fetchone()[0] == 1

    with engine.immediate_cursor() as cur:
        assert cur.execute("PRAGMA foreign_keys;").fetchone()[0] == 1

    now = "2026-12-21T00:00:00+00:00"
    with pytest.raises(sqlite3.IntegrityError):
        with engine.cursor() as cur:
            cur.execute(
                "INSERT INTO vault_sources (id, user_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                ("vs-orphan", "missing-user", "resume.pdf", now, now),
            )

    with engine.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, email, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("u-1", "u1@example.test", "User One", now, now),
        )
        cur.execute(
            "INSERT INTO vault_sources (id, user_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("vs-1", "u-1", "resume.pdf", now, now),
        )
        cur.execute(
            "INSERT INTO vault_contact_profile (user_id, full_name, updated_at) VALUES (?, ?, ?)",
            ("u-1", "User One", now),
        )
        cur.execute(
            "INSERT INTO vault_entries (id, user_id, kind, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("ve-1", "u-1", "experience", "Software Engineer", now, now),
        )
        cur.execute(
            "INSERT INTO vault_facts (id, user_id, entry_id, kind, dedup_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("vf-1", "u-1", "ve-1", "bullet", "bullet:1", now, now),
        )
        cur.execute(
            "INSERT INTO vault_fact_alternatives (id, fact_id, value_text, created_at) VALUES (?, ?, ?, ?)",
            ("va-1", "vf-1", "Built fast APIs", now),
        )
        cur.execute(
            "INSERT INTO vault_fact_sources (id, alternative_id, source_kind, vault_source_id, quote_text, block_index) VALUES (?, ?, ?, ?, ?, ?)",
            ("vfs-1", "va-1", "resume_import", "vs-1", "Built fast APIs", 0),
        )

    # Deleting a vault_source sets vault_source_id to NULL rather than deleting provenance.
    with engine.cursor() as cur:
        cur.execute("DELETE FROM vault_sources WHERE id = ?", ("vs-1",))
        row = cur.execute("SELECT vault_source_id FROM vault_fact_sources WHERE id = ?", ("vfs-1",)).fetchone()
        assert row is not None and row[0] is None

    # Deleting a user cascades through all dependent vault tables.
    with engine.cursor() as cur:
        cur.execute("DELETE FROM users WHERE id = ?", ("u-1",))
        for table in (
            "vault_contact_profile",
            "vault_entries",
            "vault_facts",
            "vault_fact_alternatives",
            "vault_fact_sources",
        ):
            assert cur.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0

    mem_engine = DatabaseEngine(db_path=":memory:", force_sqlite=True)
    with mem_engine.cursor() as cur:
        assert cur.execute("PRAGMA foreign_keys;").fetchone()[0] == 1


def test_alembic_online_postgresql_uses_psycopg2_driver(monkeypatch):
    import importlib.util
    import alembic.context as alembic_context
    import sqlalchemy

    env_path = Path(__file__).resolve().parents[1] / "alembic" / "env.py"
    real_engine_from_config = sqlalchemy.engine_from_config
    captured = []

    class FakeContext:
        def __init__(self, url: str):
            self.attributes = {}
            self.config_file_name = None
            self.config_ini_section = "alembic"
            self._url = url
            self.config = self

        def get_main_option(self, key: str):
            if key == "sqlalchemy.url":
                return self._url
            return None

        def get_section(self, name: str):
            return {"sqlalchemy.url": self._url}

        def is_offline_mode(self):
            return False

        def configure(self, **kwargs):
            pass

        def begin_transaction(self):
            return MagicMock(__enter__=MagicMock(return_value=None), __exit__=MagicMock(return_value=False))

        def run_migrations(self):
            pass

    def spy_engine_from_config(configuration, prefix="sqlalchemy.", **kwargs):
        engine = real_engine_from_config(configuration, prefix=prefix, **kwargs)
        captured.append((configuration.get(f"{prefix}url"), engine.dialect.name, engine.dialect.driver))
        engine.dispose()
        fake_connectable = MagicMock()
        fake_connectable.connect.return_value = MagicMock(
            __enter__=MagicMock(return_value=MagicMock()),
            __exit__=MagicMock(return_value=False),
        )
        return fake_connectable

    monkeypatch.setattr(sqlalchemy, "engine_from_config", spy_engine_from_config)

    for raw_url in ("postgresql://u:p@localhost/db", "postgres://u:p@localhost/db"):
        fake_ctx = FakeContext(raw_url)
        monkeypatch.setattr(alembic_context, "config", fake_ctx, raising=False)
        monkeypatch.setattr(alembic_context, "is_offline_mode", fake_ctx.is_offline_mode, raising=False)
        monkeypatch.setattr(alembic_context, "configure", fake_ctx.configure, raising=False)
        monkeypatch.setattr(alembic_context, "begin_transaction", fake_ctx.begin_transaction, raising=False)
        monkeypatch.setattr(alembic_context, "run_migrations", fake_ctx.run_migrations, raising=False)

        spec = importlib.util.spec_from_file_location("alembic_env_test", str(env_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        assert mod._get_url() == "postgresql+psycopg2://u:p@localhost/db"

    assert captured == [
        ("postgresql+psycopg2://u:p@localhost/db", "postgresql", "psycopg2"),
        ("postgresql+psycopg2://u:p@localhost/db", "postgresql", "psycopg2"),
    ]

    # Explicit postgresql+<driver>:// URLs are left untouched.
    explicit_ctx = FakeContext("postgresql+asyncpg://u:p@localhost/db")
    monkeypatch.setattr(alembic_context, "config", explicit_ctx, raising=False)
    monkeypatch.setattr(alembic_context, "is_offline_mode", lambda: True, raising=False)
    monkeypatch.setattr(alembic_context, "configure", explicit_ctx.configure, raising=False)
    monkeypatch.setattr(alembic_context, "begin_transaction", explicit_ctx.begin_transaction, raising=False)
    monkeypatch.setattr(alembic_context, "run_migrations", explicit_ctx.run_migrations, raising=False)
    spec = importlib.util.spec_from_file_location("alembic_env_explicit_test", str(env_path))
    explicit_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(explicit_mod)
    assert explicit_mod._get_url() == "postgresql+asyncpg://u:p@localhost/db"
