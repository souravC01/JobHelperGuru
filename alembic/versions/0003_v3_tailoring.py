"""Create v3 tailoring tables, indexes, and applications.tailored_export_id.

Revision ID: 0003_v3_tailoring
Revises: 0002_v3_fact_vault
Create Date: 2026-12-21
"""

from alembic import op
import sqlalchemy as sa

revision = "0003_v3_tailoring"
down_revision = "0002_v3_fact_vault"
branch_labels = None
depends_on = None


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
            CREATE TABLE IF NOT EXISTS job_postings (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                source_url TEXT NOT NULL DEFAULT '',
                canonical_url TEXT,
                title TEXT NOT NULL DEFAULT '',
                company TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                work_mode TEXT NOT NULL DEFAULT '',
                salary_range TEXT NOT NULL DEFAULT '',
                raw_text TEXT NOT NULL,
                posting_hash TEXT NOT NULL,
                requirements_json TEXT NOT NULL DEFAULT '[]',
                revision INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_job_postings_user_id ON job_postings(user_id)"))
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_job_postings_user_canonical_url "
            "ON job_postings(user_id, canonical_url)"
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS tailored_drafts (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                job_posting_id TEXT NOT NULL REFERENCES job_postings(id) ON DELETE CASCADE,
                template_id TEXT NOT NULL DEFAULT 'classic_ats',
                sections_json TEXT NOT NULL DEFAULT '{}',
                section_status_json TEXT NOT NULL DEFAULT '{}',
                requirement_coverage_json TEXT NOT NULL DEFAULT '[]',
                vault_hash TEXT NOT NULL,
                posting_revision INTEGER NOT NULL DEFAULT 1,
                draft_revision INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text("CREATE INDEX IF NOT EXISTS idx_tailored_drafts_user_id ON tailored_drafts(user_id)")
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_tailored_drafts_user_job "
            "ON tailored_drafts(user_id, job_posting_id)"
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS tailored_exports (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                draft_id TEXT NOT NULL REFERENCES tailored_drafts(id) ON DELETE CASCADE,
                draft_revision INTEGER NOT NULL DEFAULT 1,
                template_id TEXT NOT NULL DEFAULT 'classic_ats',
                docx_attachment_id TEXT REFERENCES attachments(id) ON DELETE SET NULL,
                pdf_attachment_id TEXT REFERENCES attachments(id) ON DELETE SET NULL,
                page_count INTEGER NOT NULL DEFAULT 1,
                fill_ratio REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_tailored_exports_user_id ON tailored_exports(user_id)"
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_tailored_exports_draft_id ON tailored_exports(draft_id)"
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS application_answers (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                draft_id TEXT NOT NULL REFERENCES tailored_drafts(id) ON DELETE CASCADE,
                job_posting_id TEXT NOT NULL REFERENCES job_postings(id) ON DELETE CASCADE,
                question TEXT NOT NULL,
                constraints_json TEXT NOT NULL DEFAULT '{}',
                answer_text TEXT NOT NULL DEFAULT '',
                citations_json TEXT NOT NULL DEFAULT '[]',
                needs_user_input BOOLEAN NOT NULL DEFAULT FALSE,
                clarifying_question TEXT NOT NULL DEFAULT '',
                draft_revision INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_application_answers_user_id "
            "ON application_answers(user_id)"
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_application_answers_draft_id "
            "ON application_answers(draft_id)"
        )
    )

    _ensure_column(bind, "applications", "tailored_export_id", "TEXT", "TEXT")


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS application_answers"))
    op.execute(sa.text("DROP TABLE IF EXISTS tailored_exports"))
    op.execute(sa.text("DROP TABLE IF EXISTS tailored_drafts"))
    op.execute(sa.text("DROP TABLE IF EXISTS job_postings"))
