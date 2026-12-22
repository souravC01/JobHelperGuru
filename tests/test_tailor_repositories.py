import hashlib
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from backend.db.engine import DatabaseEngine
from backend.db.migrate import downgrade_migrations, run_migrations
from backend.models_tailor import (
    CoverLetterDraftV3,
    DraftBullet,
    DraftSectionEntry,
    DraftSections,
    ExportReadiness,
    PostingRequirement,
    SkillGroup,
    VaultGapItem,
)
from backend.repair_data import repair_database
from backend.repositories.jobs import JobsRepository
from backend.repositories.tailor import TailorRepository
from backend.storage import StorageService

TAILOR_TABLES = {
    "job_postings",
    "tailored_drafts",
    "tailored_exports",
    "application_answers",
}

TAILOR_INDEXES = {
    "idx_job_postings_user_id",
    "idx_job_postings_user_canonical_url",
    "idx_tailored_drafts_user_id",
    "idx_tailored_drafts_user_job",
    "idx_tailored_exports_user_id",
    "idx_tailored_exports_draft_id",
    "idx_application_answers_user_id",
    "idx_application_answers_draft_id",
}

VAULT_TABLES = {
    "vault_sources",
    "vault_contact_profile",
    "vault_entries",
    "vault_facts",
    "vault_fact_alternatives",
    "vault_fact_sources",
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


def _make_storage_and_users(tmp_path):
    db_path = str(tmp_path / "tailor_test.db")
    storage = StorageService(db_path=db_path, force_sqlite=True)
    user_a = storage.create_user(
        email="alice@example.test",
        hashed_password="hashed-password-a",
        name="Alice",
        email_verified=True,
    )
    user_b = storage.create_user(
        email="bob@example.test",
        hashed_password="hashed-password-b",
        name="Bob",
        email_verified=True,
    )
    return storage, user_a.id, user_b.id


def test_alembic_0003_upgrade_downgrade_reupgrade_and_fks(tmp_path):
    db_path = tmp_path / "tailor_mig.db"
    run_migrations(db_path=str(db_path), revision="head")

    tables, indexes, version = _sqlite_objects(db_path)
    assert version == "0003_v3_tailoring"
    assert TAILOR_TABLES.issubset(tables)
    assert TAILOR_INDEXES.issubset(indexes)
    assert VAULT_TABLES.issubset(tables)
    assert "tailored_export_id" in _table_columns(db_path, "applications")

    assert _table_columns(db_path, "job_postings") == {
        "id",
        "user_id",
        "source_url",
        "canonical_url",
        "title",
        "company",
        "location",
        "work_mode",
        "salary_range",
        "raw_text",
        "posting_hash",
        "requirements_json",
        "revision",
        "created_at",
        "updated_at",
    }
    assert _table_columns(db_path, "tailored_drafts") == {
        "id",
        "user_id",
        "job_posting_id",
        "template_id",
        "sections_json",
        "section_status_json",
        "requirement_coverage_json",
        "vault_hash",
        "posting_revision",
        "draft_revision",
        "created_at",
        "updated_at",
    }
    assert _table_columns(db_path, "tailored_exports") == {
        "id",
        "user_id",
        "draft_id",
        "draft_revision",
        "template_id",
        "docx_attachment_id",
        "pdf_attachment_id",
        "page_count",
        "fill_ratio",
        "created_at",
    }
    assert _table_columns(db_path, "application_answers") == {
        "id",
        "user_id",
        "draft_id",
        "job_posting_id",
        "question",
        "constraints_json",
        "answer_text",
        "citations_json",
        "needs_user_input",
        "clarifying_question",
        "draft_revision",
        "created_at",
        "updated_at",
    }

    assert ("users", "user_id", "id", "CASCADE") in _foreign_keys(db_path, "job_postings")
    assert ("users", "user_id", "id", "CASCADE") in _foreign_keys(db_path, "tailored_drafts")
    assert ("job_postings", "job_posting_id", "id", "CASCADE") in _foreign_keys(
        db_path, "tailored_drafts"
    )
    assert ("users", "user_id", "id", "CASCADE") in _foreign_keys(db_path, "tailored_exports")
    assert ("tailored_drafts", "draft_id", "id", "CASCADE") in _foreign_keys(
        db_path, "tailored_exports"
    )
    assert ("attachments", "docx_attachment_id", "id", "SET NULL") in _foreign_keys(
        db_path, "tailored_exports"
    )
    assert ("attachments", "pdf_attachment_id", "id", "SET NULL") in _foreign_keys(
        db_path, "tailored_exports"
    )
    assert ("users", "user_id", "id", "CASCADE") in _foreign_keys(db_path, "application_answers")
    assert ("tailored_drafts", "draft_id", "id", "CASCADE") in _foreign_keys(
        db_path, "application_answers"
    )
    assert ("job_postings", "job_posting_id", "id", "CASCADE") in _foreign_keys(
        db_path, "application_answers"
    )

    # Downgrade to 0002 drops tailoring tables & indexes while preserving vault tables.
    downgrade_migrations(db_path=str(db_path), revision="0002_v3_fact_vault")
    tables, indexes, version = _sqlite_objects(db_path)
    assert version == "0002_v3_fact_vault"
    assert TAILOR_TABLES.isdisjoint(tables)
    assert TAILOR_INDEXES.isdisjoint(indexes)
    assert VAULT_TABLES.issubset(tables)

    # Re-upgrade to head is idempotent (including existing applications.tailored_export_id).
    run_migrations(db_path=str(db_path), revision="head")
    run_migrations(db_path=str(db_path), revision="head")
    tables, indexes, version = _sqlite_objects(db_path)
    assert version == "0003_v3_tailoring"
    assert TAILOR_TABLES.issubset(tables)
    assert TAILOR_INDEXES.issubset(indexes)
    assert "tailored_export_id" in _table_columns(db_path, "applications")


def test_sqlite_tailoring_cascades_and_attachment_set_null(tmp_path):
    db_path = tmp_path / "tailor_fk.db"
    run_migrations(db_path=str(db_path), revision="head")
    engine = DatabaseEngine(db_path=str(db_path), force_sqlite=True)
    now = "2026-12-21T00:00:00+00:00"
    try:
        with engine.cursor() as cur:
            cur.execute(
                "INSERT INTO users (id, email, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                ("u-1", "u1@example.test", "User One", now, now),
            )
            cur.execute(
                "INSERT INTO attachments (id, user_id, storage_backend, object_key, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("att-docx", "u-1", "local", "exports/u-1/r.docx", now, now),
            )
            cur.execute(
                "INSERT INTO attachments (id, user_id, storage_backend, object_key, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("att-pdf", "u-1", "local", "exports/u-1/r.pdf", now, now),
            )
            cur.execute(
                "INSERT INTO job_postings (id, user_id, raw_text, posting_hash, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("jp-1", "u-1", "JD body", "hash-1", now, now),
            )
            cur.execute(
                "INSERT INTO tailored_drafts (id, user_id, job_posting_id, vault_hash, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("dr-1", "u-1", "jp-1", "vh-1", now, now),
            )
            cur.execute(
                "INSERT INTO tailored_exports (id, user_id, draft_id, docx_attachment_id, pdf_attachment_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("ex-1", "u-1", "dr-1", "att-docx", "att-pdf", now),
            )
            cur.execute(
                "INSERT INTO application_answers (id, user_id, draft_id, job_posting_id, question, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("ans-1", "u-1", "dr-1", "jp-1", "Why us?", now, now),
            )

        with engine.cursor() as cur:
            cur.execute("DELETE FROM attachments WHERE id IN (?, ?)", ("att-docx", "att-pdf"))
            row = cur.execute(
                "SELECT docx_attachment_id, pdf_attachment_id FROM tailored_exports WHERE id = ?",
                ("ex-1",),
            ).fetchone()
            assert row is not None and row[0] is None and row[1] is None

        with engine.cursor() as cur:
            cur.execute("DELETE FROM users WHERE id = ?", ("u-1",))
            for table in TAILOR_TABLES:
                assert cur.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    finally:
        engine.close()


def test_tailor_models_defaults_and_contracts():
    readiness = ExportReadiness(ready=False, blocking_bullet_ids=["b1"], reasons=["Unverified metric"])
    assert readiness.ready is False
    assert readiness.blocking_bullet_ids == ["b1"]

    cover = CoverLetterDraftV3(
        draft_id="d1",
        draft_revision=2,
        subject_line="Application for Backend Engineer",
        paragraphs=["Hello team."],
        linkedin_note="Excited to apply.",
    )
    assert cover.signature_name == ""
    assert cover.citations == []
    assert cover.unverified_tools == []


@pytest.mark.parametrize("bad_user_id", [None, "", "   "])
def test_jobs_and_tailor_repositories_reject_missing_user_id(tmp_path, bad_user_id):
    storage, _, _ = _make_storage_and_users(tmp_path)
    try:
        jobs: JobsRepository = storage.jobs
        tailor: TailorRepository = storage.tailor

        with pytest.raises(ValueError, match="user_id is required"):
            jobs.create_posting(bad_user_id, raw_text="Backend Engineer JD")
        with pytest.raises(ValueError, match="user_id is required"):
            jobs.get_posting(bad_user_id, "jp-1")
        with pytest.raises(ValueError, match="user_id is required"):
            jobs.list_postings(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            jobs.update_requirements(bad_user_id, "jp-1", [])
        with pytest.raises(ValueError, match="user_id is required"):
            jobs.delete_posting(bad_user_id, "jp-1")

        with pytest.raises(ValueError, match="user_id is required"):
            tailor.create_draft(bad_user_id, job_posting_id="jp-1", vault_hash="vh-1")
        with pytest.raises(ValueError, match="user_id is required"):
            tailor.get_draft(bad_user_id, "dr-1")
        with pytest.raises(ValueError, match="user_id is required"):
            tailor.list_drafts(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            tailor.save_draft_sections(bad_user_id, "dr-1", DraftSections())
        with pytest.raises(ValueError, match="user_id is required"):
            tailor.update_section_status(bad_user_id, "dr-1", "work", "complete")
        with pytest.raises(ValueError, match="user_id is required"):
            tailor.update_template(bad_user_id, "dr-1", "modern_minimal")
        with pytest.raises(ValueError, match="user_id is required"):
            tailor.delete_draft(bad_user_id, "dr-1")

        with pytest.raises(ValueError, match="user_id is required"):
            tailor.create_export(
                bad_user_id,
                draft_id="dr-1",
                draft_revision=1,
                template_id="classic_ats",
            )
        with pytest.raises(ValueError, match="user_id is required"):
            tailor.get_export(bad_user_id, "ex-1")
        with pytest.raises(ValueError, match="user_id is required"):
            tailor.list_exports(bad_user_id)

        with pytest.raises(ValueError, match="user_id is required"):
            tailor.create_answer(
                bad_user_id,
                draft_id="dr-1",
                job_posting_id="jp-1",
                question="Why this role?",
            )
        with pytest.raises(ValueError, match="user_id is required"):
            tailor.list_answers(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            tailor.delete_answer(bad_user_id, "ans-1")
    finally:
        storage.close()


def test_jobs_repository_crud_and_multi_tenant_isolation(tmp_path):
    storage, user_a, user_b = _make_storage_and_users(tmp_path)
    try:
        jobs = storage.jobs
        raw_jd = "Seeking Python and FastAPI engineer for Acme Corp."
        posting = jobs.create_posting(
            user_a,
            raw_text=raw_jd,
            source_url="https://jobs.example.test/role/42/?utm_source=linkedin&ref=feed#top",
            title="Backend Engineer",
            company="Acme Corp",
            location="Remote",
            work_mode="remote",
            salary_range="$140k-$170k",
        )
        assert posting.user_id == user_a
        assert posting.canonical_url == "https://jobs.example.test/role/42"
        assert posting.posting_hash == hashlib.sha256(raw_jd.encode("utf-8")).hexdigest()
        assert posting.revision == 1
        assert posting.requirements == []

        fetched = jobs.get_posting(user_a, posting.id)
        assert fetched is not None and fetched.title == "Backend Engineer"
        assert len(jobs.list_postings(user_a)) == 1

        reqs = [
            PostingRequirement(
                id="req-1",
                category="required",
                interpretation="Build APIs with Python and FastAPI",
                source_passage_ids=["p-0"],
                original_text="Seeking Python and FastAPI engineer",
                skills=["Python", "FastAPI"],
            )
        ]
        updated = jobs.update_requirements(user_a, posting.id, reqs, title="Senior Backend Engineer")
        assert updated is not None
        assert updated.revision == 2
        assert updated.title == "Senior Backend Engineer"
        assert len(updated.requirements) == 1
        assert updated.requirements[0].skills == ["Python", "FastAPI"]

        # Multi-tenant isolation: User B sees nothing and cannot mutate/delete User A's posting.
        assert jobs.get_posting(user_b, posting.id) is None
        assert jobs.list_postings(user_b) == []
        assert jobs.update_requirements(user_b, posting.id, []) is None
        assert jobs.delete_posting(user_b, posting.id) is False

        assert jobs.delete_posting(user_a, posting.id) is True
        assert jobs.get_posting(user_a, posting.id) is None
    finally:
        storage.close()


def test_tailor_repository_drafts_exports_answers_and_isolation(tmp_path):
    storage, user_a, user_b = _make_storage_and_users(tmp_path)
    try:
        jobs = storage.jobs
        tailor = storage.tailor

        jp_a1 = jobs.create_posting(user_a, raw_text="JD A1", title="SWE 1", company="Alpha")
        jp_a2 = jobs.create_posting(user_a, raw_text="JD A2", title="SWE 2", company="Beta")
        jp_b = jobs.create_posting(user_b, raw_text="JD B", title="SWE B", company="Gamma")

        # Cannot create draft for foreign/missing job posting.
        with pytest.raises(ValueError, match="Job posting not found for user."):
            tailor.create_draft(user_b, job_posting_id=jp_a1.id, vault_hash="vh-b")
        with pytest.raises(ValueError, match="Job posting not found for user."):
            tailor.create_draft(user_a, job_posting_id="jp-missing", vault_hash="vh-a")

        # Invalid template_id rejected.
        with pytest.raises(ValueError, match="Unsupported template_id"):
            tailor.create_draft(
                user_a, job_posting_id=jp_a1.id, vault_hash="vh-a", template_id="bad_template"
            )

        draft = tailor.create_draft(
            user_a,
            job_posting_id=jp_a1.id,
            vault_hash="vh-1",
            posting_revision=jp_a1.revision,
        )
        assert draft.template_id == "classic_ats"
        assert draft.draft_revision == 1
        assert draft.section_status == {
            "skills": "pending",
            "work": "pending",
            "projects": "pending",
            "education": "pending",
        }

        draft_a2 = tailor.create_draft(user_a, job_posting_id=jp_a2.id, vault_hash="vh-1")
        assert len(tailor.list_drafts(user_a)) == 2
        assert [d.id for d in tailor.list_drafts(user_a, job_posting_id=jp_a1.id)] == [draft.id]
        assert tailor.list_drafts(user_b) == []

        # Updating section status does NOT increment draft_revision.
        st_updated = tailor.update_section_status(user_a, draft.id, "skills", "complete")
        assert st_updated is not None
        assert st_updated.section_status["skills"] == "complete"
        assert st_updated.section_status["work"] == "pending"
        assert st_updated.draft_revision == 1

        with pytest.raises(ValueError, match="Unsupported section"):
            tailor.update_section_status(user_a, draft.id, "awards", "complete")
        with pytest.raises(ValueError, match="Unsupported section status"):
            tailor.update_section_status(user_a, draft.id, "work", "running")

        # Updating template works and rejects invalid template IDs.
        tpl_updated = tailor.update_template(user_a, draft.id, "compact_1page")
        assert tpl_updated is not None and tpl_updated.template_id == "compact_1page"
        with pytest.raises(ValueError, match="Unsupported template_id"):
            tailor.update_template(user_a, draft.id, "invalid_tpl")

        # Answers created at draft_revision=1 are initially NOT stale.
        ans = tailor.create_answer(
            user_a,
            draft_id=draft.id,
            job_posting_id=jp_a1.id,
            question="Tell us about your FastAPI work.",
            constraints={"max_words": 150},
            answer_text="Built FastAPI services.",
            citations=["fact-1"],
            needs_user_input=False,
        )
        assert ans.draft_revision == 1
        assert ans.is_stale is False

        # Mismatched draft/job_posting and foreign IDs fail closed.
        with pytest.raises(ValueError, match="Draft does not belong"):
            tailor.create_answer(
                user_a,
                draft_id=draft.id,
                job_posting_id=jp_a2.id,
                question="Mismatch test",
            )
        with pytest.raises(ValueError, match="Draft not found for user."):
            tailor.create_answer(
                user_b,
                draft_id=draft.id,
                job_posting_id=jp_b.id,
                question="Cross-tenant test",
            )

        # Saving draft sections bumps draft_revision to 2 and marks existing answer stale.
        sections = DraftSections(
            skills=[SkillGroup(category="Backend", skills=["Python", "FastAPI"], fact_ids=["f1"])],
            work=[
                DraftSectionEntry(
                    entry_id="e1",
                    kind="work",
                    title="Backend Engineer",
                    organization="Acme",
                    bullets=[
                        DraftBullet(
                            id="b1",
                            text="Built FastAPI APIs serving 10k req/s.",
                            fact_ids=["f2"],
                            claim_status="VERIFIED",
                            bold_spans=["FastAPI"],
                            requirement_ids=["req-1"],
                        )
                    ],
                )
            ],
        )
        coverage = [
            VaultGapItem(
                requirement_id="req-1",
                category="required",
                interpretation="Build APIs",
                status="supported",
                matched_fact_ids=["f1", "f2"],
                matched_skills=["Python", "FastAPI"],
            )
        ]
        saved = tailor.save_draft_sections(
            user_a,
            draft.id,
            sections,
            requirement_coverage=coverage,
            section_status={"work": "complete"},
            vault_hash="vh-2",
        )
        assert saved is not None
        assert saved.draft_revision == 2
        assert saved.vault_hash == "vh-2"
        assert saved.section_status["skills"] == "complete"
        assert saved.section_status["work"] == "complete"
        assert saved.sections.work[0].bullets[0].text == "Built FastAPI APIs serving 10k req/s."
        assert saved.requirement_coverage[0].status == "supported"

        answers = tailor.list_answers(user_a, draft_id=draft.id)
        assert len(answers) == 1
        assert answers[0].draft_revision == 1
        assert answers[0].is_stale is True

        # Exports validate ownership of draft_id and optional docx/pdf attachment IDs.
        docx_a = storage.create_attachment(
            user_id=user_a,
            storage_backend="local",
            object_key=f"exports/{user_a}/resume.docx",
            original_filename="resume.docx",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            size_bytes=200,
        )
        pdf_a = storage.create_attachment(
            user_id=user_a,
            storage_backend="local",
            object_key=f"exports/{user_a}/resume.pdf",
            original_filename="resume.pdf",
            content_type="application/pdf",
            size_bytes=400,
        )
        att_b = storage.create_attachment(
            user_id=user_b,
            storage_backend="local",
            object_key=f"exports/{user_b}/other.pdf",
            original_filename="other.pdf",
            content_type="application/pdf",
            size_bytes=300,
        )

        with pytest.raises(ValueError, match="Draft not found for user."):
            tailor.create_export(
                user_b, draft_id=draft.id, draft_revision=2, template_id="classic_ats"
            )
        with pytest.raises(ValueError, match="Attachment not found for user."):
            tailor.create_export(
                user_a,
                draft_id=draft.id,
                draft_revision=2,
                template_id="classic_ats",
                docx_attachment_id=att_b.id,
            )
        with pytest.raises(ValueError, match="Attachment not found for user."):
            tailor.create_export(
                user_a,
                draft_id=draft.id,
                draft_revision=2,
                template_id="classic_ats",
                pdf_attachment_id=att_b.id,
            )
        with pytest.raises(ValueError, match="Attachment not found for user."):
            tailor.create_export(
                user_a,
                draft_id=draft.id,
                draft_revision=2,
                template_id="classic_ats",
                pdf_attachment_id="missing-att",
            )

        export = tailor.create_export(
            user_a,
            draft_id=draft.id,
            draft_revision=2,
            template_id="compact_1page",
            docx_attachment_id=docx_a.id,
            pdf_attachment_id=pdf_a.id,
            page_count=1,
            fill_ratio=0.92,
        )
        assert export.docx_attachment_id == docx_a.id
        assert export.pdf_attachment_id == pdf_a.id
        assert export.page_count == 1
        assert export.fill_ratio == pytest.approx(0.92)
        assert tailor.get_export(user_a, export.id) is not None
        assert len(tailor.list_exports(user_a, draft_id=draft.id)) == 1
        assert tailor.list_exports(user_a, draft_id=draft_a2.id) == []

        # Strict isolation for User B.
        assert tailor.get_draft(user_b, draft.id) is None
        assert tailor.save_draft_sections(user_b, draft.id, DraftSections()) is None
        assert tailor.update_section_status(user_b, draft.id, "work", "failed") is None
        assert tailor.update_template(user_b, draft.id, "tech_structured") is None
        assert tailor.delete_draft(user_b, draft.id) is False
        assert tailor.get_export(user_b, export.id) is None
        assert tailor.list_exports(user_b) == []
        assert tailor.list_answers(user_b) == []
        assert tailor.delete_answer(user_b, ans.id) is False

        assert tailor.delete_answer(user_a, ans.id) is True
        assert tailor.list_answers(user_a, draft_id=draft.id) == []
        assert tailor.delete_draft(user_a, draft.id) is True
        assert tailor.get_draft(user_a, draft.id) is None
    finally:
        storage.close()


def test_postgres_mutations_lock_user_row_for_update():
    executed = []

    class FakeCursor:
        def __init__(self):
            self.rowcount = 0

        def execute(self, sql, params=()):
            executed.append((sql, params))

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class FakeEngine:
        is_postgres = True

        @contextmanager
        def immediate_cursor(self):
            yield FakeCursor()

        def format_sql(self, sql):
            return sql.replace("%", "%%").replace("?", "%s")

    engine = FakeEngine()
    jobs = JobsRepository(engine)
    tailor = TailorRepository(engine)
    lock_sql = "SELECT id FROM users WHERE id = %s FOR UPDATE"

    executed.clear()
    assert jobs.update_requirements("user-1", "jp-1", []) is None
    assert executed[0] == (lock_sql, ("user-1",))

    executed.clear()
    with pytest.raises(ValueError, match="Job posting not found for user."):
        tailor.create_draft("user-1", job_posting_id="jp-1", vault_hash="vh-1")
    assert executed[0] == (lock_sql, ("user-1",))

    executed.clear()
    assert tailor.save_draft_sections("user-1", "dr-1", DraftSections()) is None
    assert executed[0] == (lock_sql, ("user-1",))

    executed.clear()
    assert tailor.update_section_status("user-1", "dr-1", "work", "complete") is None
    assert executed[0] == (lock_sql, ("user-1",))

    executed.clear()
    assert tailor.update_template("user-1", "dr-1", "modern_minimal") is None
    assert executed[0] == (lock_sql, ("user-1",))

    executed.clear()
    with pytest.raises(ValueError, match="Draft not found for user."):
        tailor.create_export(
            "user-1", draft_id="dr-1", draft_revision=1, template_id="classic_ats"
        )
    assert executed[0] == (lock_sql, ("user-1",))

    executed.clear()
    with pytest.raises(ValueError, match="Draft not found for user."):
        tailor.create_answer(
            "user-1",
            draft_id="dr-1",
            job_posting_id="jp-1",
            question="Why us?",
        )
    assert executed[0] == (lock_sql, ("user-1",))


def test_repair_database_preserves_tailored_export_attachments(tmp_path):
    storage, user_a, _ = _make_storage_and_users(tmp_path)
    try:
        jp = storage.jobs.create_posting(user_a, raw_text="JD text", title="SWE")
        draft = storage.tailor.create_draft(user_a, job_posting_id=jp.id, vault_hash="vh-1")

        docx_att = storage.create_attachment(
            user_id=user_a,
            storage_backend="local",
            object_key=f"exports/{user_a}/tailored.docx",
            original_filename="tailored.docx",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            size_bytes=512,
        )
        pdf_att = storage.create_attachment(
            user_id=user_a,
            storage_backend="local",
            object_key=f"exports/{user_a}/tailored.pdf",
            original_filename="tailored.pdf",
            content_type="application/pdf",
            size_bytes=1024,
        )
        orphan_att = storage.create_attachment(
            user_id=user_a,
            storage_backend="local",
            object_key=f"exports/{user_a}/orphan.pdf",
            original_filename="orphan.pdf",
            content_type="application/pdf",
            size_bytes=128,
        )

        storage.tailor.create_export(
            user_a,
            draft_id=draft.id,
            draft_revision=1,
            template_id="classic_ats",
            docx_attachment_id=docx_att.id,
            pdf_attachment_id=pdf_att.id,
        )

        dry_report = repair_database(storage=storage, object_storage=None, dry_run=True)
        assert dry_report["orphaned_attachments"] == 1
        assert dry_report["applied"] is False

        apply_report = repair_database(storage=storage, object_storage=None, dry_run=False)
        assert apply_report["orphaned_attachments"] == 1
        assert apply_report["applied"] is True

        with storage._get_cursor() as cursor:
            for kept_id in (docx_att.id, pdf_att.id):
                cursor.execute(
                    storage._format_sql("SELECT deletion_state FROM attachments WHERE id = ?"),
                    (kept_id,),
                )
                row = cursor.fetchone()
                state = row["deletion_state"] if isinstance(row, dict) else row[0]
                assert state == "active"

            cursor.execute(
                storage._format_sql("SELECT deletion_state FROM attachments WHERE id = ?"),
                (orphan_att.id,),
            )
            o_row = cursor.fetchone()
            o_state = o_row["deletion_state"] if isinstance(o_row, dict) else o_row[0]
            assert o_state == "orphaned_cleaned"
    finally:
        storage.close()


def test_repair_database_handles_missing_tailored_exports_table(tmp_path):
    db_path = tmp_path / "pre_0003.db"
    run_migrations(db_path=str(db_path), revision="0002_v3_fact_vault")
    engine = DatabaseEngine(db_path=str(db_path), force_sqlite=True)
    now = "2026-12-21T00:00:00+00:00"
    try:
        with engine.cursor() as cur:
            cur.execute(
                "INSERT INTO users (id, email, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                ("u-1", "u1@example.test", "User One", now, now),
            )
            cur.execute(
                "INSERT INTO attachments (id, user_id, storage_backend, object_key, deletion_state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("orphan-1", "u-1", "local", "resumes/u-1/old.pdf", "active", now, now),
            )

        class ShimStorage:
            is_postgres = False

            def _get_cursor(self):
                return engine.cursor()

            def _format_sql(self, sql):
                return engine.format_sql(sql)

        report = repair_database(storage=ShimStorage(), object_storage=None, dry_run=False)
        assert report["orphaned_attachments"] == 1
        assert report["applied"] is True
    finally:
        engine.close()


def test_repair_database_postgres_table_checks():
    executed = []

    class FakeCursor:
        def __init__(self):
            self._last_sql = ""

        def execute(self, sql, params=()):
            executed.append((sql, params))
            self._last_sql = sql

        def fetchall(self):
            return []

        def fetchone(self):
            if "information_schema.tables" in self._last_sql:
                return (1,)
            return None

    class FakeStorage:
        is_postgres = True

        @contextmanager
        def _get_cursor(self):
            yield FakeCursor()

        def _format_sql(self, sql):
            return sql.replace("%", "%%").replace("?", "%s")

    report = repair_database(storage=FakeStorage(), object_storage=None, dry_run=True)
    assert report["orphaned_attachments"] == 0
    table_checks = [params for sql, params in executed if "information_schema.tables" in sql]
    assert ("vault_sources",) in table_checks
    assert ("tailored_exports",) in table_checks
    orphan_queries = [sql for sql, _ in executed if "FROM attachments" in sql]
    assert len(orphan_queries) == 1
    assert "docx_attachment_id" in orphan_queries[0]
    assert "pdf_attachment_id" in orphan_queries[0]
