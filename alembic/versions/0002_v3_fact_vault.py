"""Create v3 Fact Vault tables and indexes.

Revision ID: 0002_v3_fact_vault
Revises: 0001_baseline_and_indexes
Create Date: 2026-12-21
"""

from alembic import op
import sqlalchemy as sa

revision = "0002_v3_fact_vault"
down_revision = "0001_baseline_and_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS vault_sources (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                attachment_id TEXT REFERENCES attachments(id) ON DELETE SET NULL,
                raw_text TEXT NOT NULL DEFAULT '',
                extraction_warnings_json TEXT NOT NULL DEFAULT '[]',
                import_status TEXT NOT NULL DEFAULT 'pending',
                completed_batches INTEGER NOT NULL DEFAULT 0,
                total_batches INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_vault_sources_user_id ON vault_sources(user_id)"))

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS vault_contact_profile (
                user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                full_name TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                work_authorization TEXT NOT NULL DEFAULT '',
                linkedin_url TEXT NOT NULL DEFAULT '',
                github_url TEXT NOT NULL DEFAULT '',
                portfolio_url TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS vault_entries (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                organization TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                start_date TEXT NOT NULL DEFAULT '',
                end_date TEXT NOT NULL DEFAULT '',
                is_current BOOLEAN NOT NULL DEFAULT FALSE,
                project_url TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_vault_entries_user_id ON vault_entries(user_id)"))

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS vault_facts (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                entry_id TEXT REFERENCES vault_entries(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                dedup_key TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                chosen_alternative_id TEXT,
                exclusion_note TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_vault_facts_user_id ON vault_facts(user_id)"))
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_vault_facts_entry_id ON vault_facts(entry_id)"))
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_vault_facts_user_dedup ON vault_facts(user_id, dedup_key)"
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS vault_fact_alternatives (
                id TEXT PRIMARY KEY,
                fact_id TEXT NOT NULL REFERENCES vault_facts(id) ON DELETE CASCADE,
                value_text TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_vault_fact_alternatives_fact_id "
            "ON vault_fact_alternatives(fact_id)"
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS vault_fact_sources (
                id TEXT PRIMARY KEY,
                alternative_id TEXT NOT NULL REFERENCES vault_fact_alternatives(id) ON DELETE CASCADE,
                source_kind TEXT NOT NULL,
                vault_source_id TEXT REFERENCES vault_sources(id) ON DELETE SET NULL,
                quote_text TEXT NOT NULL,
                block_index INTEGER
            )
            """
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_vault_fact_sources_alt_id "
            "ON vault_fact_sources(alternative_id)"
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS idx_vault_fact_sources_source_id "
            "ON vault_fact_sources(vault_source_id)"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS vault_fact_sources"))
    op.execute(sa.text("DROP TABLE IF EXISTS vault_fact_alternatives"))
    op.execute(sa.text("DROP TABLE IF EXISTS vault_facts"))
    op.execute(sa.text("DROP TABLE IF EXISTS vault_entries"))
    op.execute(sa.text("DROP TABLE IF EXISTS vault_contact_profile"))
    op.execute(sa.text("DROP TABLE IF EXISTS vault_sources"))
