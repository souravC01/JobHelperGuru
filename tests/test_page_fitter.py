import copy
import io
import zipfile
from typing import Dict, List, Optional, Set

import docx
import pytest

from backend.models_tailor import (
    DraftBullet,
    DraftSectionEntry,
    DraftSections,
    ExportReadiness,
    SkillGroup,
    TailoredDraft,
    TemplateId,
)
from backend.models_vault import (
    ApprovedVaultFact,
    ApprovedVaultSnapshot,
    VaultContactProfile,
    VaultEntry,
)
from backend.services.page_fitter import (
    EXPAND_HINT_THRESHOLD,
    MAX_FIT_PASSES,
    TARGET_MIN_FILL_RATIO,
    ExportBlockedError,
    FitRenderResult,
    _find_unused_vault_entries,
    _pick_next_trimmable_bullet,
    estimate_layout_metrics,
    fit_and_render_resume,
    has_renderable_content,
)
from backend.services.pdf_renderer import (
    LibreOfficeUnavailableError,
    PdfConversionError,
    PdfLayoutMetrics,
    PdfRenderResult,
)
from backend.services.resume_templates import (
    VALID_TEMPLATE_IDS,
    LayoutParams,
    get_template_spec,
)

FAKE_PDF_BYTES = b"%PDF-1.4\n%fake-pdf\n%%EOF\n"


def _sample_contact() -> VaultContactProfile:
    return VaultContactProfile(
        full_name="Sourav Chandhok",
        phone="555-123-4567",
        email="sourav@example.com",
        location="Toronto, ON",
        linkedin_url="https://www.linkedin.com/in/sourav-chandhok",
        github_url="https://github.com/souravchandhok",
        portfolio_url="https://sourav.dev",
    )


def _make_draft(
    sections: DraftSections,
    *,
    template_id: TemplateId = "classic_ats",
) -> TailoredDraft:
    return TailoredDraft(
        id="draft-1",
        user_id="user-1",
        job_posting_id="job-1",
        template_id=template_id,
        sections=sections,
        vault_hash="vh-abc123",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _read_all_zip_xml(docx_bytes: bytes) -> str:
    parts: List[str] = []
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        for name in zf.namelist():
            if name.endswith(".xml") or name.endswith(".rels"):
                parts.append(zf.read(name).decode("utf-8", errors="ignore"))
    return "\n".join(parts)


def _inspect_docx_layout(docx_bytes: bytes, spec=None) -> Dict[str, float]:
    doc = docx.Document(io.BytesIO(docx_bytes))
    sec = doc.sections[0]
    bullet_paras = [p for p in doc.paragraphs if p.text.startswith("\u2022 ")]
    body_font_pt = float(doc.styles["Normal"].font.size.pt) if doc.styles["Normal"].font.size else 10.5
    line_spacing = 1.08
    bullet_space_after_pt = 2.0
    if bullet_paras:
        pf = bullet_paras[0].paragraph_format
        if isinstance(pf.line_spacing, (int, float)):
            line_spacing = float(pf.line_spacing)
        if pf.space_after is not None:
            bullet_space_after_pt = float(pf.space_after.pt)

    name_font_pt = (
        float(doc.paragraphs[0].runs[0].font.size.pt)
        if doc.paragraphs and doc.paragraphs[0].runs and doc.paragraphs[0].runs[0].font.size
        else 16.0
    )
    contact_font_pt = (
        float(doc.paragraphs[1].runs[0].font.size.pt)
        if len(doc.paragraphs) > 1 and doc.paragraphs[1].runs and doc.paragraphs[1].runs[0].font.size
        else 10.0
    )

    heading_font_pt = body_font_pt
    section_space_before_pt = 6.0
    section_space_after_pt = 2.5
    entry_space_before_pt = 3.0
    entry_space_after_pt = 1.0

    if spec is not None:
        heading_titles = {
            (title.upper() if spec.heading_uppercase else title)
            for title in spec.section_titles.values()
        }
        for p in doc.paragraphs:
            if p.text.strip() in heading_titles:
                if p.runs and p.runs[0].font.size:
                    heading_font_pt = float(p.runs[0].font.size.pt)
                if p.paragraph_format.space_before is not None:
                    section_space_before_pt = float(p.paragraph_format.space_before.pt)
                if p.paragraph_format.space_after is not None:
                    section_space_after_pt = float(p.paragraph_format.space_after.pt)
                break
        for p in doc.paragraphs:
            if p.paragraph_format.keep_with_next and p.text.strip() not in heading_titles and p != doc.paragraphs[0]:
                if p.paragraph_format.space_before is not None:
                    entry_space_before_pt = float(p.paragraph_format.space_before.pt)
                if p.paragraph_format.space_after is not None:
                    entry_space_after_pt = float(p.paragraph_format.space_after.pt)
                break

    return {
        "margin_top_in": round(float(sec.top_margin.inches), 3),
        "margin_bottom_in": round(float(sec.bottom_margin.inches), 3),
        "margin_left_in": round(float(sec.left_margin.inches), 3),
        "margin_right_in": round(float(sec.right_margin.inches), 3),
        "body_font_pt": round(body_font_pt, 2),
        "heading_font_pt": round(heading_font_pt, 2),
        "name_font_pt": round(name_font_pt, 2),
        "contact_font_pt": round(contact_font_pt, 2),
        "section_space_before_pt": round(section_space_before_pt, 2),
        "section_space_after_pt": round(section_space_after_pt, 2),
        "entry_space_before_pt": round(entry_space_before_pt, 2),
        "entry_space_after_pt": round(entry_space_after_pt, 2),
        "line_spacing": round(line_spacing, 3),
        "bullet_space_after_pt": round(bullet_space_after_pt, 2),
        "bullet_count": float(len(bullet_paras)),
        "paragraph_count": float(len(doc.paragraphs)),
    }


def _make_metrics(
    *,
    page_count: int,
    fill_ratio: float,
    margin_top_in: float = 0.28,
    margin_bottom_in: float = 0.28,
) -> PdfLayoutMetrics:
    top_edge = 792.0 - margin_top_in * 72.0
    bottom_edge = margin_bottom_in * 72.0
    printable_height = max(1.0, top_edge - bottom_edge)
    min_y = max(bottom_edge, top_edge - fill_ratio * printable_height)
    return PdfLayoutMetrics(
        page_count=page_count,
        fill_ratio=round(fill_ratio, 4),
        min_y_pt=round(min_y, 2),
        max_y_pt=round(top_edge, 2),
        page_height_pt=792.0,
        text_char_count=1800,
    )


def _new_grad_sections() -> DraftSections:
    return DraftSections(
        education=[
            DraftSectionEntry(
                entry_id="edu-1",
                kind="education",
                title="B.Sc. Computer Science",
                organization="University of Waterloo",
                location="Waterloo, ON",
                start_date="Sep 2021",
                end_date="Apr 2025",
                bullets=[
                    DraftBullet(
                        id="edu-b1",
                        text="Relevant Coursework: Distributed Systems, Operating Systems, Databases, Algorithms (GPA 3.9/4.0).",
                        bold_spans=["Distributed Systems", "GPA 3.9/4.0"],
                    )
                ],
            )
        ],
        skills=[
            SkillGroup(
                category="Languages",
                skills=["Python", "TypeScript", "Java", "SQL", "C++"],
            ),
            SkillGroup(
                category="Frameworks & Cloud",
                skills=["FastAPI", "React", "Node.js", "PostgreSQL", "Docker", "AWS"],
            ),
        ],
        work=[
            DraftSectionEntry(
                entry_id="work-1",
                kind="internship",
                title="Software Engineering Intern",
                organization="FinStream Inc.",
                location="Toronto, ON",
                start_date="May 2024",
                end_date="Aug 2024",
                bullets=[
                    DraftBullet(
                        id="w1-b1",
                        text="Built backend microservices in Python and FastAPI supporting payment reconciliation across 12 partner banks.",
                        is_summary=True,
                        bold_spans=["Python", "FastAPI"],
                    ),
                    DraftBullet(
                        id="w1-b2",
                        text="Implemented idempotent webhook processors backed by PostgreSQL, handling 55k daily events with zero duplicates.",
                        bold_spans=["PostgreSQL", "55k daily events"],
                    ),
                    DraftBullet(
                        id="w1-b3",
                        text="Automated integration test pipelines in GitHub Actions and Docker, reducing pre-release regressions by 38%.",
                        bold_spans=["GitHub Actions", "38%"],
                    ),
                ],
            )
        ],
        projects=[
            DraftSectionEntry(
                entry_id="proj-1",
                kind="project",
                title="JobHelperGuru AI Copilot",
                organization="Python, FastAPI, React, PostgreSQL",
                project_url="https://github.com/souravchandhok/jobhelper",
                bullets=[
                    DraftBullet(
                        id="p1-b1",
                        text="Engineered a deterministic evidence-grounded resume tailoring pipeline with zero hallucinated skills.",
                        bold_spans=["evidence-grounded"],
                    ),
                    DraftBullet(
                        id="p1-b2",
                        text="Built an ATS-calibrated DOCX and PDF layout controller converging to a balanced single page.",
                        bold_spans=["DOCX and PDF"],
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="proj-2",
                kind="project",
                title="Distributed Cache Engine",
                organization="Go, gRPC, Docker",
                project_url="https://github.com/souravchandhok/distcache",
                bullets=[
                    DraftBullet(
                        id="p2-b1",
                        text="Designed a consistent-hashing in-memory key-value store serving 40k reads/sec across 5 Docker nodes.",
                        bold_spans=["40k reads/sec"],
                    ),
                    DraftBullet(
                        id="p2-b2",
                        text="Added write-ahead logging and snapshot recovery to keep restart recovery under 2 seconds.",
                        bold_spans=["under 2 seconds"],
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="proj-3",
                kind="project",
                title="Campus Transit Tracker",
                organization="TypeScript, React, Node.js",
                project_url="https://github.com/souravchandhok/transit",
                bullets=[
                    DraftBullet(
                        id="p3-b1",
                        text="Created a real-time bus arrival tracker ingesting GTFS feeds for 18 campus routes used by 1,200 students.",
                        bold_spans=["1,200 students"],
                    ),
                    DraftBullet(
                        id="p3-b2",
                        text="Optimized map polling with WebSocket deltas to cut mobile client payload size by 62%.",
                        bold_spans=["62%"],
                    ),
                ],
            ),
        ],
    )


def _early_career_sections() -> DraftSections:
    return DraftSections(
        education=[
            DraftSectionEntry(
                entry_id="edu-1",
                kind="education",
                title="B.Eng. Software Engineering",
                organization="McMaster University",
                location="Hamilton, ON",
                start_date="Sep 2018",
                end_date="Apr 2022",
                bullets=[
                    DraftBullet(
                        id="edu-b1",
                        text="Graduated with Distinction; Teaching Assistant for Data Structures and Software Architecture.",
                    )
                ],
            )
        ],
        skills=[
            SkillGroup(category="Languages", skills=["Python", "TypeScript", "Java", "SQL", "Go"]),
            SkillGroup(
                category="Backend & Data",
                skills=["FastAPI", "Spring Boot", "PostgreSQL", "Redis", "Kafka", "GraphQL"],
            ),
            SkillGroup(
                category="Cloud & DevOps",
                skills=["AWS", "Docker", "Kubernetes", "Terraform", "GitHub Actions"],
            ),
        ],
        work=[
            DraftSectionEntry(
                entry_id="work-1",
                kind="work",
                title="Software Engineer II",
                organization="CloudScale Systems",
                location="Toronto, ON",
                start_date="Jun 2023",
                end_date="",
                is_current=True,
                bullets=[
                    DraftBullet(
                        id="ec-w1-b1",
                        text="Owned core ingestion APIs in Python and FastAPI processing 180k daily telemetry requests at 99.95% uptime.",
                        is_summary=True,
                        bold_spans=["FastAPI", "180k daily telemetry requests"],
                    ),
                    DraftBullet(
                        id="ec-w1-b2",
                        text="Re-architected PostgreSQL indexing and Redis caching layers, cutting p95 query latency from 420ms to 95ms.",
                        bold_spans=["PostgreSQL", "95ms"],
                    ),
                    DraftBullet(
                        id="ec-w1-b3",
                        text="Migrated 14 backend services to containerized Kubernetes deployments with zero-downtime blue-green rollouts.",
                        bold_spans=["Kubernetes", "14 backend services"],
                    ),
                    DraftBullet(
                        id="ec-w1-b4",
                        text="Mentored 3 junior engineers through design reviews and standardized CI/CD quality gates across 6 repositories.",
                        bold_spans=["3 junior engineers"],
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="work-2",
                kind="work",
                title="Software Engineer I",
                organization="DataPulse Labs",
                location="Toronto, ON",
                start_date="May 2022",
                end_date="May 2023",
                bullets=[
                    DraftBullet(
                        id="ec-w2-b1",
                        text="Developed TypeScript and React analytics dashboards visualizing real-time pipeline health for 45 enterprise teams.",
                        is_summary=True,
                        bold_spans=["TypeScript", "React"],
                    ),
                    DraftBullet(
                        id="ec-w2-b2",
                        text="Built Kafka consumers to aggregate billing usage metrics, reducing monthly reconciliation runtime from 4 hours to 18 minutes.",
                        bold_spans=["Kafka", "18 minutes"],
                    ),
                    DraftBullet(
                        id="ec-w2-b3",
                        text="Added automated Playwright smoke tests catching 22 critical UI regressions before production deployment.",
                        bold_spans=["Playwright"],
                    ),
                ],
            ),
        ],
        projects=[
            DraftSectionEntry(
                entry_id="proj-1",
                kind="project",
                title="QueryScope Profiler",
                organization="Python, PostgreSQL, React",
                project_url="https://github.com/souravchandhok/queryscope",
                bullets=[
                    DraftBullet(
                        id="ec-p1-b1",
                        text="Built a SQL explain-plan visualizer highlighting sequential scans and suggesting composite indexes automatically.",
                    ),
                    DraftBullet(
                        id="ec-p1-b2",
                        text="Integrated GitHub PR annotations to warn developers when schema migrations introduce unindexed foreign keys.",
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="proj-2",
                kind="project",
                title="LogStream Alerting CLI",
                organization="Go, Redis, Docker",
                bullets=[
                    DraftBullet(
                        id="ec-p2-b1",
                        text="Implemented a streaming log anomaly detector evaluating 15k lines/sec with sliding-window threshold alerts.",
                    ),
                    DraftBullet(
                        id="ec-p2-b2",
                        text="Packaged reproducible Docker Compose benchmarks validating alert latency under 150ms.",
                    ),
                ],
            ),
        ],
    )


def _senior_sections() -> DraftSections:
    return DraftSections(
        education=[
            DraftSectionEntry(
                entry_id="edu-1",
                kind="education",
                title="B.Sc. Computer Science",
                organization="University of Toronto",
                location="Toronto, ON",
                start_date="Sep 2013",
                end_date="Apr 2017",
                bullets=[],
            )
        ],
        skills=[
            SkillGroup(
                category="Languages",
                skills=["Python", "Go", "Java", "TypeScript", "SQL"],
            ),
            SkillGroup(
                category="Architecture & Data",
                skills=["Microservices", "Kafka", "PostgreSQL", "Redis", "gRPC", "GraphQL", "Snowflake"],
            ),
            SkillGroup(
                category="Infrastructure",
                skills=["AWS", "Kubernetes", "Terraform", "Docker", "CI/CD", "Datadog"],
            ),
        ],
        work=[
            DraftSectionEntry(
                entry_id="sr-w1",
                kind="work",
                title="Staff Software Engineer",
                organization="Apex Cloud Infrastructure",
                location="Toronto, ON",
                start_date="Jan 2023",
                end_date="",
                is_current=True,
                bullets=[
                    DraftBullet(
                        id="sr-w1-b1",
                        text="Led architecture for multi-region control plane services in Go and Kubernetes serving 2.4M daily API requests across 14 global availability zones.",
                        is_summary=True,
                        bold_spans=["Go", "Kubernetes", "2.4M daily API requests"],
                    ),
                    DraftBullet(
                        id="sr-w1-b2",
                        text="Redesigned tenant isolation and distributed rate-limiting gateways with Redis and Envoy, cutting noisy-neighbor incidents by 78% year-over-year.",
                        bold_spans=["78%"],
                    ),
                    DraftBullet(
                        id="sr-w1-b3",
                        text="Drove AWS compute right-sizing, autoscaling policy tuning, and spot-fleet adoption across 18 core microservices, saving $420k annually in cloud spend.",
                        bold_spans=["$420k annually"],
                    ),
                    DraftBullet(
                        id="sr-w1-b4",
                        text="Established architecture RFC governance, incident post-mortem standards, and mentored 8 senior engineers across platform and site reliability squads.",
                        bold_spans=["8 senior engineers"],
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="sr-w2",
                kind="work",
                title="Senior Software Engineer",
                organization="NorthStar Payments",
                location="Toronto, ON",
                start_date="Mar 2020",
                end_date="Dec 2022",
                bullets=[
                    DraftBullet(
                        id="sr-w2-b1",
                        text="Architected real-time ledger settlement pipelines using Java, Kafka, and PostgreSQL handling $1.8B annual volume with strict idempotency guarantees.",
                        is_summary=True,
                        bold_spans=["Kafka", "PostgreSQL", "$1.8B annual volume"],
                    ),
                    DraftBullet(
                        id="sr-w2-b2",
                        text="Eliminated distributed database deadlocks through deterministic lock ordering and partitioned write queues, improving peak checkout throughput by 3.2x.",
                        bold_spans=["3.2x"],
                    ),
                    DraftBullet(
                        id="sr-w2-b3",
                        text="Built automated cross-region disaster-recovery failover drills and runbooks reducing regional recovery time objective from 45 minutes down to 6 minutes.",
                        bold_spans=["6 minutes"],
                    ),
                    DraftBullet(
                        id="sr-w2-b4",
                        text="Partnered with security and compliance teams to ship cryptographically chained immutable audit trails passing SOC 2 Type II audits with zero findings.",
                        bold_spans=["SOC 2 Type II"],
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="sr-w3",
                kind="work",
                title="Software Engineer",
                organization="Velocity Commerce",
                location="Toronto, ON",
                start_date="Jul 2018",
                end_date="Feb 2020",
                bullets=[
                    DraftBullet(
                        id="sr-w3-b1",
                        text="Owned checkout and inventory reservation microservices in Python and Redis supporting 12k peak orders/minute during seasonal flash sales without overselling.",
                        is_summary=True,
                        bold_spans=["12k peak orders/minute"],
                    ),
                    DraftBullet(
                        id="sr-w3-b2",
                        text="Introduced consumer-driven contract testing and automated canary deployments in GitHub Actions that cut rollback frequency by 64% across 9 services.",
                        bold_spans=["64%"],
                    ),
                    DraftBullet(
                        id="sr-w3-b3",
                        text="Migrated legacy nightly batch ETL scripts to incremental Snowflake streaming pipelines, shortening executive revenue reporting lag from 24h to 15m.",
                        bold_spans=["Snowflake"],
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="sr-w4",
                kind="work",
                title="Junior Software Engineer",
                organization="CivicTech Solutions",
                location="Toronto, ON",
                start_date="May 2017",
                end_date="Jun 2018",
                bullets=[
                    DraftBullet(
                        id="sr-w4-b1",
                        text="Built RESTful citizen portal APIs and accessible web forms in Python and React serving 85k monthly active municipal residents across 6 city departments.",
                        is_summary=True,
                        bold_spans=["85k monthly active"],
                    ),
                    DraftBullet(
                        id="sr-w4-b2",
                        text="Refactored legacy SQL reporting queries with composite indexes and read replicas, cutting municipal analytics dashboard page load time by 52%.",
                        bold_spans=["52%"],
                    ),
                    DraftBullet(
                        id="sr-w4-b3",
                        text="Authored automated unit and integration test suites across payment and permitting endpoints, increasing backend code coverage from 41% to 86%.",
                        bold_spans=["86%"],
                    ),
                ],
            ),
        ],
        projects=[],
    )


def test_export_gate_blocks_unverified_placeholder_project_date_and_empty_draft():
    # 1. UNVERIFIED_SKILL with user_confirmed=False -> ExportBlockedError
    unverified_sections = _new_grad_sections()
    unverified_sections.work[0].bullets[1].claim_status = "UNVERIFIED_SKILL"
    unverified_sections.work[0].bullets[1].user_confirmed = False
    with pytest.raises(ExportBlockedError) as exc_unverified:
        fit_and_render_resume(_make_draft(unverified_sections), _sample_contact())
    assert isinstance(exc_unverified.value.readiness, ExportReadiness)
    assert exc_unverified.value.readiness.ready is False
    assert "w1-b2" in exc_unverified.value.readiness.blocking_bullet_ids
    assert any("UNVERIFIED_SKILL" in r for r in exc_unverified.value.readiness.reasons)

    # 2. Placeholder metric [X%] EVEN IF user_confirmed=True -> ExportBlockedError
    placeholder_sections = _new_grad_sections()
    placeholder_sections.work[0].bullets[2].text = (
        "Automated integration pipelines in GitHub Actions, reducing regressions by [X%]."
    )
    placeholder_sections.work[0].bullets[2].claim_status = "VERIFIED"
    placeholder_sections.work[0].bullets[2].user_confirmed = True
    with pytest.raises(ExportBlockedError) as exc_placeholder:
        fit_and_render_resume(_make_draft(placeholder_sections), _sample_contact())
    assert exc_placeholder.value.readiness.ready is False
    assert "w1-b3" in exc_placeholder.value.readiness.blocking_bullet_ids
    assert any("placeholder" in r.lower() for r in exc_placeholder.value.readiness.reasons)

    # 3. Project with start_date -> ExportBlockedError
    dated_proj_sections = _new_grad_sections()
    dated_proj_sections.projects[0].start_date = "Jan 2024"
    with pytest.raises(ExportBlockedError) as exc_proj_date:
        fit_and_render_resume(_make_draft(dated_proj_sections), _sample_contact())
    assert exc_proj_date.value.readiness.ready is False
    assert any("must not include dates" in r.lower() for r in exc_proj_date.value.readiness.reasons)

    # 4. Empty draft -> ValueError (and not ExportBlockedError)
    empty_sections = DraftSections()
    assert has_renderable_content(empty_sections) is False
    with pytest.raises(ValueError) as exc_empty:
        fit_and_render_resume(_make_draft(empty_sections), _sample_contact())
    assert not isinstance(exc_empty.value, ExportBlockedError)

    # Whitespace-only draft also rejected as non-renderable
    whitespace_sections = DraftSections(
        skills=[SkillGroup(category="Languages", skills=["   ", ""])],
        work=[
            DraftSectionEntry(
                entry_id="w-empty",
                kind="work",
                title="   ",
                organization="",
                bullets=[DraftBullet(id="b-empty", text="   ")],
            )
        ],
    )
    assert has_renderable_content(whitespace_sections) is False
    with pytest.raises(ValueError):
        fit_and_render_resume(_make_draft(whitespace_sections), _sample_contact())


def test_overflow_tightens_spacing_and_font_to_fit_one_page():
    draft = _make_draft(_early_career_sections(), template_id="classic_ats")
    default_layout = get_template_spec("classic_ats").default_layout
    observed_calls: List[Dict[str, float]] = []

    def calibrated_renderer(
        docx_bytes: bytes, margin_top_in: float, margin_bottom_in: float
    ) -> PdfRenderResult:
        info = _inspect_docx_layout(docx_bytes)
        observed_calls.append(info)
        # Simulate 2-page overflow until BOTH spacing tightened AND font stepped down <= 10.1pt
        if info["margin_top_in"] > 0.24 or info["body_font_pt"] > 10.15:
            metrics = _make_metrics(
                page_count=2,
                fill_ratio=1.0,
                margin_top_in=margin_top_in,
                margin_bottom_in=margin_bottom_in,
            )
        else:
            metrics = _make_metrics(
                page_count=1,
                fill_ratio=0.91,
                margin_top_in=margin_top_in,
                margin_bottom_in=margin_bottom_in,
            )
        return PdfRenderResult(pdf_bytes=FAKE_PDF_BYTES, metrics=metrics)

    result = fit_and_render_resume(
        draft,
        _sample_contact(),
        pdf_renderer=calibrated_renderer,
    )

    assert isinstance(result, FitRenderResult)
    assert result.page_count == 1
    assert result.fill_ratio == pytest.approx(0.91, abs=1e-4)
    assert result.pdf_available is True
    assert result.estimated_only is False
    assert result.pdf_bytes == FAKE_PDF_BYTES
    assert result.trimmed_bullet_ids == []
    assert "tightened_spacing" in result.adjustments
    assert any(adj.startswith("font_step_down:") for adj in result.adjustments)
    assert result.layout_params.margin_top_in <= 0.24
    assert result.layout_params.margin_bottom_in <= 0.24
    assert result.layout_params.body_font_pt < default_layout.body_font_pt
    assert len(observed_calls) == 3  # Pass 0 -> Pass 1 (spacing) -> Pass 2 (font)
    assert len(observed_calls) <= MAX_FIT_PASSES + 1


def test_extreme_overflow_trims_lowest_priority_bullets_preserving_summary():
    sections = _new_grad_sections()
    # Add an extra bullet to work-1 and proj-2 to make trimming priority explicit
    sections.projects[1].bullets.append(
        DraftBullet(
            id="p2-b3",
            text="Documented benchmark methodology and cluster topology diagrams in repository README.",
        )
    )
    sections.work[0].bullets.append(
        DraftBullet(
            id="w1-b4",
            text="Participated in weekly architecture guild meetings and documented runbooks for on-call triage.",
        )
    )
    draft = _make_draft(sections, template_id="classic_ats")
    draft_before = copy.deepcopy(draft.model_dump())

    # Total initial bullets = 1 (edu) + 4 (work) + 2 (proj-1) + 3 (proj-2) + 2 (proj-3) = 12
    # Simulate extreme overflow until visible bullets <= 9 (requires trimming 3 bullets)
    calls = 0

    def extreme_overflow_renderer(
        docx_bytes: bytes, margin_top_in: float, margin_bottom_in: float
    ) -> PdfRenderResult:
        nonlocal calls
        calls += 1
        info = _inspect_docx_layout(docx_bytes)
        if info["bullet_count"] > 9:
            return PdfRenderResult(
                pdf_bytes=FAKE_PDF_BYTES,
                metrics=_make_metrics(
                    page_count=2,
                    fill_ratio=1.0,
                    margin_top_in=margin_top_in,
                    margin_bottom_in=margin_bottom_in,
                ),
            )
        return PdfRenderResult(
            pdf_bytes=FAKE_PDF_BYTES,
            metrics=_make_metrics(
                page_count=1,
                fill_ratio=0.90,
                margin_top_in=margin_top_in,
                margin_bottom_in=margin_bottom_in,
            ),
        )

    result = fit_and_render_resume(
        draft,
        _sample_contact(),
        pdf_renderer=extreme_overflow_renderer,
    )

    assert result.page_count == 1
    assert len(result.trimmed_bullet_ids) == 3
    # Priority order:
    # 1) proj-2 has 3 bullets (most in projects) -> trims p2-b3
    # 2) now proj-1, proj-2, proj-3 all have 2 bullets -> tie broken toward last project proj-3 -> trims p3-b2
    # 3) now proj-1 and proj-2 have 2 bullets -> tie broken toward later project proj-2 -> trims p2-b2
    assert result.trimmed_bullet_ids == ["p2-b3", "p3-b2", "p2-b2"]
    for bid in result.trimmed_bullet_ids:
        assert f"trimmed_bullet:{bid}" in result.adjustments

    # Summary bullet w1-b1 is NEVER trimmed and still present in rendered DOCX
    assert "w1-b1" not in result.trimmed_bullet_ids
    doc = docx.Document(io.BytesIO(result.docx_bytes))
    rendered_text = "\n".join(p.text for p in doc.paragraphs)
    assert "Built backend microservices in Python and FastAPI" in rendered_text
    assert "Documented benchmark methodology" not in rendered_text
    # Every project still retains its first bullet (>= 1 bullet per entry)
    assert "Engineered a deterministic evidence-grounded" in rendered_text
    assert "Designed a consistent-hashing" in rendered_text
    assert "Created a real-time bus arrival tracker" in rendered_text

    # Input draft must NEVER be mutated in place
    assert draft.model_dump() == draft_before
    assert calls <= MAX_FIT_PASSES + 1

    # Direct check: _pick_next_trimmable_bullet refuses to trim summary bullets or reduce entry below 1 bullet
    summary_only_sections = DraftSections(
        work=[
            DraftSectionEntry(
                entry_id="w-only",
                kind="work",
                title="Engineer",
                organization="Acme",
                bullets=[
                    DraftBullet(id="sum-1", text="Summary bullet one.", is_summary=True),
                    DraftBullet(id="sum-2", text="Summary bullet two.", is_summary=True),
                ],
            )
        ],
        projects=[
            DraftSectionEntry(
                entry_id="p-only",
                kind="project",
                title="Solo Project",
                bullets=[DraftBullet(id="p-single", text="Only bullet in project.")],
            )
        ],
    )
    assert _pick_next_trimmable_bullet(summary_only_sections, set()) is None


def test_underfill_expands_whitespace_without_tipping_to_page_two():
    draft = _make_draft(_new_grad_sections(), template_id="classic_ats")
    default_layout = get_template_spec("classic_ats").default_layout

    # Case A: Successful two-step expansion from 0.72 -> 0.81 -> 0.88
    def smooth_expand_renderer(
        docx_bytes: bytes, margin_top_in: float, margin_bottom_in: float
    ) -> PdfRenderResult:
        info = _inspect_docx_layout(docx_bytes)
        if info["margin_top_in"] <= 0.30:
            fill = 0.72
        elif info["margin_top_in"] <= 0.40:
            fill = 0.81
        else:
            fill = 0.88
        return PdfRenderResult(
            pdf_bytes=FAKE_PDF_BYTES,
            metrics=_make_metrics(
                page_count=1,
                fill_ratio=fill,
                margin_top_in=margin_top_in,
                margin_bottom_in=margin_bottom_in,
            ),
        )

    expanded = fit_and_render_resume(
        draft,
        _sample_contact(),
        pdf_renderer=smooth_expand_renderer,
    )
    assert expanded.page_count == 1
    assert expanded.fill_ratio >= TARGET_MIN_FILL_RATIO
    assert expanded.layout_params.margin_top_in > default_layout.margin_top_in
    assert expanded.layout_params.body_font_pt > default_layout.body_font_pt
    assert any(adj.startswith("expanded_whitespace") for adj in expanded.adjustments)

    # Case B: Step E1 succeeds (0.83, page 1), Step E2 tips to page 2 -> MUST revert to Step E1!
    e1_pdf = b"%PDF-1.4\n%step-e1\n%%EOF\n"
    e2_pdf = b"%PDF-1.4\n%step-e2-overflow\n%%EOF\n"

    def tipping_step2_renderer(
        docx_bytes: bytes, margin_top_in: float, margin_bottom_in: float
    ) -> PdfRenderResult:
        info = _inspect_docx_layout(docx_bytes)
        if info["margin_top_in"] <= 0.30:
            return PdfRenderResult(
                pdf_bytes=FAKE_PDF_BYTES,
                metrics=_make_metrics(
                    page_count=1,
                    fill_ratio=0.76,
                    margin_top_in=margin_top_in,
                    margin_bottom_in=margin_bottom_in,
                ),
            )
        if info["margin_top_in"] <= 0.40:
            return PdfRenderResult(
                pdf_bytes=e1_pdf,
                metrics=_make_metrics(
                    page_count=1,
                    fill_ratio=0.83,
                    margin_top_in=margin_top_in,
                    margin_bottom_in=margin_bottom_in,
                ),
            )
        # Step E2 tips onto page 2!
        return PdfRenderResult(
            pdf_bytes=e2_pdf,
            metrics=_make_metrics(
                page_count=2,
                fill_ratio=1.0,
                margin_top_in=margin_top_in,
                margin_bottom_in=margin_bottom_in,
            ),
        )

    reverted = fit_and_render_resume(
        draft,
        _sample_contact(),
        pdf_renderer=tipping_step2_renderer,
    )
    assert reverted.page_count == 1
    assert reverted.fill_ratio == pytest.approx(0.83, abs=1e-4)
    assert reverted.pdf_bytes == e1_pdf
    assert reverted.layout_params.margin_top_in == pytest.approx(0.36, abs=0.01)
    assert reverted.layout_params.body_font_pt == pytest.approx(default_layout.body_font_pt, abs=0.01)
    assert "expanded_whitespace" in reverted.adjustments

    # Case C: Step E1 itself tips to page 2 -> MUST revert to Pass 0 default layout!
    pass0_pdf = b"%PDF-1.4\n%pass-0\n%%EOF\n"

    def tipping_step1_renderer(
        docx_bytes: bytes, margin_top_in: float, margin_bottom_in: float
    ) -> PdfRenderResult:
        info = _inspect_docx_layout(docx_bytes)
        if info["margin_top_in"] <= 0.30:
            return PdfRenderResult(
                pdf_bytes=pass0_pdf,
                metrics=_make_metrics(
                    page_count=1,
                    fill_ratio=0.83,
                    margin_top_in=margin_top_in,
                    margin_bottom_in=margin_bottom_in,
                ),
            )
        return PdfRenderResult(
            pdf_bytes=e2_pdf,
            metrics=_make_metrics(
                page_count=2,
                fill_ratio=1.0,
                margin_top_in=margin_top_in,
                margin_bottom_in=margin_bottom_in,
            ),
        )

    reverted_e1 = fit_and_render_resume(
        draft,
        _sample_contact(),
        pdf_renderer=tipping_step1_renderer,
    )
    assert reverted_e1.page_count == 1
    assert reverted_e1.fill_ratio == pytest.approx(0.83, abs=1e-4)
    assert reverted_e1.pdf_bytes == pass0_pdf
    assert reverted_e1.layout_params == default_layout
    assert "expanded_whitespace" not in reverted_e1.adjustments


def test_can_expand_from_vault_hint_when_unused_projects_exist():
    sections = DraftSections(
        skills=[SkillGroup(category="Languages", skills=["Python", "SQL"])],
        work=[
            DraftSectionEntry(
                entry_id="work-used",
                kind="work",
                title="Software Engineer",
                organization="Acme Corp",
                start_date="Jan 2024",
                is_current=True,
                bullets=[
                    DraftBullet(
                        id="w-u1",
                        text="Built REST APIs in Python and PostgreSQL serving 10k daily requests.",
                    )
                ],
            )
        ],
        projects=[
            DraftSectionEntry(
                entry_id="proj-used",
                kind="project",
                title="Existing Project",
                bullets=[DraftBullet(id="p-u1", text="Shipped CLI tool in Python.")],
            )
        ],
    )
    vault_snapshot = ApprovedVaultSnapshot(
        contact_profile=_sample_contact(),
        entries=[
            VaultEntry(
                id="work-used",
                kind="work",
                title="Software Engineer",
                organization="Acme Corp",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            ),
            VaultEntry(
                id="proj-used",
                kind="project",
                title="Existing Project",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            ),
            VaultEntry(
                id="proj-unused",
                kind="project",
                title="Distributed KV Store",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            ),
            VaultEntry(
                id="intern-unused",
                kind="internship",
                title="Backend Intern",
                organization="Beta Inc",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            ),
            VaultEntry(
                id="proj-no-facts",
                kind="project",
                title="Empty Project",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            ),
            VaultEntry(
                id="edu-unused",
                kind="education",
                title="M.Sc. Computer Science",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            ),
        ],
        facts=[
            ApprovedVaultFact(
                fact_id="f-1",
                entry_id="proj-unused",
                kind="bullet",
                value_text="Implemented Raft consensus across 3 Go nodes.",
            ),
            ApprovedVaultFact(
                fact_id="f-2",
                entry_id="intern-unused",
                kind="bullet",
                value_text="Optimized SQL queries reducing report time by 40%.",
            ),
            ApprovedVaultFact(
                fact_id="f-3",
                entry_id="edu-unused",
                kind="coursework",
                value_text="Distributed Systems",
            ),
        ],
        vault_hash="vh-test",
    )

    assert _find_unused_vault_entries(sections, vault_snapshot) == [
        "proj-unused",
        "intern-unused",
    ]

    draft = _make_draft(sections)

    def sparse_renderer(
        _docx_bytes: bytes, margin_top_in: float, margin_bottom_in: float
    ) -> PdfRenderResult:
        return PdfRenderResult(
            pdf_bytes=FAKE_PDF_BYTES,
            metrics=_make_metrics(
                page_count=1,
                fill_ratio=0.62,
                margin_top_in=margin_top_in,
                margin_bottom_in=margin_bottom_in,
            ),
        )

    result = fit_and_render_resume(
        draft,
        _sample_contact(),
        vault_snapshot=vault_snapshot,
        pdf_renderer=sparse_renderer,
    )
    assert result.fill_ratio < EXPAND_HINT_THRESHOLD
    assert result.can_expand_from_vault is True
    assert result.suggested_vault_entry_ids == ["proj-unused", "intern-unused"]

    # When well-filled (>= EXPAND_HINT_THRESHOLD), can_expand_from_vault must be False
    def filled_renderer(
        _docx_bytes: bytes, margin_top_in: float, margin_bottom_in: float
    ) -> PdfRenderResult:
        return PdfRenderResult(
            pdf_bytes=FAKE_PDF_BYTES,
            metrics=_make_metrics(
                page_count=1,
                fill_ratio=0.90,
                margin_top_in=margin_top_in,
                margin_bottom_in=margin_bottom_in,
            ),
        )

    filled_result = fit_and_render_resume(
        draft,
        _sample_contact(),
        vault_snapshot=vault_snapshot,
        pdf_renderer=filled_renderer,
    )
    assert filled_result.can_expand_from_vault is False
    assert filled_result.suggested_vault_entry_ids == ["proj-unused", "intern-unused"]


def test_libreoffice_unavailable_falls_back_cleanly_to_estimator():
    draft = _make_draft(_early_career_sections(), template_id="classic_ats")
    call_count = 0

    def unavailable_renderer(
        _docx_bytes: bytes, _margin_top_in: float, _margin_bottom_in: float
    ) -> PdfRenderResult:
        nonlocal call_count
        call_count += 1
        raise LibreOfficeUnavailableError("soffice not installed")

    result = fit_and_render_resume(
        draft,
        _sample_contact(),
        pdf_renderer=unavailable_renderer,
    )

    assert call_count == 1  # Switched to estimator immediately on Pass 0
    assert result.pdf_bytes is None
    assert result.pdf_available is False
    assert result.estimated_only is True
    assert result.page_count == 1
    assert 0.0 < result.fill_ratio <= 1.0

    doc = docx.Document(io.BytesIO(result.docx_bytes))
    assert len(doc.tables) == 0
    assert len(doc.paragraphs) > 5

    # Real PdfConversionError must NOT be silently swallowed
    def crashing_renderer(
        _docx_bytes: bytes, _margin_top_in: float, _margin_bottom_in: float
    ) -> PdfRenderResult:
        raise PdfConversionError("LibreOffice timed out after 30s")

    with pytest.raises(PdfConversionError, match="timed out"):
        fit_and_render_resume(
            draft,
            _sample_contact(),
            pdf_renderer=crashing_renderer,
        )


def test_all_five_templates_across_three_candidate_archetypes_converge_to_one_page():
    contact = _sample_contact()
    archetypes = {
        "new_grad": _new_grad_sections(),
        "early_career": _early_career_sections(),
        "senior": _senior_sections(),
    }

    for archetype_name, sections in archetypes.items():
        all_bullets_by_text: Dict[str, str] = {}
        for entry in list(sections.work) + list(sections.projects) + list(sections.education):
            for bullet in entry.bullets:
                all_bullets_by_text[bullet.text] = bullet.id

        for template_id in VALID_TEMPLATE_IDS:
            spec = get_template_spec(template_id)
            draft = _make_draft(sections, template_id=template_id)

            def estimator_backed_renderer(
                docx_bytes: bytes,
                margin_top_in: float,
                margin_bottom_in: float,
                _sections: DraftSections = sections,
                _spec=spec,
                _bullets_map: Dict[str, str] = all_bullets_by_text,
            ) -> PdfRenderResult:
                doc = docx.Document(io.BytesIO(docx_bytes))
                info = _inspect_docx_layout(docx_bytes, spec=_spec)
                rendered_text = "\n".join(p.text for p in doc.paragraphs)
                hidden_ids: Set[str] = {
                    bid for text, bid in _bullets_map.items() if text not in rendered_text
                }
                inferred_layout = LayoutParams(
                    margin_top_in=margin_top_in,
                    margin_bottom_in=margin_bottom_in,
                    margin_left_in=info["margin_left_in"],
                    margin_right_in=info["margin_right_in"],
                    body_font_pt=info["body_font_pt"],
                    heading_font_pt=info["heading_font_pt"],
                    name_font_pt=info["name_font_pt"],
                    contact_font_pt=info["contact_font_pt"],
                    section_space_before_pt=info["section_space_before_pt"],
                    section_space_after_pt=info["section_space_after_pt"],
                    entry_space_before_pt=info["entry_space_before_pt"],
                    entry_space_after_pt=info["entry_space_after_pt"],
                    bullet_space_after_pt=info["bullet_space_after_pt"],
                    line_spacing=info["line_spacing"],
                )
                metrics = estimate_layout_metrics(
                    _sections,
                    contact,
                    _spec,
                    inferred_layout,
                    hidden_bullet_ids=hidden_ids,
                )
                return PdfRenderResult(pdf_bytes=FAKE_PDF_BYTES, metrics=metrics)

            result = fit_and_render_resume(
                draft,
                contact,
                template_id=template_id,
                pdf_renderer=estimator_backed_renderer,
            )

            assert result.page_count == 1, f"{archetype_name} x {template_id} failed to converge"
            assert result.template_id == template_id
            assert result.pdf_available is True
            assert result.estimated_only is False
            assert result.pdf_bytes == FAKE_PDF_BYTES
            assert 0.50 <= result.fill_ratio <= 1.0

            doc = docx.Document(io.BytesIO(result.docx_bytes))
            assert len(doc.tables) == 0

            xml_blob = _read_all_zip_xml(result.docx_bytes)
            assert "\u2014" not in xml_blob
            assert "\u2013" not in xml_blob

            # Verify zero project dates rendered in project header lines
            for proj in sections.projects:
                proj_paras = [p for p in doc.paragraphs if proj.title in p.text]
                for pp in proj_paras:
                    assert "Present" not in pp.text
                    assert "\t" not in pp.text
