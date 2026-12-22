import io
from pathlib import Path

from docx import Document
import pytest

from backend import main
from backend.models import ApplicationCreate, ApplicationStatus
from backend.models_tailor import (
    DraftBullet,
    DraftSectionEntry,
    DraftSections,
    PostingRequirement,
    SkillGroup,
)
from backend.models_vault import VaultContactProfile, VaultEntryCreate, VaultFactCreate
from backend.routers import tailor as tailor_router
from backend.services.export_service import build_export_filename
from backend.services.pdf_renderer import (
    LibreOfficeUnavailableError,
    PdfConversionError,
    PdfLayoutMetrics,
    PdfRenderResult,
)
from backend.services.rate_limiter import RateLimiter

SYNTHETIC_PDF_BYTES = (
    b"%PDF-1.4\n"
    b"1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n"
    b"2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n"
    b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>endobj\n"
    b"trailer<< /Root 1 0 R >>\n"
    b"%%EOF\n"
)


def _fake_pdf_renderer(docx_bytes: bytes, margin_top_in: float, margin_bottom_in: float) -> PdfRenderResult:
    assert docx_bytes[:2] == b"PK"
    return PdfRenderResult(
        pdf_bytes=SYNTHETIC_PDF_BYTES,
        metrics=PdfLayoutMetrics(
            page_count=1,
            fill_ratio=0.91,
            min_y_pt=85.0,
            max_y_pt=771.84,
            page_height_pt=792.0,
            text_char_count=1250,
        ),
    )


def _unavailable_pdf_renderer(docx_bytes: bytes, margin_top_in: float, margin_bottom_in: float) -> PdfRenderResult:
    raise LibreOfficeUnavailableError("soffice not installed in test")


def _seed_vault_once(user_id: str) -> dict:
    existing_snapshot = main.storage.vault.get_approved_snapshot(user_id)
    if existing_snapshot.facts:
        work_entry = next(e for e in existing_snapshot.entries if e.kind == "work")
        edu_entry = next(e for e in existing_snapshot.entries if e.kind == "education")
        work_fact = next(f for f in existing_snapshot.facts if f.entry_id == work_entry.id)
        edu_fact = next(f for f in existing_snapshot.facts if f.entry_id == edu_entry.id)
        skill_fact = next(f for f in existing_snapshot.facts if f.kind == "skill")
        return {
            "work_entry_id": work_entry.id,
            "edu_entry_id": edu_entry.id,
            "work_fact_id": work_fact.fact_id,
            "edu_fact_id": edu_fact.fact_id,
            "skill_fact_id": skill_fact.fact_id,
            "vault_hash": existing_snapshot.vault_hash,
        }

    main.storage.vault.upsert_contact_profile(
        user_id,
        VaultContactProfile(
            full_name="Sourav Chandhok",
            phone="555-010-1234",
            email="sourav@example.test",
            location="San Francisco, CA",
            work_authorization="Authorized to work in the US",
            linkedin_url="https://linkedin.com/in/souravc",
            github_url="https://github.com/souravc",
            portfolio_url="https://sourav.dev",
        ),
    )
    work_entry = main.storage.vault.create_entry(
        user_id,
        VaultEntryCreate(
            kind="work",
            title="Backend Engineer",
            organization="Acme Systems",
            location="San Francisco, CA",
            start_date="Jan 2023",
            end_date="Present",
            is_current=True,
        ),
    )
    work_fact = main.storage.vault.create_manual_fact(
        user_id,
        VaultFactCreate(
            entry_id=work_entry.id,
            kind="bullet",
            value_text="Reduced payment checkout latency by 38% using Python and Redis.",
        ),
    )
    edu_entry = main.storage.vault.create_entry(
        user_id,
        VaultEntryCreate(
            kind="education",
            title="B.S. Computer Science",
            organization="State University",
            location="San Francisco, CA",
            start_date="2019",
            end_date="2023",
        ),
    )
    edu_fact = main.storage.vault.create_manual_fact(
        user_id,
        VaultFactCreate(
            entry_id=edu_entry.id,
            kind="bullet",
            value_text="Completed distributed systems and compiler design coursework.",
        ),
    )
    skill_fact = main.storage.vault.create_manual_fact(
        user_id,
        VaultFactCreate(
            entry_id=None,
            kind="skill",
            value_text="Python, FastAPI, PostgreSQL, Redis, Docker",
        ),
    )
    snapshot = main.storage.vault.get_approved_snapshot(user_id)
    return {
        "work_entry_id": work_entry.id,
        "edu_entry_id": edu_entry.id,
        "work_fact_id": work_fact.id,
        "edu_fact_id": edu_fact.id,
        "skill_fact_id": skill_fact.id,
        "vault_hash": snapshot.vault_hash,
    }


def _seed_user_draft(
    user_id: str,
    *,
    ready: bool = True,
    placeholder: bool = False,
    company: str = "Affirm",
    role: str = "Software Engineer I",
    source_url: str = "https://jobs.affirm.test/swe-1?utm_source=linkedin",
) -> dict:
    vault_data = _seed_vault_once(user_id)
    work_entry_id = vault_data["work_entry_id"]
    edu_entry_id = vault_data["edu_entry_id"]
    work_fact_id = vault_data["work_fact_id"]
    edu_fact_id = vault_data["edu_fact_id"]
    skill_fact_id = vault_data["skill_fact_id"]
    posting = main.storage.jobs.create_posting(
        user_id,
        raw_text="Build resilient payment APIs with Python, FastAPI, PostgreSQL, and Redis.",
        source_url=source_url,
        title=role,
        company=company,
        location="San Francisco, CA",
        work_mode="Hybrid",
        salary_range="$145k - $175k",
    )
    main.storage.jobs.update_requirements(
        user_id,
        posting.id,
        [
            PostingRequirement(
                id="req-1",
                category="required",
                interpretation="Build APIs in Python and FastAPI.",
                skills=["Python", "FastAPI"],
            ),
            PostingRequirement(
                id="req-2",
                category="preferred",
                interpretation="Work with PostgreSQL and Redis.",
                skills=["PostgreSQL", "Redis", "python"],
            ),
        ],
    )

    bullets = [
        DraftBullet(
            id="b-verified",
            text="Reduced payment checkout latency by 38% using Python and Redis.",
            fact_ids=[work_fact_id],
            claim_status="VERIFIED",
            user_confirmed=True,
            bold_spans=["38%"],
        )
    ]
    if not ready:
        bullets.append(
            DraftBullet(
                id="b-unconfirmed",
                text="Orchestrated Kubernetes clusters handling 100k requests per second.",
                fact_ids=[work_fact_id],
                claim_status="UNVERIFIED_SKILL",
                user_confirmed=False,
                unverified_tools=["Kubernetes"],
            )
        )
    if placeholder:
        bullets.append(
            DraftBullet(
                id="b-placeholder",
                text="Improved throughput by [X%] across distributed payment services.",
                fact_ids=[work_fact_id],
                claim_status="VERIFIED",
                user_confirmed=True,
            )
        )

    sections = DraftSections(
        skills=[
            SkillGroup(
                category="Languages & Backend",
                skills=["Python", "FastAPI", "PostgreSQL", "Redis", "Docker"],
                fact_ids=[skill_fact_id],
            )
        ],
        work=[
            DraftSectionEntry(
                entry_id=work_entry_id,
                kind="work",
                title="Backend Engineer",
                organization="Acme Systems",
                location="San Francisco, CA",
                start_date="Jan 2023",
                end_date="Present",
                is_current=True,
                bullets=bullets,
            )
        ],
        education=[
            DraftSectionEntry(
                entry_id=edu_entry_id,
                kind="education",
                title="B.S. Computer Science",
                organization="State University",
                location="San Francisco, CA",
                start_date="2019",
                end_date="2023",
                bullets=[
                    DraftBullet(
                        id="b-edu",
                        text="Completed distributed systems and compiler design coursework.",
                        fact_ids=[edu_fact_id],
                        claim_status="VERIFIED",
                        user_confirmed=True,
                    )
                ],
            )
        ],
    )
    snapshot = main.storage.vault.get_approved_snapshot(user_id)
    draft = main.storage.tailor.create_draft(
        user_id,
        job_posting_id=posting.id,
        vault_hash=snapshot.vault_hash,
        template_id="classic_ats",
        sections=sections,
        section_status={
            "skills": "complete",
            "work": "complete",
            "projects": "complete",
            "education": "complete",
        },
    )
    return {"posting": posting, "draft": draft}


def test_list_templates_public_and_returns_five(client):
    resp = client.get("/api/tailor/templates")
    assert resp.status_code == 200, resp.text
    templates = resp.json()
    assert len(templates) == 5
    ids = {item["id"] for item in templates}
    assert ids == {
        "classic_ats",
        "modern_minimal",
        "compact_1page",
        "executive_serif",
        "tech_structured",
    }
    defaults = [item for item in templates if item["is_default"]]
    assert len(defaults) == 1
    assert defaults[0]["id"] == "classic_ats"


def test_export_gate_409_blocks_unconfirmed_and_placeholder_drafts(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _fake_pdf_renderer)

    unconfirmed = _seed_user_draft(alpha_user["id"], ready=False)
    for path in (
        f"/api/tailor/drafts/{unconfirmed['draft'].id}/preview",
        f"/api/tailor/drafts/{unconfirmed['draft'].id}/preview?format=meta",
        f"/api/tailor/drafts/{unconfirmed['draft'].id}/export",
    ):
        resp = client.post(path, headers=alpha)
        assert resp.status_code == 409, f"Expected 409 for {path}, got {resp.status_code}: {resp.text}"
        detail = resp.json()["detail"]
        assert detail["error_type"] == "export_blocked"
        assert "b-unconfirmed" in detail["export_readiness"]["blocking_bullet_ids"]

    placeholder = _seed_user_draft(alpha_user["id"], ready=True, placeholder=True)
    for path in (
        f"/api/tailor/drafts/{placeholder['draft'].id}/preview",
        f"/api/tailor/drafts/{placeholder['draft'].id}/export",
    ):
        resp = client.post(path, headers=alpha)
        assert resp.status_code == 409, f"Expected 409 for {path}, got {resp.status_code}: {resp.text}"
        detail = resp.json()["detail"]
        assert detail["error_type"] == "export_blocked"
        assert "b-placeholder" in detail["export_readiness"]["blocking_bullet_ids"]


def test_preview_pdf_and_meta_and_503_when_libreoffice_unavailable(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    seeded = _seed_user_draft(alpha_user["id"], ready=True)
    draft_id = seeded["draft"].id

    # 1. Mocked LibreOffice PDF renderer -> PDF binary + metadata headers + meta JSON
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _fake_pdf_renderer)
    pdf_resp = client.post(
        f"/api/tailor/drafts/{draft_id}/preview",
        headers=alpha,
        json={"template_id": "modern_minimal"},
    )
    assert pdf_resp.status_code == 200, pdf_resp.text
    assert pdf_resp.headers["content-type"].startswith("application/pdf")
    assert pdf_resp.content.startswith(b"%PDF-")
    assert pdf_resp.headers["X-Page-Count"] == "1"
    assert pdf_resp.headers["X-Fill-Ratio"] == "0.9100"
    assert pdf_resp.headers["X-Template-Id"] == "modern_minimal"
    assert pdf_resp.headers["X-Trimmed-Bullets"] == "0"
    assert "X-Page-Count" in pdf_resp.headers["Access-Control-Expose-Headers"]

    meta_resp = client.post(
        f"/api/tailor/drafts/{draft_id}/preview?format=meta",
        headers=alpha,
        json={"template_id": "compact_1page"},
    )
    assert meta_resp.status_code == 200, meta_resp.text
    meta = meta_resp.json()
    assert meta["template_id"] == "compact_1page"
    assert meta["page_count"] == 1
    assert meta["fill_ratio"] == pytest.approx(0.91)
    assert meta["pdf_available"] is True
    assert meta["estimated_only"] is False

    # Preview must NOT persist any export or attachment rows
    assert main.storage.tailor.list_exports(alpha_user["id"]) == []

    # 2. LibreOffice unavailable -> format=pdf returns 503 while format=meta returns 200
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _unavailable_pdf_renderer)
    unavail_pdf = client.post(f"/api/tailor/drafts/{draft_id}/preview?format=pdf", headers=alpha)
    assert unavail_pdf.status_code == 503, unavail_pdf.text
    assert unavail_pdf.json()["detail"]["error_type"] == "pdf_renderer_unavailable"

    unavail_meta = client.post(f"/api/tailor/drafts/{draft_id}/preview?format=meta", headers=alpha)
    assert unavail_meta.status_code == 200, unavail_meta.text
    u_meta = unavail_meta.json()
    assert u_meta["pdf_available"] is False
    assert u_meta["estimated_only"] is True
    assert u_meta["page_count"] >= 1


def test_export_persists_docx_and_pdf_downloads_and_links_application(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    seeded = _seed_user_draft(alpha_user["id"], ready=True)
    draft_id = seeded["draft"].id
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _fake_pdf_renderer)

    exp_resp = client.post(
        f"/api/tailor/drafts/{draft_id}/export",
        headers=alpha,
        json={"template_id": "classic_ats"},
    )
    assert exp_resp.status_code == 200, exp_resp.text
    payload = exp_resp.json()
    export_obj = payload["export"]
    export_id = export_obj["id"]
    assert export_obj["draft_id"] == draft_id
    assert export_obj["template_id"] == "classic_ats"
    assert export_obj["docx_attachment_id"] is not None
    assert export_obj["pdf_attachment_id"] is not None
    assert export_obj["page_count"] == 1
    assert export_obj["fill_ratio"] == pytest.approx(0.91)
    assert payload["docx_download_url"] == f"/api/tailor/exports/{export_id}/download?format=docx"
    assert payload["pdf_download_url"] == f"/api/tailor/exports/{export_id}/download?format=pdf"
    assert payload["pdf_available"] is True
    assert payload["estimated_only"] is False

    # List endpoints
    draft_exports = client.get(f"/api/tailor/drafts/{draft_id}/exports", headers=alpha)
    assert draft_exports.status_code == 200
    assert [e["id"] for e in draft_exports.json()] == [export_id]

    all_exports = client.get("/api/tailor/exports", headers=alpha)
    assert all_exports.status_code == 200
    assert [e["id"] for e in all_exports.json()] == [export_id]

    # Download DOCX -> valid Word document with 0 tables and RFC 5987 Content-Disposition
    docx_dl = client.get(f"/api/tailor/exports/{export_id}/download?format=docx", headers=alpha)
    assert docx_dl.status_code == 200, docx_dl.text
    assert docx_dl.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    cd = docx_dl.headers["Content-Disposition"]
    assert "Sourav_Chandhok_Affirm_Software_Engineer_I.docx" in cd
    assert "filename*=UTF-8''" in cd
    assert "Content-Disposition" in docx_dl.headers["Access-Control-Expose-Headers"]

    doc = Document(io.BytesIO(docx_dl.content))
    assert len(doc.tables) == 0
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert "Sourav Chandhok" in full_text
    assert "38%" in full_text

    # Download PDF
    pdf_dl = client.get(f"/api/tailor/exports/{export_id}/download?format=pdf", headers=alpha)
    assert pdf_dl.status_code == 200, pdf_dl.text
    assert pdf_dl.headers["content-type"].startswith("application/pdf")
    assert pdf_dl.content.startswith(b"%PDF-")
    assert "Sourav_Chandhok_Affirm_Software_Engineer_I.pdf" in pdf_dl.headers["Content-Disposition"]

    # Link to tracker application (auto-creates new application from job posting)
    link_1 = client.post(
        f"/api/tailor/exports/{export_id}/link-application",
        headers=alpha,
        json={"status": "Applied"},
    )
    assert link_1.status_code == 200, link_1.text
    app_1 = link_1.json()
    assert app_1["tailored_export_id"] == export_id
    assert app_1["company"] == "Affirm"
    assert app_1["role"] == "Software Engineer I"
    assert app_1["status"] == "Applied"
    assert set(app_1["required_skills"]) == {"Python", "FastAPI", "PostgreSQL", "Redis"}

    # Second export + link updates existing application rather than duplicating
    exp_resp_2 = client.post(
        f"/api/tailor/drafts/{draft_id}/export",
        headers=alpha,
        json={"template_id": "tech_structured"},
    )
    assert exp_resp_2.status_code == 200
    export_id_2 = exp_resp_2.json()["export"]["id"]

    link_2 = client.post(
        f"/api/tailor/exports/{export_id_2}/link-application",
        headers=alpha,
    )
    assert link_2.status_code == 200, link_2.text
    app_2 = link_2.json()
    assert app_2["id"] == app_1["id"]
    assert app_2["tailored_export_id"] == export_id_2
    assert len(main.storage.applications.get_applications(user_id=alpha_user["id"])) == 1

    # Explicit application_id link works on a separate application
    other_app = main.storage.applications.add_application(
        ApplicationCreate(
            company="Stripe",
            role="Backend Engineer",
            status=ApplicationStatus.WISHLIST,
            url="https://stripe.test/jobs/backend",
        ),
        user_id=alpha_user["id"],
    )
    link_explicit = client.post(
        f"/api/tailor/exports/{export_id}/link-application",
        headers=alpha,
        json={"application_id": other_app.id},
    )
    assert link_explicit.status_code == 200, link_explicit.text
    assert link_explicit.json()["id"] == other_app.id
    assert link_explicit.json()["tailored_export_id"] == export_id

    # Export when LibreOffice is unavailable still persists DOCX, pdf_download_url is None, PDF download returns 503
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _unavailable_pdf_renderer)
    docx_only_resp = client.post(
        f"/api/tailor/drafts/{draft_id}/export",
        headers=alpha,
        json={"application_id": other_app.id},
    )
    assert docx_only_resp.status_code == 200, docx_only_resp.text
    docx_only = docx_only_resp.json()
    assert docx_only["pdf_available"] is False
    assert docx_only["pdf_download_url"] is None
    assert docx_only["estimated_only"] is True
    docx_only_id = docx_only["export"]["id"]
    assert client.get(f"/api/tailor/exports/{docx_only_id}/download?format=docx", headers=alpha).status_code == 200
    assert client.get(f"/api/tailor/exports/{docx_only_id}/download?format=pdf", headers=alpha).status_code == 503
    reloaded_other = main.storage.applications.get_application(other_app.id, user_id=alpha_user["id"])
    assert reloaded_other is not None and reloaded_other.tailored_export_id == docx_only_id


def test_export_rollback_on_upload_failure_leaves_zero_orphans(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    seeded = _seed_user_draft(alpha_user["id"], ready=True)
    draft_id = seeded["draft"].id
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _fake_pdf_renderer)

    original_upload = main.object_storage.upload_file
    call_count = {"n": 0}

    def fail_on_pdf_upload(content_bytes, filename, content_type=None, user_id=None):
        call_count["n"] += 1
        if filename.endswith(".pdf"):
            raise RuntimeError(
                "Simulated R2 outage on bucket=prod-secret-bucket endpoint=https://secret.r2.internal"
            )
        return original_upload(
            content_bytes=content_bytes,
            filename=filename,
            content_type=content_type,
            user_id=user_id,
        )

    monkeypatch.setattr(main.object_storage, "upload_file", fail_on_pdf_upload)

    resp = client.post(f"/api/tailor/drafts/{draft_id}/export", headers=alpha)
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == "Storage service temporarily unavailable."
    assert "prod-secret-bucket" not in resp.text
    assert "secret.r2.internal" not in resp.text
    assert call_count["n"] == 2

    # Zero tailored_exports rows created
    assert main.storage.tailor.list_exports(alpha_user["id"]) == []

    # Zero attachment rows left (neither active nor reserved nor failed)
    with main.storage._get_cursor() as cur:
        cur.execute(
            main.storage._format_sql("SELECT COUNT(*) FROM attachments WHERE user_id = ?"),
            (alpha_user["id"],),
        )
        assert cur.fetchone()[0] == 0

    # Zero files left on local FakeObjectStorage disk
    root = Path(main.object_storage.root)
    leftover_files = [p for p in root.rglob("*") if p.is_file()] if root.exists() else []
    assert leftover_files == []


def test_multi_tenant_401_404_and_cross_tenant_application_link_rejected(two_users, monkeypatch):
    client, alpha, beta = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    beta_user = main.storage.get_user_by_email("beta@example.test")
    seeded = _seed_user_draft(alpha_user["id"], ready=True)
    draft_id = seeded["draft"].id
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _fake_pdf_renderer)

    exp = client.post(f"/api/tailor/drafts/{draft_id}/export", headers=alpha).json()["export"]
    export_id = exp["id"]

    beta_app = main.storage.applications.add_application(
        ApplicationCreate(company="BetaCo", role="Engineer"),
        user_id=beta_user["id"],
    )

    # 1. Unauthenticated 401 on all 6 authenticated new routes
    unauth_cases = [
        ("POST", f"/api/tailor/drafts/{draft_id}/preview", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/export", None),
        ("GET", f"/api/tailor/drafts/{draft_id}/exports", None),
        ("GET", "/api/tailor/exports", None),
        ("GET", f"/api/tailor/exports/{export_id}/download?format=docx", None),
        ("POST", f"/api/tailor/exports/{export_id}/link-application", None),
    ]
    for method, path, body in unauth_cases:
        resp = client.request(method, path, json=body)
        assert resp.status_code == 401, f"Expected 401 for {method} {path}, got {resp.status_code}"

    # 2. Cross-tenant 404 for Beta on Alpha's resources (and empty list for GET /exports)
    assert client.get("/api/tailor/exports", headers=beta).json() == []

    foreign_cases = [
        ("POST", f"/api/tailor/drafts/{draft_id}/preview", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/export", None),
        ("GET", f"/api/tailor/drafts/{draft_id}/exports", None),
        ("GET", f"/api/tailor/exports/{export_id}/download?format=docx", None),
        ("GET", f"/api/tailor/exports/{export_id}/download?format=pdf", None),
        ("POST", f"/api/tailor/exports/{export_id}/link-application", None),
        ("POST", f"/api/tailor/exports/{export_id}/link-application", {"application_id": beta_app.id}),
    ]
    for method, path, body in foreign_cases:
        resp = client.request(method, path, headers=beta, json=body)
        assert resp.status_code == 404, f"Expected 404 for Beta {method} {path}, got {resp.status_code}: {resp.text}"

    # Alpha cannot link export to Beta's application
    cross_link = client.post(
        f"/api/tailor/exports/{export_id}/link-application",
        headers=alpha,
        json={"application_id": beta_app.id},
    )
    assert cross_link.status_code == 404

    # Alpha cannot pass Beta's application_id into /export
    cross_export = client.post(
        f"/api/tailor/drafts/{draft_id}/export",
        headers=alpha,
        json={"application_id": beta_app.id},
    )
    assert cross_export.status_code == 404

    # 3. Beta cannot attach Alpha's tailored_export_id via ApplicationsRepository or /api/applications
    with pytest.raises(ValueError, match="Tailored export not found for user."):
        main.storage.applications.add_application(
            ApplicationCreate(company="EvilCo", role="SWE", tailored_export_id=export_id),
            user_id=beta_user["id"],
        )

    with pytest.raises(ValueError, match="Tailored export not found for user."):
        main.storage.applications.update_application(
            beta_app.id,
            {"tailored_export_id": export_id},
            user_id=beta_user["id"],
        )

    api_add = client.post(
        "/api/applications",
        headers=beta,
        json={"company": "EvilCo", "role": "SWE", "tailored_export_id": export_id},
    )
    assert api_add.status_code == 400, api_add.text
    assert "Tailored export not found" in api_add.json()["detail"]

    api_patch = client.patch(
        f"/api/applications/{beta_app.id}",
        headers=beta,
        json={"tailored_export_id": export_id},
    )
    assert api_patch.status_code == 400, api_patch.text
    assert "Tailored export not found" in api_patch.json()["detail"]

    # 4. TailorRepository rejects non-active (reserved) attachment
    reserved_att = main.storage.reserve_upload_bytes(
        user_id=alpha_user["id"],
        size_bytes=128,
        max_storage_bytes=10 * 1024 * 1024,
        original_filename="unfinalized.docx",
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        storage_backend="local",
    )
    with pytest.raises(ValueError, match="Attachment not found for user."):
        main.storage.tailor.create_export(
            alpha_user["id"],
            draft_id=draft_id,
            draft_revision=1,
            template_id="classic_ats",
            docx_attachment_id=reserved_att.id,
        )


def test_export_rate_limit_429(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    seeded = _seed_user_draft(alpha_user["id"], ready=True)
    draft_id = seeded["draft"].id
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _fake_pdf_renderer)

    limiter = RateLimiter(main.storage)
    for _ in range(20):
        allowed, _, _ = limiter.check("user_export_ops", alpha_user["id"], limit=20, window_seconds=60)
        assert allowed is True

    resp_preview = client.post(f"/api/tailor/drafts/{draft_id}/preview?format=meta", headers=alpha)
    assert resp_preview.status_code == 429, resp_preview.text
    assert int(resp_preview.headers["Retry-After"]) >= 1

    resp_export = client.post(f"/api/tailor/drafts/{draft_id}/export", headers=alpha)
    assert resp_export.status_code == 429, resp_export.text
    assert int(resp_export.headers["Retry-After"]) >= 1


def test_build_export_filename_and_quota_and_db_rollback(two_users, monkeypatch):
    assert (
        build_export_filename("Sourav Chandhok", "Affirm", "Software Engineer I", "docx")
        == "Sourav_Chandhok_Affirm_Software_Engineer_I.docx"
    )
    assert build_export_filename("", "", "", "pdf") == "Tailored_Resume.pdf"
    long_name = build_export_filename("A" * 60, "B" * 60, "C" * 60, "docx")
    assert len(long_name) <= 100
    assert long_name.endswith(".docx")

    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    seeded = _seed_user_draft(alpha_user["id"], ready=True)
    draft_id = seeded["draft"].id
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _fake_pdf_renderer)

    # Storage quota exceeded -> HTTP 400 and zero leaked blobs/rows
    monkeypatch.setattr(main, "MAX_USER_STORAGE_BYTES", 10)
    quota_resp = client.post(f"/api/tailor/drafts/{draft_id}/export", headers=alpha)
    assert quota_resp.status_code == 400, quota_resp.text
    assert main.storage.tailor.list_exports(alpha_user["id"]) == []

    # Rollback when linking application fails after create_export -> zero exports, attachments, blobs
    monkeypatch.setattr(main, "MAX_USER_STORAGE_BYTES", 50 * 1024 * 1024)
    owned_app = main.storage.applications.add_application(
        ApplicationCreate(company="Affirm", role="Software Engineer I"),
        user_id=alpha_user["id"],
    )

    def fail_update(*args, **kwargs):
        raise RuntimeError("Simulated DB failure while linking application")

    monkeypatch.setattr(main.storage.applications, "update_application", fail_update)
    fail_resp = client.post(
        f"/api/tailor/drafts/{draft_id}/export",
        headers=alpha,
        json={"application_id": owned_app.id},
    )
    assert fail_resp.status_code == 500, fail_resp.text
    assert fail_resp.json()["detail"] == "Internal server error."
    assert "Simulated DB failure" not in fail_resp.text
    assert main.storage.tailor.list_exports(alpha_user["id"]) == []
    with main.storage._get_cursor() as cur:
        cur.execute(
            main.storage._format_sql("SELECT COUNT(*) FROM attachments WHERE user_id = ?"),
            (alpha_user["id"],),
        )
        assert cur.fetchone()[0] == 0
    root = Path(main.object_storage.root)
    leftover = [p for p in root.rglob("*") if p.is_file()] if root.exists() else []
    assert leftover == []

    # PdfConversionError returns generic HTTP 500 without leaking internal paths or stderr
    def broken_pdf_renderer(docx_bytes, margin_top_in, margin_bottom_in):
        raise PdfConversionError(
            "soffice crashed at /tmp/jhg-lo-secret/input.docx: internal stderr trace"
        )

    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: broken_pdf_renderer)
    for path in (
        f"/api/tailor/drafts/{draft_id}/preview",
        f"/api/tailor/drafts/{draft_id}/export",
    ):
        err_resp = client.post(path, headers=alpha)
        assert err_resp.status_code == 500, err_resp.text
        assert err_resp.json()["detail"] == "PDF rendering failed. Please try again or export DOCX."
        assert "/tmp/jhg-lo-secret" not in err_resp.text
        assert "internal stderr trace" not in err_resp.text

    # Empty 0-byte PDF output is never persisted as an active PDF attachment
    def empty_pdf_renderer(docx_bytes, margin_top_in, margin_bottom_in):
        return PdfRenderResult(
            pdf_bytes=b"",
            metrics=PdfLayoutMetrics(
                page_count=1,
                fill_ratio=0.90,
                min_y_pt=85.0,
                max_y_pt=771.84,
                page_height_pt=792.0,
                text_char_count=1000,
            ),
        )

    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: empty_pdf_renderer)
    zero_pdf_resp = client.post(f"/api/tailor/drafts/{draft_id}/export", headers=alpha)
    assert zero_pdf_resp.status_code == 200, zero_pdf_resp.text
    zero_pdf_body = zero_pdf_resp.json()
    assert zero_pdf_body["pdf_available"] is False
    assert zero_pdf_body["export"]["pdf_attachment_id"] is None
    assert zero_pdf_body["pdf_download_url"] is None


def test_delete_draft_cleans_up_export_blobs_attachments_and_application_link(
    two_users, monkeypatch
):
    client, alpha, beta = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    seeded = _seed_user_draft(alpha_user["id"], ready=True)
    draft_id = seeded["draft"].id
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _fake_pdf_renderer)

    exp_resp = client.post(f"/api/tailor/drafts/{draft_id}/export", headers=alpha)
    assert exp_resp.status_code == 200, exp_resp.text
    export_obj = exp_resp.json()["export"]
    export_id = export_obj["id"]
    docx_att_id = export_obj["docx_attachment_id"]
    pdf_att_id = export_obj["pdf_attachment_id"]
    assert docx_att_id and pdf_att_id

    link_resp = client.post(
        f"/api/tailor/exports/{export_id}/link-application",
        headers=alpha,
        json={"status": "Applied"},
    )
    assert link_resp.status_code == 200, link_resp.text
    app_id = link_resp.json()["id"]
    assert link_resp.json()["tailored_export_id"] == export_id

    root = Path(main.object_storage.root)
    disk_files_before = [p for p in root.rglob("*") if p.is_file()]
    assert len(disk_files_before) == 2

    # Fail-closed check on ApplicationsRepository.clear_tailored_export_references
    with pytest.raises(ValueError):
        main.storage.applications.clear_tailored_export_references("", [export_id])
    assert main.storage.applications.clear_tailored_export_references(alpha_user["id"], []) == 0

    # Cross-tenant delete must return 404 and leave Alpha's blobs, attachments, and app link untouched
    beta_del = client.delete(f"/api/tailor/drafts/{draft_id}", headers=beta)
    assert beta_del.status_code == 404, beta_del.text
    assert main.storage.tailor.get_draft(alpha_user["id"], draft_id) is not None
    assert main.storage.get_attachment(docx_att_id, user_id=alpha_user["id"]) is not None
    assert main.storage.get_attachment(pdf_att_id, user_id=alpha_user["id"]) is not None
    assert len([p for p in root.rglob("*") if p.is_file()]) == 2
    app_still_linked = main.storage.applications.get_application(
        app_id, user_id=alpha_user["id"]
    )
    assert app_still_linked is not None and app_still_linked.tailored_export_id == export_id

    # Owner delete removes blobs, attachment rows (freeing quota), export row, and clears app link
    alpha_del = client.delete(f"/api/tailor/drafts/{draft_id}", headers=alpha)
    assert alpha_del.status_code == 200, alpha_del.text
    assert alpha_del.json() == {"success": True}

    assert main.storage.tailor.get_draft(alpha_user["id"], draft_id) is None
    assert main.storage.tailor.list_exports(alpha_user["id"]) == []
    assert main.storage.get_attachment(docx_att_id, user_id=alpha_user["id"]) is None
    assert main.storage.get_attachment(pdf_att_id, user_id=alpha_user["id"]) is None
    with main.storage._get_cursor() as cur:
        cur.execute(
            main.storage._format_sql("SELECT COUNT(*) FROM attachments WHERE user_id = ?"),
            (alpha_user["id"],),
        )
        assert cur.fetchone()[0] == 0

    disk_files_after = [p for p in root.rglob("*") if p.is_file()] if root.exists() else []
    assert disk_files_after == []

    unlinked_app = main.storage.applications.get_application(
        app_id, user_id=alpha_user["id"]
    )
    assert unlinked_app is not None
    assert unlinked_app.tailored_export_id is None


def test_delete_job_cleans_up_export_blobs_attachments_and_application_links(
    two_users, monkeypatch
):
    client, alpha, beta = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    seeded = _seed_user_draft(alpha_user["id"], ready=True)
    posting_id = seeded["posting"].id
    draft_1 = seeded["draft"]
    monkeypatch.setattr(tailor_router, "_get_pdf_renderer", lambda: _fake_pdf_renderer)

    # Create a second draft under the same job posting to verify multi-draft cleanup
    draft_2 = main.storage.tailor.create_draft(
        alpha_user["id"],
        job_posting_id=posting_id,
        vault_hash=draft_1.vault_hash,
        template_id="modern_minimal",
        sections=draft_1.sections,
        section_status=draft_1.section_status,
    )

    exp_1 = client.post(f"/api/tailor/drafts/{draft_1.id}/export", headers=alpha)
    assert exp_1.status_code == 200, exp_1.text
    exp_1_obj = exp_1.json()["export"]

    exp_2 = client.post(f"/api/tailor/drafts/{draft_2.id}/export", headers=alpha)
    assert exp_2.status_code == 200, exp_2.text
    exp_2_obj = exp_2.json()["export"]

    # Link both exports to two separate tracker applications
    app_1 = client.post(
        f"/api/tailor/exports/{exp_1_obj['id']}/link-application",
        headers=alpha,
        json={"status": "Applied"},
    ).json()
    app_2 = main.storage.applications.add_application(
        ApplicationCreate(
            company="Affirm Secondary",
            role="Backend Engineer",
            status=ApplicationStatus.WISHLIST,
            url="https://jobs.affirm.test/backend-2",
            tailored_export_id=exp_2_obj["id"],
        ),
        user_id=alpha_user["id"],
    )
    assert app_1["tailored_export_id"] == exp_1_obj["id"]
    assert app_2.tailored_export_id == exp_2_obj["id"]

    root = Path(main.object_storage.root)
    assert len([p for p in root.rglob("*") if p.is_file()]) == 4

    # Cross-tenant job delete returns 404 without disturbing Alpha's resources
    beta_del = client.delete(f"/api/v3/jobs/{posting_id}", headers=beta)
    assert beta_del.status_code == 404, beta_del.text
    assert main.storage.jobs.get_posting(alpha_user["id"], posting_id) is not None
    assert len(main.storage.tailor.list_drafts(alpha_user["id"], job_posting_id=posting_id)) == 2
    assert len(main.storage.tailor.list_exports(alpha_user["id"])) == 2
    assert len([p for p in root.rglob("*") if p.is_file()]) == 4

    # Owner job delete cleans up all blobs, attachments, app links, and cascades drafts/exports
    alpha_del = client.delete(f"/api/v3/jobs/{posting_id}", headers=alpha)
    assert alpha_del.status_code == 200, alpha_del.text
    assert alpha_del.json() == {"success": True}

    assert main.storage.jobs.get_posting(alpha_user["id"], posting_id) is None
    assert main.storage.tailor.list_drafts(alpha_user["id"], job_posting_id=posting_id) == []
    assert main.storage.tailor.list_exports(alpha_user["id"]) == []
    with main.storage._get_cursor() as cur:
        cur.execute(
            main.storage._format_sql("SELECT COUNT(*) FROM attachments WHERE user_id = ?"),
            (alpha_user["id"],),
        )
        assert cur.fetchone()[0] == 0

    disk_files_after = [p for p in root.rglob("*") if p.is_file()] if root.exists() else []
    assert disk_files_after == []

    reloaded_app_1 = main.storage.applications.get_application(
        app_1["id"], user_id=alpha_user["id"]
    )
    reloaded_app_2 = main.storage.applications.get_application(
        app_2.id, user_id=alpha_user["id"]
    )
    assert reloaded_app_1 is not None and reloaded_app_1.tailored_export_id is None
    assert reloaded_app_2 is not None and reloaded_app_2.tailored_export_id is None
