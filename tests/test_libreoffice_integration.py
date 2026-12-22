"""Real headless LibreOffice DOCX -> PDF integration tests across all 5 templates.

Supports two execution modes:
1. Under pytest: skips cleanly when LibreOffice (soffice) is not installed locally
   unless REQUIRE_LIBREOFFICE=1 is set, in which case it fails hard.
2. Standalone container runner: `python -m tests.test_libreoffice_integration`
   with zero pytest dependency required inside the production Cloud Run image.
"""

from dataclasses import dataclass
import io
import os
import sys
from typing import Callable, List, Sequence, Tuple

import docx

from backend.models_tailor import (
    DraftBullet,
    DraftSectionEntry,
    DraftSections,
    SkillGroup,
    TailoredDraft,
    TemplateId,
)
from backend.models_vault import VaultContactProfile
from backend.services.docx_builder import build_resume_docx
from backend.services.page_fitter import fit_and_render_resume
from backend.services.pdf_renderer import (
    convert_docx_to_pdf,
    extract_pdf_links_and_text,
    find_libreoffice_binary,
    measure_pdf_layout,
)
from backend.services.resume_templates import VALID_TEMPLATE_IDS, get_template_spec

try:
    import pytest as _pytest
except ImportError:  # Production Cloud Run image does not install pytest.
    _pytest = None


def _pytest_parametrize(*args, **kwargs):
    """Apply pytest.mark.parametrize when pytest is available; no-op standalone."""
    if _pytest is not None:
        return _pytest.mark.parametrize(*args, **kwargs)
    return lambda fn: fn


@dataclass(frozen=True)
class CandidateArchetype:
    name: str
    draft: TailoredDraft
    contact: VaultContactProfile
    expected_text_terms: Tuple[str, ...]
    expected_links: Tuple[str, ...]


def _make_bullet(
    bullet_id: str,
    text: str,
    *,
    is_summary: bool = False,
    bold_spans: Sequence[str] = (),
) -> DraftBullet:
    return DraftBullet(
        id=bullet_id,
        text=text,
        fact_ids=[f"fact-{bullet_id}"],
        claim_status="VERIFIED",
        is_summary=is_summary,
        bold_spans=list(bold_spans),
    )


def build_new_grad_archetype() -> CandidateArchetype:
    """New Grad: 1 internship (1 summary + 4 bullets) + 3 projects (3 bullets each)."""
    contact = VaultContactProfile(
        full_name="Maya Lin",
        phone="415-555-0148",
        email="maya.lin@example.com",
        location="San Francisco, CA",
        linkedin_url="https://linkedin.com/in/maya-lin-dev",
        github_url="https://github.com/mayalin-dev",
        portfolio_url="https://mayalin.dev/projects",
    )
    sections = DraftSections(
        skills=[
            SkillGroup(
                category="Languages",
                skills=["Python", "TypeScript", "JavaScript", "Java", "SQL", "C++", "Bash"],
                fact_ids=["f-ng-sk-1"],
            ),
            SkillGroup(
                category="Frameworks & Web",
                skills=[
                    "FastAPI",
                    "React",
                    "Node.js",
                    "Next.js",
                    "SQLAlchemy",
                    "Tailwind CSS",
                    "REST APIs",
                ],
                fact_ids=["f-ng-sk-2"],
            ),
            SkillGroup(
                category="Data & Cloud",
                skills=[
                    "PostgreSQL",
                    "Redis",
                    "Docker",
                    "AWS EC2",
                    "AWS S3",
                    "GitHub Actions",
                    "Linux",
                ],
                fact_ids=["f-ng-sk-3"],
            ),
            SkillGroup(
                category="Testing & Practices",
                skills=[
                    "Pytest",
                    "Vitest",
                    "Playwright",
                    "CI/CD Pipelines",
                    "System Design",
                    "Agile",
                ],
                fact_ids=["f-ng-sk-4"],
            ),
        ],
        education=[
            DraftSectionEntry(
                entry_id="edu-ng-1",
                kind="education",
                title="B.S. in Computer Science (GPA: 3.87/4.00)",
                organization="University of California, Berkeley",
                location="Berkeley, CA",
                start_date="Aug 2021",
                end_date="May 2025",
                bullets=[
                    _make_bullet(
                        "ng-edu-1",
                        (
                            "Relevant Coursework: Distributed Systems, Database Internals, "
                            "Operating Systems, Machine Learning, Computer Security, and "
                            "Software Engineering."
                        ),
                        bold_spans=("Distributed Systems", "Database Internals"),
                    ),
                ],
            ),
        ],
        work=[
            DraftSectionEntry(
                entry_id="work-ng-1",
                kind="internship",
                title="Software Engineering Intern",
                organization="CloudPulse Analytics",
                location="San Francisco, CA",
                start_date="May 2024",
                end_date="Aug 2024",
                bullets=[
                    _make_bullet(
                        "ng-w1-sum",
                        (
                            "Built backend ingestion services and customer-facing observability "
                            "dashboards for a multi-tenant telemetry platform processing 18M "
                            "events per day."
                        ),
                        is_summary=True,
                        bold_spans=("18M events per day",),
                    ),
                    _make_bullet(
                        "ng-w1-1",
                        (
                            "Engineered an asynchronous FastAPI ingestion pipeline backed by "
                            "PostgreSQL batch upserts and Redis queues, reducing p95 webhook "
                            "processing latency by 42% across peak load."
                        ),
                        bold_spans=("FastAPI", "42%"),
                    ),
                    _make_bullet(
                        "ng-w1-2",
                        (
                            "Designed composite B-tree indexes and partitioned hot alert tables "
                            "across 120M rows, cutting weekly reporting query runtimes from 11.4 "
                            "seconds to 1.8 seconds."
                        ),
                        bold_spans=("120M rows", "1.8 seconds"),
                    ),
                    _make_bullet(
                        "ng-w1-3",
                        (
                            "Implemented a reusable React and TypeScript incident timeline "
                            "component with virtualized log streaming, improving triage speed "
                            "for 35 enterprise support engineers."
                        ),
                        bold_spans=("React", "TypeScript"),
                    ),
                    _make_bullet(
                        "ng-w1-4",
                        (
                            "Expanded automated Pytest and Playwright end-to-end coverage from "
                            "54% to 89% in GitHub Actions, catching 7 schema regressions before "
                            "production deploys."
                        ),
                        bold_spans=("89%", "GitHub Actions"),
                    ),
                ],
            ),
        ],
        projects=[
            DraftSectionEntry(
                entry_id="proj-ng-1",
                kind="project",
                title="TraceVault Distributed Log Explorer",
                organization="Python, FastAPI, PostgreSQL, React",
                project_url="https://github.com/mayalin-dev/tracevault",
                bullets=[
                    _make_bullet(
                        "ng-p1-1",
                        (
                            "Architected a full-text log indexing engine using PostgreSQL GIN "
                            "trigram indexes and streaming chunked uploads capable of searching "
                            "4.2M structured records in under 280ms."
                        ),
                        bold_spans=("PostgreSQL GIN", "280ms"),
                    ),
                    _make_bullet(
                        "ng-p1-2",
                        (
                            "Built a responsive query builder in React and TypeScript supporting "
                            "saved filters, latency percentile histograms, and CSV trace exports "
                            "with zero external BI dependencies."
                        ),
                        bold_spans=("React", "TypeScript"),
                    ),
                    _make_bullet(
                        "ng-p1-3",
                        (
                            "Containerized API workers and database migrations with Docker "
                            "Compose and CI smoke checks, achieving repeatable local setup in "
                            "under 60 seconds."
                        ),
                        bold_spans=("Docker Compose", "60 seconds"),
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="proj-ng-2",
                kind="project",
                title="CampusMesh Peer Study Scheduler",
                organization="TypeScript, Next.js, Node.js, Redis",
                project_url="https://github.com/mayalin-dev/campusmesh",
                bullets=[
                    _make_bullet(
                        "ng-p2-1",
                        (
                            "Created a constraint-based group matching API in Node.js and "
                            "TypeScript that paired 640 university students across 18 computer "
                            "science courses during midterm weeks."
                        ),
                        bold_spans=("640 university students",),
                    ),
                    _make_bullet(
                        "ng-p2-2",
                        (
                            "Added Redis-backed session locking and rate limiting to prevent "
                            "double-booked library rooms, sustaining 140 concurrent requests "
                            "during finals enrollment spikes."
                        ),
                        bold_spans=("Redis", "140 concurrent requests"),
                    ),
                    _make_bullet(
                        "ng-p2-3",
                        (
                            "Integrated Google Calendar OAuth sync and automated email "
                            "reminders, raising weekly study group attendance completion from "
                            "61% to 84% across pilot cohorts."
                        ),
                        bold_spans=("84%",),
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="proj-ng-3",
                kind="project",
                title="PacketLens Network Anomaly Inspector",
                organization="Python, C++, Docker, Pytest",
                project_url="https://github.com/mayalin-dev/packetlens",
                bullets=[
                    _make_bullet(
                        "ng-p3-1",
                        (
                            "Developed a lightweight C++ packet parser with Python bindings to "
                            "inspect TCP handshake anomalies and DNS spikes across 1.5GB "
                            "synthetic traffic captures."
                        ),
                        bold_spans=("C++", "1.5GB"),
                    ),
                    _make_bullet(
                        "ng-p3-2",
                        (
                            "Implemented sliding-window entropy scoring to flag suspicious port "
                            "scans with 94% precision and a false-positive rate below 2.5% on "
                            "benchmark datasets."
                        ),
                        bold_spans=("94% precision",),
                    ),
                    _make_bullet(
                        "ng-p3-3",
                        (
                            "Authored deterministic unit benchmarks and reproducible fixture "
                            "suites in Pytest, reducing parser memory footprint by 31% across "
                            "multi-gigabyte runs."
                        ),
                        bold_spans=("31%",),
                    ),
                ],
            ),
        ],
    )
    draft = TailoredDraft(
        id="draft-new-grad",
        user_id="user-ci",
        job_posting_id="job-ng",
        template_id="classic_ats",
        sections=sections,
        vault_hash="vault-hash-ng",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    return CandidateArchetype(
        name="new_grad",
        draft=draft,
        contact=contact,
        expected_text_terms=(
            "Maya Lin",
            "CloudPulse Analytics",
            "University of California, Berkeley",
            "TraceVault",
            "18M events per day",
        ),
        expected_links=(
            "https://linkedin.com/in/maya-lin-dev",
            "https://github.com/mayalin-dev",
            "https://mayalin.dev/projects",
            "https://github.com/mayalin-dev/tracevault",
        ),
    )


def build_early_career_archetype() -> CandidateArchetype:
    """Early Career: 2 work roles (1 summary + 3 bullets each) + 2 projects (3 bullets each)."""
    contact = VaultContactProfile(
        full_name="Jordan Patel",
        phone="206-555-0192",
        email="jordan.patel@example.com",
        location="Seattle, WA",
        linkedin_url="https://linkedin.com/in/jordan-patel-swe",
        github_url="https://github.com/jpatel-eng",
        portfolio_url="https://jordanpatel.io/work",
    )
    sections = DraftSections(
        skills=[
            SkillGroup(
                category="Languages",
                skills=["Python", "Go", "TypeScript", "SQL", "Java", "Bash"],
                fact_ids=["f-ec-sk-1"],
            ),
            SkillGroup(
                category="Backend & APIs",
                skills=["FastAPI", "Django", "gRPC", "GraphQL", "PostgreSQL", "Redis", "Kafka"],
                fact_ids=["f-ec-sk-2"],
            ),
            SkillGroup(
                category="Frontend & UI",
                skills=["React", "TypeScript", "Vite", "Tailwind CSS", "Playwright", "Vitest"],
                fact_ids=["f-ec-sk-3"],
            ),
            SkillGroup(
                category="Cloud & DevOps",
                skills=[
                    "AWS ECS",
                    "Docker",
                    "Terraform",
                    "Kubernetes",
                    "GitHub Actions",
                    "Datadog",
                ],
                fact_ids=["f-ec-sk-4"],
            ),
        ],
        education=[
            DraftSectionEntry(
                entry_id="edu-ec-1",
                kind="education",
                title="B.S. in Software Engineering",
                organization="University of Washington",
                location="Seattle, WA",
                start_date="Sep 2018",
                end_date="Jun 2022",
                bullets=[
                    _make_bullet(
                        "ec-edu-1",
                        (
                            "Dean's List (6 quarters); Undergraduate Teaching Assistant for "
                            "Data Structures, Database Systems, and Distributed Web Systems."
                        ),
                        bold_spans=("Dean's List",),
                    ),
                ],
            ),
        ],
        work=[
            DraftSectionEntry(
                entry_id="work-ec-1",
                kind="work",
                title="Software Engineer II",
                organization="Northstar Commerce",
                location="Seattle, WA",
                start_date="Jul 2023",
                end_date="",
                is_current=True,
                bullets=[
                    _make_bullet(
                        "ec-w1-sum",
                        (
                            "Owned checkout pricing, tax calculation, and order ledger APIs "
                            "serving 1.4M monthly active shoppers across web and mobile "
                            "storefronts."
                        ),
                        is_summary=True,
                        bold_spans=("1.4M monthly active shoppers",),
                    ),
                    _make_bullet(
                        "ec-w1-1",
                        (
                            "Re-architected promotional discount evaluation in Python and Redis "
                            "with idempotent ledger writes, cutting p99 checkout API latency "
                            "from 610ms to 195ms under holiday traffic."
                        ),
                        bold_spans=("610ms to 195ms", "Redis"),
                    ),
                    _make_bullet(
                        "ec-w1-2",
                        (
                            "Built an event-driven Kafka reconciliation consumer for payment "
                            "webhooks that eliminated 99.4% of manual billing mismatch tickets "
                            "across 12 regional payment gateways."
                        ),
                        bold_spans=("Kafka", "99.4%"),
                    ),
                    _make_bullet(
                        "ec-w1-3",
                        (
                            "Delivered a React and TypeScript merchant refund workflow with "
                            "role-based approvals and immutable audit logs, saving operations "
                            "teams 14 hours per week."
                        ),
                        bold_spans=("React", "14 hours per week"),
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="work-ec-2",
                kind="work",
                title="Software Engineer I",
                organization="HarborGrid Logistics",
                location="Bellevue, WA",
                start_date="Jul 2022",
                end_date="Jun 2023",
                bullets=[
                    _make_bullet(
                        "ec-w2-sum",
                        (
                            "Developed fleet dispatch APIs and warehouse barcode scanning "
                            "integrations for 42 regional fulfillment centers across the "
                            "Pacific Northwest."
                        ),
                        is_summary=True,
                        bold_spans=("42 regional fulfillment centers",),
                    ),
                    _make_bullet(
                        "ec-w2-1",
                        (
                            "Implemented PostgreSQL geospatial route queries and batch manifest "
                            "scheduling in FastAPI, increasing daily truck utilization by 11% "
                            "during peak holiday shipping volume."
                        ),
                        bold_spans=("PostgreSQL", "11%"),
                    ),
                    _make_bullet(
                        "ec-w2-2",
                        (
                            "Automated Terraform staging environments and Docker CI pipelines in "
                            "GitHub Actions, shrinking service release lead time from 2 days "
                            "to 35 minutes."
                        ),
                        bold_spans=("Terraform", "35 minutes"),
                    ),
                    _make_bullet(
                        "ec-w2-3",
                        (
                            "Instrumented structured OpenTelemetry tracing and Datadog SLO "
                            "alerts across 9 microservices, lowering mean time to detect "
                            "production incidents by 48%."
                        ),
                        bold_spans=("Datadog", "48%"),
                    ),
                ],
            ),
        ],
        projects=[
            DraftSectionEntry(
                entry_id="proj-ec-1",
                kind="project",
                title="QueueSight Worker Telemetry Dashboard",
                organization="Go, PostgreSQL, React, Docker",
                project_url="https://github.com/jpatel-eng/queuesight",
                bullets=[
                    _make_bullet(
                        "ec-p1-1",
                        (
                            "Built a lightweight Go collector and PostgreSQL retention store to "
                            "track dead-letter queue spikes, retry histograms, and worker "
                            "saturation across 80+ background queues."
                        ),
                        bold_spans=("Go", "80+ background queues"),
                    ),
                    _make_bullet(
                        "ec-p1-2",
                        (
                            "Created a real-time React monitoring console with keyboard "
                            "navigation, bulk job replay, and JSON payload diffs, reducing "
                            "triage time from 8 minutes to 40 seconds."
                        ),
                        bold_spans=("40 seconds",),
                    ),
                    _make_bullet(
                        "ec-p1-3",
                        (
                            "Published single-binary Docker images with health endpoints and "
                            "schema migration checks verified by automated integration tests on "
                            "every pull request."
                        ),
                        bold_spans=("Docker",),
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="proj-ec-2",
                kind="project",
                title="SchemaGuard Migration Linter",
                organization="Python, SQLAlchemy, GitHub Actions",
                project_url="https://github.com/jpatel-eng/schemaguard",
                bullets=[
                    _make_bullet(
                        "ec-p2-1",
                        (
                            "Authored a static SQL and Alembic migration analyzer that flags "
                            "table-locking DDL operations, missing concurrent indexes, and "
                            "unsafe non-null defaults prior to merge."
                        ),
                        bold_spans=("Alembic",),
                    ),
                    _make_bullet(
                        "ec-p2-2",
                        (
                            "Packaged as a reusable GitHub Action with SARIF annotations adopted "
                            "across 14 internal repositories to prevent zero-downtime deployment "
                            "regressions."
                        ),
                        bold_spans=("14 internal repositories",),
                    ),
                    _make_bullet(
                        "ec-p2-3",
                        (
                            "Added dry-run execution timing against ephemeral PostgreSQL "
                            "containers to catch slow table backfills before they reach "
                            "production databases."
                        ),
                        bold_spans=("PostgreSQL",),
                    ),
                ],
            ),
        ],
    )
    draft = TailoredDraft(
        id="draft-early-career",
        user_id="user-ci",
        job_posting_id="job-ec",
        template_id="classic_ats",
        sections=sections,
        vault_hash="vault-hash-ec",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    return CandidateArchetype(
        name="early_career",
        draft=draft,
        contact=contact,
        expected_text_terms=(
            "Jordan Patel",
            "Northstar Commerce",
            "HarborGrid Logistics",
            "University of Washington",
            "1.4M monthly active shoppers",
        ),
        expected_links=(
            "https://linkedin.com/in/jordan-patel-swe",
            "https://github.com/jpatel-eng",
            "https://jordanpatel.io/work",
            "https://github.com/jpatel-eng/queuesight",
        ),
    )


def build_senior_archetype() -> CandidateArchetype:
    """Senior: 4 work roles (1 summary + 3 bullets each) + 0 projects, exercises tightening."""
    contact = VaultContactProfile(
        full_name="Elena Rostova",
        phone="646-555-0174",
        email="elena.rostova@example.com",
        location="New York, NY",
        linkedin_url="https://linkedin.com/in/elena-rostova-staff",
        github_url="https://github.com/erostova-sys",
        portfolio_url="https://elenarostova.dev/architecture",
    )
    sections = DraftSections(
        skills=[
            SkillGroup(
                category="Architecture & Systems",
                skills=[
                    "Distributed Systems",
                    "Event-Driven Architecture",
                    "Multi-Tenant SaaS",
                    "API Design",
                    "High Availability",
                ],
                fact_ids=["f-sr-sk-1"],
            ),
            SkillGroup(
                category="Languages & Frameworks",
                skills=[
                    "Python",
                    "Go",
                    "Java",
                    "TypeScript",
                    "FastAPI",
                    "Spring Boot",
                    "React",
                    "gRPC",
                ],
                fact_ids=["f-sr-sk-2"],
            ),
            SkillGroup(
                category="Data & Messaging",
                skills=[
                    "PostgreSQL",
                    "Kafka",
                    "Redis",
                    "Snowflake",
                    "Elasticsearch",
                    "ClickHouse",
                ],
                fact_ids=["f-sr-sk-3"],
            ),
            SkillGroup(
                category="Infrastructure & Reliability",
                skills=[
                    "Kubernetes",
                    "AWS",
                    "GCP Cloud Run",
                    "Terraform",
                    "Docker",
                    "OpenTelemetry",
                    "CI/CD",
                ],
                fact_ids=["f-sr-sk-4"],
            ),
        ],
        education=[
            DraftSectionEntry(
                entry_id="edu-sr-1",
                kind="education",
                title="M.S. in Computer Science",
                organization="Columbia University",
                location="New York, NY",
                start_date="Sep 2014",
                end_date="May 2016",
                bullets=[
                    _make_bullet(
                        "sr-edu-1",
                        (
                            "Graduate Research Assistant in Distributed Storage Systems; "
                            "thesis on low-latency consensus replication and deterministic "
                            "snapshot recovery for high-throughput financial ledgers."
                        ),
                        bold_spans=("Distributed Storage Systems",),
                    ),
                    _make_bullet(
                        "sr-edu-2",
                        (
                            "Honors & Certifications: AWS Certified Solutions Architect "
                            "Professional; Certified Kubernetes Administrator (CKA)."
                        ),
                        bold_spans=("AWS Certified Solutions Architect",),
                    ),
                ],
            ),
        ],
        work=[
            DraftSectionEntry(
                entry_id="work-sr-1",
                kind="work",
                title="Staff Software Engineer",
                organization="Meridian Financial Cloud",
                location="New York, NY",
                start_date="Mar 2022",
                end_date="",
                is_current=True,
                bullets=[
                    _make_bullet(
                        "sr-w1-sum",
                        (
                            "Technical lead for the core settlement and risk ledger platform "
                            "processing $4.8B in annual institutional transfers across 180 "
                            "enterprise clients."
                        ),
                        is_summary=True,
                        bold_spans=("$4.8B", "180 enterprise clients"),
                    ),
                    _make_bullet(
                        "sr-w1-1",
                        (
                            "Led migration from monolithic nightly batch jobs to a partitioned "
                            "Kafka and Go streaming ledger with deterministic idempotency keys, "
                            "cutting end-to-end settlement finality from 6 hours to 90 seconds."
                        ),
                        bold_spans=("Kafka", "90 seconds"),
                    ),
                    _make_bullet(
                        "sr-w1-2",
                        (
                            "Designed tenant-isolated PostgreSQL read/write routing with "
                            "automated regional failover and connection pooling, sustaining "
                            "99.99% uptime across 24 consecutive months."
                        ),
                        bold_spans=("PostgreSQL", "99.99% uptime"),
                    ),
                    _make_bullet(
                        "sr-w1-3",
                        (
                            "Mentored 9 senior engineers through architecture RFC reviews and "
                            "quarterly chaos game days, reducing Sev-1 production regressions "
                            "by 64% year over year."
                        ),
                        bold_spans=("64%",),
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="work-sr-2",
                kind="work",
                title="Senior Software Engineer",
                organization="Veritas Health Systems",
                location="New York, NY",
                start_date="Jun 2019",
                end_date="Feb 2022",
                bullets=[
                    _make_bullet(
                        "sr-w2-sum",
                        (
                            "Architected HIPAA-compliant clinical data ingestion and real-time "
                            "eligibility verification services powering 320 hospital clinics "
                            "nationwide."
                        ),
                        is_summary=True,
                        bold_spans=("320 hospital clinics",),
                    ),
                    _make_bullet(
                        "sr-w2-1",
                        (
                            "Built a resilient Python and FastAPI claims normalization gateway "
                            "handling 850K daily EDI payloads with deterministic schema "
                            "validation and automated dead-letter replay."
                        ),
                        bold_spans=("FastAPI", "850K daily EDI payloads"),
                    ),
                    _make_bullet(
                        "sr-w2-2",
                        (
                            "Implemented field-level envelope encryption and fine-grained RBAC "
                            "audit trails across PostgreSQL and S3 object storage, passing "
                            "SOC 2 Type II audits with zero findings."
                        ),
                        bold_spans=("SOC 2 Type II",),
                    ),
                    _make_bullet(
                        "sr-w2-3",
                        (
                            "Optimized Kubernetes autoscaling policies and Redis response "
                            "caching, decreasing annual cloud compute spend by $280K while "
                            "cutting p95 API latency by 37%."
                        ),
                        bold_spans=("$280K", "37%"),
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="work-sr-3",
                kind="work",
                title="Software Engineer",
                organization="Atlas AdTech Platform",
                location="New York, NY",
                start_date="Jul 2017",
                end_date="May 2019",
                bullets=[
                    _make_bullet(
                        "sr-w3-sum",
                        (
                            "Engineered low-latency campaign pacing and impression attribution "
                            "pipelines serving 60K peak requests per second across North "
                            "America and Europe."
                        ),
                        is_summary=True,
                        bold_spans=("60K peak requests per second",),
                    ),
                    _make_bullet(
                        "sr-w3-1",
                        (
                            "Refactored Java bidding workers and Redis budget counters using "
                            "lock-free batching, reducing auction timeout rates from 3.1% to "
                            "0.4% during peak retail events."
                        ),
                        bold_spans=("Java", "0.4%"),
                    ),
                    _make_bullet(
                        "sr-w3-2",
                        (
                            "Built an incremental Snowflake and ClickHouse attribution pipeline "
                            "that delivered near-real-time advertiser ROI dashboards 4 hours "
                            "earlier than legacy ETL jobs."
                        ),
                        bold_spans=("ClickHouse", "4 hours earlier"),
                    ),
                    _make_bullet(
                        "sr-w3-3",
                        (
                            "Standardized canary deployment templates in Terraform and GitHub "
                            "Actions across 14 backend services, cutting production rollback "
                            "times under 3 minutes."
                        ),
                        bold_spans=("Terraform", "3 minutes"),
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="work-sr-4",
                kind="work",
                title="Software Engineer",
                organization="Beacon Analytics Labs",
                location="Boston, MA",
                start_date="Jun 2016",
                end_date="Jun 2017",
                bullets=[
                    _make_bullet(
                        "sr-w4-sum",
                        (
                            "Developed customer segmentation APIs and automated anomaly "
                            "detection pipelines for mid-market e-commerce analytics clients."
                        ),
                        is_summary=True,
                        bold_spans=("segmentation APIs",),
                    ),
                    _make_bullet(
                        "sr-w4-1",
                        (
                            "Created Python ingestion connectors for Shopify and Stripe "
                            "webhooks that synced 25M order records into PostgreSQL with zero "
                            "duplicate transactions."
                        ),
                        bold_spans=("25M order records",),
                    ),
                    _make_bullet(
                        "sr-w4-2",
                        (
                            "Built self-serve React cohort exploration views backed by "
                            "materialized SQL views, increasing weekly active analyst adoption "
                            "by 52%."
                        ),
                        bold_spans=("React", "52%"),
                    ),
                    _make_bullet(
                        "sr-w4-3",
                        (
                            "Established automated regression tests and query plan checks in "
                            "CI, cutting customer-reported data discrepancies by 41%."
                        ),
                        bold_spans=("41%",),
                    ),
                ],
            ),
        ],
        projects=[],
    )
    draft = TailoredDraft(
        id="draft-senior",
        user_id="user-ci",
        job_posting_id="job-sr",
        template_id="classic_ats",
        sections=sections,
        vault_hash="vault-hash-sr",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    return CandidateArchetype(
        name="senior",
        draft=draft,
        contact=contact,
        expected_text_terms=(
            "Elena Rostova",
            "Meridian Financial Cloud",
            "Veritas Health Systems",
            "Columbia University",
            "$4.8B",
        ),
        expected_links=(
            "https://linkedin.com/in/elena-rostova-staff",
            "https://github.com/erostova-sys",
            "https://elenarostova.dev/architecture",
        ),
    )


def build_sparse_archetype() -> CandidateArchetype:
    """Sparse 1-role + 1-project resume for verifying underfill whitespace expansion."""
    contact = VaultContactProfile(
        full_name="Sam Rivera",
        phone="312-555-0133",
        email="sam.rivera@example.com",
        location="Chicago, IL",
        linkedin_url="https://linkedin.com/in/sam-rivera-eng",
        github_url="https://github.com/samrivera",
    )
    sections = DraftSections(
        skills=[
            SkillGroup(
                category="Languages",
                skills=["Python", "JavaScript", "SQL"],
                fact_ids=["f-sp-1"],
            ),
            SkillGroup(
                category="Tools",
                skills=["FastAPI", "React", "PostgreSQL", "Docker", "Git"],
                fact_ids=["f-sp-2"],
            ),
        ],
        education=[
            DraftSectionEntry(
                entry_id="edu-sp-1",
                kind="education",
                title="B.S. in Computer Science",
                organization="University of Illinois Chicago",
                location="Chicago, IL",
                start_date="Aug 2021",
                end_date="May 2025",
                bullets=[],
            ),
        ],
        work=[
            DraftSectionEntry(
                entry_id="work-sp-1",
                kind="internship",
                title="Software Developer Intern",
                organization="Lakefront Labs",
                location="Chicago, IL",
                start_date="Jun 2024",
                end_date="Aug 2024",
                bullets=[
                    _make_bullet(
                        "sp-w1-sum",
                        (
                            "Built internal customer support endpoints and dashboard widgets "
                            "for an operations portal."
                        ),
                        is_summary=True,
                    ),
                    _make_bullet(
                        "sp-w1-1",
                        (
                            "Implemented FastAPI search endpoints over PostgreSQL reducing "
                            "ticket lookup time by 35%."
                        ),
                        bold_spans=("FastAPI", "35%"),
                    ),
                    _make_bullet(
                        "sp-w1-2",
                        "Added automated Pytest API tests covering 18 support workflows in CI.",
                        bold_spans=("Pytest",),
                    ),
                ],
            ),
        ],
        projects=[
            DraftSectionEntry(
                entry_id="proj-sp-1",
                kind="project",
                title="TaskFlow CLI",
                organization="Python, SQLite",
                project_url="https://github.com/samrivera/taskflow",
                bullets=[
                    _make_bullet(
                        "sp-p1-1",
                        (
                            "Built a local task planner CLI with tagging, recurring schedules, "
                            "and Markdown export."
                        ),
                    ),
                    _make_bullet(
                        "sp-p1-2",
                        (
                            "Packaged unit tests and linting checks for reproducible "
                            "installation across platforms."
                        ),
                    ),
                ],
            ),
        ],
    )
    draft = TailoredDraft(
        id="draft-sparse",
        user_id="user-ci",
        job_posting_id="job-sp",
        template_id="classic_ats",
        sections=sections,
        vault_hash="vault-hash-sp",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    return CandidateArchetype(
        name="sparse",
        draft=draft,
        contact=contact,
        expected_text_terms=(
            "Sam Rivera",
            "Lakefront Labs",
            "University of Illinois Chicago",
            "TaskFlow CLI",
        ),
        expected_links=(
            "https://linkedin.com/in/sam-rivera-eng",
            "https://github.com/samrivera",
            "https://github.com/samrivera/taskflow",
        ),
    )


ARCHETYPE_BUILDERS: Tuple[Tuple[str, Callable[[], CandidateArchetype]], ...] = (
    ("new_grad", build_new_grad_archetype),
    ("early_career", build_early_career_archetype),
    ("senior", build_senior_archetype),
)

_ARCHETYPE_LOOKUP = dict(ARCHETYPE_BUILDERS)


def _normalize_whitespace(value: str) -> str:
    return " ".join(value.split()).lower()


def _normalize_uri(uri: str) -> str:
    return uri.strip().rstrip("/")


def ensure_libreoffice_for_pytest() -> str:
    """Return LibreOffice path, fail hard if REQUIRE_LIBREOFFICE=1, else skip cleanly."""
    binary = find_libreoffice_binary()
    if binary:
        return binary
    if os.getenv("REQUIRE_LIBREOFFICE") == "1":
        message = (
            "REQUIRE_LIBREOFFICE=1 is set, but LibreOffice (soffice) was not found."
        )
        if _pytest is not None:
            _pytest.fail(message)
        raise AssertionError(message)
    skip_msg = "LibreOffice (soffice) not installed locally; verified in docker-ci"
    if _pytest is not None:
        _pytest.skip(skip_msg)
    raise RuntimeError(skip_msg)


def verify_archetype_template_render(
    archetype: CandidateArchetype,
    template_id: TemplateId,
) -> Tuple[int, float, List[str], List[str], int]:
    """Run real LibreOffice fitting and assert strict 1-page ATS + PDF invariants."""
    result = fit_and_render_resume(
        archetype.draft,
        archetype.contact,
        template_id=template_id,
    )

    assert result.pdf_available is True, (
        f"[{archetype.name}/{template_id}] expected pdf_available=True"
    )
    assert result.estimated_only is False, (
        f"[{archetype.name}/{template_id}] expected estimated_only=False"
    )
    assert result.pdf_bytes is not None and result.pdf_bytes.startswith(b"%PDF-"), (
        f"[{archetype.name}/{template_id}] PDF output missing %PDF- header"
    )
    assert result.page_count == 1, (
        f"[{archetype.name}/{template_id}] expected page_count==1, got {result.page_count} "
        f"(fill_ratio={result.fill_ratio}, adjustments={result.adjustments})"
    )
    assert 0.85 <= result.fill_ratio <= 1.0, (
        f"[{archetype.name}/{template_id}] expected 0.85 <= fill_ratio <= 1.0, "
        f"got {result.fill_ratio:.4f} (adjustments={result.adjustments}, "
        f"layout={result.layout_params})"
    )

    parsed_docx = docx.Document(io.BytesIO(result.docx_bytes))
    assert len(parsed_docx.tables) == 0, (
        f"[{archetype.name}/{template_id}] ATS violation: found {len(parsed_docx.tables)} tables"
    )

    pdf_text, pdf_links = extract_pdf_links_and_text(result.pdf_bytes)
    assert "\u2014" not in pdf_text, (
        f"[{archetype.name}/{template_id}] unauthorized em-dash found in extracted PDF text"
    )
    assert "\u2013" not in pdf_text, (
        f"[{archetype.name}/{template_id}] unauthorized en-dash found in extracted PDF text"
    )

    normalized_text = _normalize_whitespace(pdf_text)
    for term in archetype.expected_text_terms:
        assert _normalize_whitespace(term) in normalized_text, (
            f"[{archetype.name}/{template_id}] expected text {term!r} missing from PDF text"
        )

    normalized_links = {_normalize_uri(link) for link in pdf_links}
    for expected_link in archetype.expected_links:
        assert _normalize_uri(expected_link) in normalized_links, (
            f"[{archetype.name}/{template_id}] expected URI {expected_link!r} "
            f"missing from PDF links: {pdf_links!r}"
        )

    return (
        result.page_count,
        result.fill_ratio,
        result.adjustments,
        result.trimmed_bullet_ids,
        len(pdf_links),
    )


def verify_sparse_underfill_expansion(
    template_id: TemplateId = "classic_ats",
) -> Tuple[float, float, List[str]]:
    """Verify sparse resumes expand whitespace cleanly on 1 page without spilling to page 2."""
    archetype = build_sparse_archetype()
    spec = get_template_spec(template_id)

    baseline_docx = build_resume_docx(
        archetype.draft.sections,
        archetype.contact,
        template_id=template_id,
    )
    baseline_pdf = convert_docx_to_pdf(baseline_docx)
    baseline_metrics = measure_pdf_layout(
        baseline_pdf,
        margin_top_in=spec.default_layout.margin_top_in,
        margin_bottom_in=spec.default_layout.margin_bottom_in,
    )

    result = fit_and_render_resume(
        archetype.draft,
        archetype.contact,
        template_id=template_id,
    )

    assert result.pdf_available is True
    assert result.estimated_only is False
    assert result.pdf_bytes is not None and result.pdf_bytes.startswith(b"%PDF-")
    assert result.page_count == 1, (
        f"[sparse/{template_id}] expansion spilled to {result.page_count} pages"
    )
    assert "expanded_whitespace" in result.adjustments, (
        f"[sparse/{template_id}] expected 'expanded_whitespace' in {result.adjustments}"
    )
    assert result.fill_ratio > baseline_metrics.fill_ratio, (
        f"[sparse/{template_id}] expected fill_ratio ({result.fill_ratio:.4f}) "
        f"to exceed baseline ({baseline_metrics.fill_ratio:.4f})"
    )

    parsed_docx = docx.Document(io.BytesIO(result.docx_bytes))
    assert len(parsed_docx.tables) == 0

    pdf_text, pdf_links = extract_pdf_links_and_text(result.pdf_bytes)
    assert "\u2014" not in pdf_text
    assert "\u2013" not in pdf_text
    normalized_text = _normalize_whitespace(pdf_text)
    for term in archetype.expected_text_terms:
        assert _normalize_whitespace(term) in normalized_text
    normalized_links = {_normalize_uri(link) for link in pdf_links}
    for expected_link in archetype.expected_links:
        assert _normalize_uri(expected_link) in normalized_links

    return baseline_metrics.fill_ratio, result.fill_ratio, result.adjustments


@_pytest_parametrize("archetype_name", [name for name, _ in ARCHETYPE_BUILDERS])
@_pytest_parametrize("template_id", list(VALID_TEMPLATE_IDS))
def test_libreoffice_archetype_template_renders_one_page(
    archetype_name: str,
    template_id: TemplateId,
) -> None:
    ensure_libreoffice_for_pytest()
    archetype = _ARCHETYPE_LOOKUP[archetype_name]()
    verify_archetype_template_render(archetype, template_id)


def test_libreoffice_sparse_resume_underfill_expansion() -> None:
    ensure_libreoffice_for_pytest()
    verify_sparse_underfill_expansion("classic_ats")


def test_require_libreoffice_env_fails_when_missing(monkeypatch) -> None:
    monkeypatch.setenv("REQUIRE_LIBREOFFICE", "1")
    monkeypatch.setattr(
        "tests.test_libreoffice_integration.find_libreoffice_binary",
        lambda: None,
    )
    assert _pytest is not None
    with _pytest.raises(_pytest.fail.Exception):
        ensure_libreoffice_for_pytest()


def run_standalone() -> int:
    """Execute all 15 archetype x template renders + sparse check without pytest."""
    binary = find_libreoffice_binary()
    if not binary:
        if os.getenv("REQUIRE_LIBREOFFICE") == "1":
            raise AssertionError(
                "REQUIRE_LIBREOFFICE=1 is set, but LibreOffice (soffice) was not found."
            )
        print("SKIP: LibreOffice (soffice) not installed locally; verified in docker-ci")
        return 0

    print(f"Using LibreOffice binary: {binary}")
    total_passed = 0
    for archetype_name, builder in ARCHETYPE_BUILDERS:
        archetype = builder()
        for template_id in VALID_TEMPLATE_IDS:
            page_count, fill_ratio, adjustments, trimmed, link_count = (
                verify_archetype_template_render(archetype, template_id)
            )
            total_passed += 1
            print(
                f"  PASS [{archetype_name:12s} | {template_id:15s}] "
                f"pages={page_count} fill={fill_ratio:.4f} links={link_count} "
                f"trimmed={len(trimmed)} adj={adjustments}"
            )

    base_fill, expanded_fill, exp_adjustments = verify_sparse_underfill_expansion(
        "classic_ats"
    )
    print(
        f"  PASS [sparse       | classic_ats    ] "
        f"pages=1 fill={base_fill:.4f}->{expanded_fill:.4f} adj={exp_adjustments}"
    )
    print(
        f"All {total_passed} template x archetype renders and sparse underfill check passed."
    )
    return 0


if __name__ == "__main__":
    sys.exit(run_standalone())
