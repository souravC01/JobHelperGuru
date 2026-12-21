"""Baseline schema tables, legacy columns, and secondary indexes.

Revision ID: 0001_baseline_and_indexes
Revises:
Create Date: 2026-12-21
"""

from alembic import op
import sqlalchemy as sa

revision = "0001_baseline_and_indexes"
down_revision = None
branch_labels = None
depends_on = None

BASELINE_INDEXES = (
    ("idx_resumes_user_id", "resumes(user_id)"),
    ("idx_applications_user_id", "applications(user_id)"),
    ("idx_applications_user_canonical_url", "applications(user_id, canonical_url)"),
    ("idx_attachments_user_id", "attachments(user_id)"),
    ("idx_provider_profiles_user_id", "provider_profiles(user_id)"),
    ("idx_auth_tokens_hash", "auth_tokens(token_hash)"),
    ("idx_users_google_sub", "users(google_sub)"),
    ("idx_resource_leases_user_kind", "resource_leases(user_id, kind)"),
    ("idx_resource_leases_expires", "resource_leases(expires_at)"),
)


def _ensure_column(bind, table: str, column: str, pg_type_sql: str, sqlite_type_sql: str) -> None:
    if bind.dialect.name == "postgresql":
        op.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {pg_type_sql}"))
        return

    existing_cols = {
        row[1] for row in bind.execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    }
    if column not in existing_cols:
        op.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN {column} {sqlite_type_sql}"))


def upgrade() -> None:
    bind = op.get_bind()

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                hashed_password TEXT,
                name TEXT NOT NULL,
                avatar_url TEXT,
                provider TEXT NOT NULL DEFAULT 'email',
                email_verified BOOLEAN DEFAULT FALSE,
                session_version INTEGER DEFAULT 1,
                google_sub TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS applications (
                id TEXT PRIMARY KEY,
                user_id TEXT,
                company TEXT NOT NULL,
                role TEXT NOT NULL,
                status TEXT NOT NULL,
                location TEXT,
                salary TEXT,
                url TEXT,
                canonical_url TEXT,
                required_skills TEXT,
                ats_keywords TEXT,
                date_added TEXT NOT NULL,
                application_date TEXT,
                follow_up_date TEXT,
                notes TEXT,
                best_resume_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS resumes (
                id TEXT PRIMARY KEY,
                user_id TEXT,
                name TEXT NOT NULL,
                content TEXT NOT NULL,
                file_key TEXT,
                attachment_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS attachments (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                storage_backend TEXT NOT NULL,
                object_key TEXT NOT NULL,
                original_filename TEXT,
                content_type TEXT,
                size_bytes INTEGER DEFAULT 0,
                deletion_state TEXT DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS auth_tokens (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                token_hash TEXT NOT NULL,
                token_type TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                used_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (user_id, key)
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS provider_profiles (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                name TEXT NOT NULL,
                api_base_url TEXT NOT NULL,
                model_name TEXT NOT NULL,
                api_key_encrypted TEXT,
                key_suffix TEXT,
                is_active BOOLEAN DEFAULT FALSE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS rate_limits (
                bucket TEXT NOT NULL,
                subject TEXT NOT NULL,
                count INTEGER NOT NULL,
                reset_at REAL NOT NULL,
                PRIMARY KEY (bucket, subject)
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS resource_leases (
                lease_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
    )

    # Ensure optional/legacy columns exist on pre-Alembic databases.
    _ensure_column(bind, "users", "email_verified", "BOOLEAN DEFAULT FALSE", "BOOLEAN DEFAULT 0")
    _ensure_column(bind, "users", "session_version", "INTEGER DEFAULT 1", "INTEGER DEFAULT 1")
    _ensure_column(bind, "users", "google_sub", "TEXT", "TEXT")
    _ensure_column(bind, "resumes", "file_key", "TEXT", "TEXT")
    _ensure_column(bind, "resumes", "user_id", "TEXT", "TEXT")
    _ensure_column(bind, "resumes", "attachment_id", "TEXT", "TEXT")
    _ensure_column(bind, "applications", "user_id", "TEXT", "TEXT")
    _ensure_column(bind, "applications", "canonical_url", "TEXT", "TEXT")
    _ensure_column(bind, "attachments", "original_filename", "TEXT", "TEXT")
    _ensure_column(bind, "attachments", "content_type", "TEXT", "TEXT")
    _ensure_column(bind, "attachments", "size_bytes", "INTEGER DEFAULT 0", "INTEGER DEFAULT 0")
    _ensure_column(bind, "attachments", "deletion_state", "TEXT DEFAULT 'active'", "TEXT DEFAULT 'active'")

    for index_name, target in BASELINE_INDEXES:
        op.execute(sa.text(f"CREATE INDEX IF NOT EXISTS {index_name} ON {target}"))


def downgrade() -> None:
    # Preserve baseline tables to prevent accidental loss of existing application data.
    for index_name, _ in reversed(BASELINE_INDEXES):
        op.execute(sa.text(f"DROP INDEX IF EXISTS {index_name}"))
