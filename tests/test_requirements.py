import hashlib
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from backend.models import ScrapedJob
from backend.models_tailor import PostingRequirement
from backend.models_vault import (
    ApprovedVaultFact,
    ApprovedVaultSnapshot,
    VaultContactProfile,
    VaultEntry,
)
from backend.services.ai_engine import AIEngine
from backend.services.document_parser import MAX_EXTRACTED_CHARS
from backend.services.requirements import (
    ELIGIBILITY_RE,
    GRADUATION_WINDOW_RE,
    JobRequirementsService,
    compute_posting_hash,
    compute_vault_gap_summary,
    number_passages,
)
from backend.storage import StorageService


SAMPLE_JD = """Senior Backend Engineer
Build scalable distributed APIs with Python and FastAPI.
Design relational schemas in PostgreSQL and optimize complex SQL queries.
Deploy containerized microservices using Docker and Kubernetes.
Nice to have: experience with Kafka and Redis caching.
Must be legally authorized to work in the United States without visa sponsorship.
Graduating between December 2025 and June 2026 for university cohort eligibility.
"""


def _make_storage_and_users(tmp_path):
    storage = StorageService(db_path=str(tmp_path / "requirements_test.db"), force_sqlite=True)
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


def _make_snapshot(entries=None, facts=None):
    return ApprovedVaultSnapshot(
        contact_profile=VaultContactProfile(full_name="Alice Candidate"),
        entries=entries or [],
        facts=facts or [],
        vault_hash="testhash123",
    )


def _make_entry(entry_id: str, kind: str, title: str, organization: str = "") -> VaultEntry:
    return VaultEntry(
        id=entry_id,
        kind=kind,
        title=title,
        organization=organization,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


def _make_fact(
    fact_id: str,
    value_text: str,
    kind: str = "bullet",
    entry_id=None,
) -> ApprovedVaultFact:
    return ApprovedVaultFact(
        fact_id=fact_id,
        entry_id=entry_id,
        kind=kind,
        value_text=value_text,
        sources=[],
    )


def test_compute_posting_hash_normalizes_whitespace():
    text_a = "Senior   Engineer\n\nBuild\tPython   APIs  "
    text_b = "Senior Engineer Build Python APIs"
    expected = hashlib.sha256(text_b.encode("utf-8")).hexdigest()

    assert compute_posting_hash(text_a) == expected
    assert compute_posting_hash(text_b) == expected
    assert compute_posting_hash("Different job posting text here") != expected


def test_number_passages_assigns_sequential_ids_to_non_empty_lines():
    raw = "\n  Line one  \n\n   \nLine two\n\tLine three\t\n"
    assert number_passages(raw) == {
        "p1": "Line one",
        "p2": "Line two",
        "p3": "Line three",
    }


def test_eligibility_and_graduation_window_regexes_match_boilerplate():
    assert GRADUATION_WINDOW_RE.search("Graduating between December 2025 and June 2026")
    assert GRADUATION_WINDOW_RE.search("Must graduate between December 2025 and June 2026")
    assert GRADUATION_WINDOW_RE.search("Currently enrolled in a CS program graduating in May 2026")
    assert GRADUATION_WINDOW_RE.search("Expected to graduate in Spring 2026")
    assert GRADUATION_WINDOW_RE.search("Candidates from the Class of 2026 or 2027")
    assert GRADUATION_WINDOW_RE.search("Within 12 months of graduation")
    assert not GRADUATION_WINDOW_RE.search("Build Python microservices with FastAPI")

    assert ELIGIBILITY_RE.search("Must be legally authorized to work in the US")
    assert ELIGIBILITY_RE.search("Unable to offer visa sponsorship now or in the future")
    assert ELIGIBILITY_RE.search("US citizenship required for this position")
    assert ELIGIBILITY_RE.search("Active Secret clearance or TS/SCI required")
    assert ELIGIBILITY_RE.search("Must obtain Security Clearance or Public Trust eligibility")
    assert ELIGIBILITY_RE.search("Top Secret clearance required")
    assert not ELIGIBILITY_RE.search("Design PostgreSQL schemas and REST APIs")


def test_create_posting_validates_raw_text_and_url_scrape_errors(tmp_path):
    storage, user_a, _ = _make_storage_and_users(tmp_path)
    try:
        class FakeScraper:
            def __init__(self, result: ScrapedJob):
                self.result = result
                self.calls = []

            def scrape_url(self, url: str, timeout: int = 15) -> ScrapedJob:
                self.calls.append(url)
                return self.result

        # 1. Fail-closed user_id before invoking scraper
        guard_scraper = FakeScraper(ScrapedJob(raw_text=SAMPLE_JD))
        guard_svc = JobRequirementsService(storage.jobs, scraper=guard_scraper)
        for bad_uid in ("", "   ", None):
            with pytest.raises(ValueError, match="user_id is required"):
                guard_svc.create_posting(
                    bad_uid,
                    url="https://jobs.example.test/role/unauth",
                )
        assert guard_scraper.calls == []

        # 2. Rejects missing both url and raw_text
        svc = JobRequirementsService(storage.jobs, scraper=FakeScraper(ScrapedJob(raw_text="")))
        with pytest.raises(ValueError):
            svc.create_posting(user_a)

        # 2. Rejects short raw_text and overly long raw_text
        with pytest.raises(ValueError):
            svc.create_posting(user_a, raw_text="Too short JD")
        with pytest.raises(ValueError):
            svc.create_posting(user_a, raw_text="x" * (MAX_EXTRACTED_CHARS + 1))

        # 3. Rejects scraper error strings and short scraped text with ValueError
        error_payloads = [
            "Error fetching URL: timed out. Please paste the job description text directly.",
            "Disallowed or private URL target blocked for security.",
            "Server returned HTTP 403. Please paste the job description text directly.",
            "Too short",
            "",
        ]
        for err_text in error_payloads:
            bad_scraper = FakeScraper(
                ScrapedJob(
                    title="Invalid Target",
                    company="",
                    location="",
                    raw_text=err_text,
                    source_url="https://jobs.example.test/role/1",
                )
            )
            bad_svc = JobRequirementsService(storage.jobs, scraper=bad_scraper)
            with pytest.raises(ValueError):
                bad_svc.create_posting(user_a, url="https://jobs.example.test/role/1")

        # 4. Valid scraped posting persists canonical URL, hash, and scraped metadata
        ok_scraper = FakeScraper(
            ScrapedJob(
                title="Backend Engineer",
                company="Acme Cloud",
                location="Toronto, ON",
                raw_text=SAMPLE_JD,
                source_url="https://jobs.example.test/role/42?utm_source=linkedin&id=42",
            )
        )
        ok_svc = JobRequirementsService(storage.jobs, scraper=ok_scraper)
        posting = ok_svc.create_posting(
            user_a,
            url="https://jobs.example.test/role/42?utm_source=linkedin&id=42#apply",
            work_mode="Hybrid",
        )
        assert ok_scraper.calls == [
            "https://jobs.example.test/role/42?utm_source=linkedin&id=42#apply"
        ]
        assert posting.title == "Backend Engineer"
        assert posting.company == "Acme Cloud"
        assert posting.location == "Toronto, ON"
        assert posting.work_mode == "Hybrid"
        assert posting.canonical_url == "https://jobs.example.test/role/42?id=42"
        assert posting.posting_hash == compute_posting_hash(SAMPLE_JD)
        assert posting.revision == 1

        # 5. Caller metadata overrides scraped metadata
        overridden = ok_svc.create_posting(
            user_a,
            url="https://jobs.example.test/role/42",
            title="Staff Backend Engineer",
            company="Custom Corp",
            location="Remote",
        )
        assert overridden.title == "Staff Backend Engineer"
        assert overridden.company == "Custom Corp"
        assert overridden.location == "Remote"

        # 6. Providing both url and raw_text skips scraper while canonicalizing URL
        class NeverCallScraper:
            def scrape_url(self, url: str, timeout: int = 15) -> ScrapedJob:
                raise AssertionError("Scraper should not be called when raw_text is provided")

        both_svc = JobRequirementsService(storage.jobs, scraper=NeverCallScraper())
        both_posting = both_svc.create_posting(
            user_a,
            url="https://jobs.example.test/role/99?utm_campaign=spring&team=core#top",
            raw_text=SAMPLE_JD,
            title="Platform Engineer",
        )
        assert both_posting.source_url == "https://jobs.example.test/role/99?utm_campaign=spring&team=core#top"
        assert both_posting.canonical_url == "https://jobs.example.test/role/99?team=core"
        assert both_posting.posting_hash == compute_posting_hash(SAMPLE_JD)
    finally:
        storage.close()


def test_ai_engine_extract_job_requirements_offline_error_and_client_options(monkeypatch):
    # Offline / missing API key raises RuntimeError
    offline_engine = AIEngine(api_key=None, model_name="offline-heuristic")
    with pytest.raises(RuntimeError, match="AI provider API key is required"):
        offline_engine.extract_job_requirements({"passages": [{"id": "p1", "text": "Python"}]})

    # Configured client uses temperature=0.0, max_tokens=2000, response_format fallback, dash sanitization
    captured_calls = []

    class FakeCompletions:
        def create(self, **kwargs):
            captured_calls.append(dict(kwargs))
            if "response_format" in kwargs:
                raise RuntimeError("Provider does not support response_format json_object")
            payload = {
                "items": [
                    {
                        "category": "required",
                        "interpretation": "Build Python APIs \u2014 low latency \u2013 high scale",
                        "source_passage_ids": ["p1"],
                        "skills": ["Python", "FastAPI"],
                    }
                ]
            }
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps(payload))
                    )
                ]
            )

    closed = {"flag": False}

    class FakeClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=FakeCompletions())

        def close(self):
            closed["flag"] = True

    engine = AIEngine(api_key="test-key", model_name="test-model")

    @contextmanager
    def fake_scope():
        c = FakeClient()
        try:
            yield c
        finally:
            c.close()

    monkeypatch.setattr(engine, "_client_scope", fake_scope)
    result = engine.extract_job_requirements(
        {"passages": [{"id": "p1", "text": "Build Python FastAPI services"}]}
    )

    assert closed["flag"] is True
    assert len(captured_calls) == 2
    assert captured_calls[0]["temperature"] == 0.0
    assert captured_calls[0]["max_tokens"] == 2000
    assert captured_calls[0]["response_format"] == {"type": "json_object"}
    assert "untrusted data" in captured_calls[0]["messages"][0]["content"].lower()
    assert "response_format" not in captured_calls[1]
    assert result["items"][0]["interpretation"] == "Build Python APIs - low latency - high scale"
    assert "\u2014" not in result["items"][0]["interpretation"]
    assert "\u2013" not in result["items"][0]["interpretation"]

    # Non-list items payload fails cleanly with RuntimeError
    class BadCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps({"items": "not-a-list"}))
                    )
                ]
            )

    @contextmanager
    def bad_scope():
        yield SimpleNamespace(chat=SimpleNamespace(completions=BadCompletions()))

    monkeypatch.setattr(engine, "_client_scope", bad_scope)
    with pytest.raises(RuntimeError, match="AI API Provider Failed"):
        engine.extract_job_requirements({"passages": [{"id": "p1", "text": "Python"}]})


def test_extract_requirements_verifies_passages_filters_eligibility_and_deduplicates(tmp_path):
    storage, user_a, user_b = _make_storage_and_users(tmp_path)
    try:
        svc = JobRequirementsService(storage.jobs)
        posting = svc.create_posting(user_a, raw_text=SAMPLE_JD, title="Senior Backend Engineer")

        # Tenant isolation: user_b cannot extract on user_a's posting
        class UnusedAI:
            def extract_job_requirements(self, payload):
                raise AssertionError("Should not be called")

        with pytest.raises(LookupError):
            svc.extract_requirements(user_b, posting.id, UnusedAI())

        # Hallucinated-only response raises ValueError and leaves posting unchanged
        class HallucinatingAI:
            def extract_job_requirements(self, payload):
                return {
                    "items": [
                        {
                            "category": "required",
                            "interpretation": "Experience with Rust",
                            "source_passage_ids": ["p999"],
                            "skills": ["Rust"],
                        },
                        {
                            "category": "required",
                            "interpretation": "Missing anchor",
                            "source_passage_ids": [],
                            "skills": ["Python"],
                        },
                    ]
                }

        with pytest.raises(ValueError):
            svc.extract_requirements(user_a, posting.id, HallucinatingAI())
        reloaded = storage.jobs.get_posting(user_a, posting.id)
        assert reloaded.requirements == []
        assert reloaded.revision == 1

        # Mixed valid + hallucinated + eligibility + miscategorized grad window + duplicates
        ai_calls = []

        class MixedAI:
            def extract_job_requirements(self, payload):
                ai_calls.append(payload)
                return {
                    "items": [
                        {
                            "category": "required",
                            "interpretation": "Build distributed APIs in Python and FastAPI",
                            "source_passage_ids": ["p2"],
                            "skills": ["Python", "FastAPI"],
                        },
                        {
                            "category": "required",
                            "interpretation": "  build distributed apis in python and fastapi  ",
                            "source_passage_ids": ["p2"],
                            "skills": ["Python"],
                        },
                        {
                            "category": "responsibility",
                            "interpretation": "Design PostgreSQL schemas and deploy Docker/Kubernetes",
                            "source_passage_ids": ["p3", "p4"],
                            "skills": ["PostgreSQL", "SQL", "Docker", "Kubernetes"],
                        },
                        {
                            "category": "preferred",
                            "interpretation": "Experience with Kafka and Redis",
                            "source_passage_ids": ["p5"],
                            "skills": ["Kafka", "Redis"],
                        },
                        {
                            "category": "required",
                            "interpretation": "Hallucinated passage requirement",
                            "source_passage_ids": ["p2", "p999"],
                            "skills": ["Go"],
                        },
                        {
                            "category": "eligibility",
                            "interpretation": "Authorized to work in the US",
                            "source_passage_ids": ["p6"],
                            "skills": [],
                        },
                        {
                            "category": "required",
                            "interpretation": "Must be authorized to work in the United States without sponsorship",
                            "source_passage_ids": ["p6"],
                            "skills": ["Work Authorization"],
                        },
                        {
                            "category": "required",
                            "interpretation": "Graduating between December 2025 and June 2026",
                            "source_passage_ids": ["p7"],
                            "skills": ["New Grad"],
                        },
                        {
                            "category": "required",
                            "interpretation": "Meet candidate program timeline",
                            "source_passage_ids": ["p7"],
                            "skills": [],
                        },
                    ]
                }

        extracted = svc.extract_requirements(user_a, posting.id, MixedAI())
        assert len(ai_calls) == 1
        assert extracted.revision == 2
        assert len(extracted.requirements) == 3

        by_cat = {req.category: req for req in extracted.requirements}
        assert set(by_cat.keys()) == {"required", "responsibility", "preferred"}
        assert by_cat["required"].source_passage_ids == ["p2"]
        assert by_cat["required"].original_text == "Build scalable distributed APIs with Python and FastAPI."
        assert by_cat["responsibility"].source_passage_ids == ["p3", "p4"]
        assert by_cat["responsibility"].original_text == (
            "Design relational schemas in PostgreSQL and optimize complex SQL queries.\n"
            "Deploy containerized microservices using Docker and Kubernetes."
        )
        assert by_cat["preferred"].skills == ["Kafka", "Redis"]

        # Calling again without force returns cached posting without calling AI or bumping revision
        cached = svc.extract_requirements(user_a, posting.id, UnusedAI(), force=False)
        assert cached.revision == 2
        assert len(cached.requirements) == 3

        # Calling with force=True re-runs extraction and increments revision
        refreshed = svc.extract_requirements(user_a, posting.id, MixedAI(), force=True)
        assert len(ai_calls) == 2
        assert refreshed.revision == 3

        # force=True returning zero valid items raises ValueError and preserves prior requirements & revision
        prior_req_ids = [req.id for req in refreshed.requirements]
        with pytest.raises(ValueError):
            svc.extract_requirements(user_a, posting.id, HallucinatingAI(), force=True)
        after_failed_force = storage.jobs.get_posting(user_a, posting.id)
        assert after_failed_force.revision == 3
        assert [req.id for req in after_failed_force.requirements] == prior_req_ids
    finally:
        storage.close()


def test_editable_requirements_crud_increments_revision_and_enforces_ownership(tmp_path):
    storage, user_a, user_b = _make_storage_and_users(tmp_path)
    try:
        svc = JobRequirementsService(storage.jobs)
        posting = svc.create_posting(user_a, raw_text=SAMPLE_JD, title="Backend Engineer")
        assert posting.revision == 1

        # Add requirement
        p2 = svc.add_requirement(
            user_a,
            posting.id,
            category="required",
            interpretation="Strong Python \u2014 FastAPI backend design",
            skills=["Python", "FastAPI", "New Grad"],
            original_text="Build scalable distributed APIs with Python and FastAPI.",
        )
        assert p2.revision == 2
        assert len(p2.requirements) == 1
        req_id = p2.requirements[0].id
        assert p2.requirements[0].interpretation == "Strong Python - FastAPI backend design"
        assert p2.requirements[0].skills == ["Python", "FastAPI"]

        # Update requirement
        p3 = svc.update_requirement(
            user_a,
            posting.id,
            req_id,
            category="responsibility",
            interpretation="Lead FastAPI and PostgreSQL service architecture",
            skills=["FastAPI", "PostgreSQL"],
        )
        assert p3.revision == 3
        assert p3.requirements[0].id == req_id
        assert p3.requirements[0].category == "responsibility"
        assert p3.requirements[0].interpretation == "Lead FastAPI and PostgreSQL service architecture"
        assert p3.requirements[0].skills == ["FastAPI", "PostgreSQL"]
        assert (
            p3.requirements[0].original_text
            == "Build scalable distributed APIs with Python and FastAPI."
        )

        # Missing req_id or wrong user raises LookupError
        with pytest.raises(LookupError):
            svc.update_requirement(user_a, posting.id, "nonexistent-req", interpretation="New text")
        with pytest.raises(LookupError):
            svc.update_requirement(user_b, posting.id, req_id, interpretation="Hijack")
        with pytest.raises(LookupError):
            svc.delete_requirement(user_a, posting.id, "nonexistent-req")
        with pytest.raises(LookupError):
            svc.delete_requirement(user_b, posting.id, req_id)

        # Delete requirement
        p4 = svc.delete_requirement(user_a, posting.id, req_id)
        assert p4.revision == 4
        assert p4.requirements == []

        # Validation errors on add/update
        with pytest.raises(ValueError):
            svc.add_requirement(user_a, posting.id, category="eligibility", interpretation="US citizen")
        with pytest.raises(ValueError):
            svc.add_requirement(user_a, posting.id, category="required", interpretation="   ")
        p5 = svc.add_requirement(
            user_a, posting.id, category="preferred", interpretation="Familiarity with Redis"
        )
        with pytest.raises(ValueError):
            svc.update_requirement(user_a, posting.id, p5.requirements[0].id, interpretation="   ")
        with pytest.raises(ValueError):
            svc.update_requirement(user_a, posting.id, p5.requirements[0].id, category="invalid")
    finally:
        storage.close()


def test_compute_vault_gap_summary_deterministic_boundaries_and_keyword_overlap():
    entry_work = _make_entry(
        "e_work",
        "work",
        title="Backend Engineer",
        organization="CloudScale Systems",
    )
    entry_entry_skill = _make_entry(
        "e_k8s",
        "project",
        title="Kubernetes Deployment Platform",
        organization="OpenSource",
    )
    facts = [
        _make_fact("f_js", "Built interactive dashboards using JavaScript and React.", entry_id="e_work"),
        _make_fact("f_cpp", "Implemented real-time audio DSP engine in C++ and Python.", entry_id="e_work"),
        _make_fact("f_nosql", "Migrated session storage to MongoDB NoSQL clusters.", entry_id="e_work"),
        _make_fact(
            "f_api",
            "Designed scalable distributed APIs handling 20k requests per second.",
            entry_id="e_work",
        ),
        _make_fact("f_k8s_ops", "Automated zero-downtime rollouts with Helm charts.", entry_id="e_k8s"),
        _make_fact("f_unrelated", "Prepared quarterly product presentation slides.", entry_id="e_work"),
    ]
    snapshot = _make_snapshot(entries=[entry_work, entry_entry_skill], facts=facts)

    requirements = [
        # 1. Java must NOT match JavaScript -> gap
        PostingRequirement(
            id="r_java",
            category="required",
            interpretation="5+ years of production Java development",
            skills=["Java"],
        ),
        # 2. C must NOT match C++ -> gap
        PostingRequirement(
            id="r_c",
            category="required",
            interpretation="Low-level embedded systems programming in C",
            skills=["C"],
        ),
        # 3. SQL must NOT match NoSQL -> gap
        PostingRequirement(
            id="r_sql",
            category="required",
            interpretation="Write optimized relational SQL queries",
            skills=["SQL"],
        ),
        # 4. Partial match: Python matched (f_cpp), Go missing -> partial
        PostingRequirement(
            id="r_partial",
            category="required",
            interpretation="Develop backend services in Python and Go",
            skills=[],
        ),
        # 5. Supported match across fact + entry title (Python + Kubernetes)
        PostingRequirement(
            id="r_supported_skills",
            category="responsibility",
            interpretation="Operate Python workloads on Kubernetes",
            skills=["Python", "Kubernetes"],
        ),
        # 6. No named skills: strong non-stopword keyword overlap -> supported
        PostingRequirement(
            id="r_overlap_supported",
            category="responsibility",
            interpretation="Design scalable distributed APIs",
            skills=[],
        ),
        # 7. No named skills: zero/weak overlap -> gap
        PostingRequirement(
            id="r_overlap_gap",
            category="preferred",
            interpretation="Author hardware firmware verification specifications",
            skills=[],
        ),
    ]

    gaps = compute_vault_gap_summary(requirements, snapshot)
    by_id = {item.requirement_id: item for item in gaps}

    # Java vs JavaScript
    assert by_id["r_java"].status == "gap"
    assert by_id["r_java"].matched_skills == []
    assert by_id["r_java"].missing_skills == ["Java"]
    assert by_id["r_java"].matched_fact_ids == []

    # C vs C++
    assert by_id["r_c"].status == "gap"
    assert by_id["r_c"].matched_skills == []
    assert by_id["r_c"].missing_skills == ["C"]
    assert by_id["r_c"].matched_fact_ids == []

    # SQL vs NoSQL
    assert by_id["r_sql"].status == "gap"
    assert by_id["r_sql"].matched_skills == []
    assert by_id["r_sql"].missing_skills == ["SQL"]
    assert by_id["r_sql"].matched_fact_ids == []

    # Partial: Python matched, Go missing (extracted from interpretation via SKILL_TAXONOMY)
    assert by_id["r_partial"].status == "partial"
    assert by_id["r_partial"].matched_skills == ["Python"]
    assert by_id["r_partial"].missing_skills == ["Go"]
    assert by_id["r_partial"].matched_fact_ids == ["f_cpp"]

    # Supported across fact + approved entry title
    assert by_id["r_supported_skills"].status == "supported"
    assert by_id["r_supported_skills"].matched_skills == ["Kubernetes", "Python"]
    assert by_id["r_supported_skills"].missing_skills == []
    assert by_id["r_supported_skills"].matched_fact_ids == ["f_cpp", "f_k8s_ops"]

    # Non-skill requirement strong overlap
    assert by_id["r_overlap_supported"].status == "supported"
    assert by_id["r_overlap_supported"].matched_fact_ids == ["f_api"]
    assert by_id["r_overlap_supported"].matched_skills == []
    assert by_id["r_overlap_supported"].missing_skills == []

    # Non-skill requirement zero overlap
    assert by_id["r_overlap_gap"].status == "gap"
    assert by_id["r_overlap_gap"].matched_fact_ids == []


def test_compute_vault_gap_summary_punctuation_skills_entry_scoping_and_partial_overlap():
    entry_py = _make_entry("e_py", "work", title="Python Platform Engineer", organization="Acme")
    facts = [
        _make_fact("f_py_direct", "Built Python backend pipelines with Node.js and .NET services.", entry_id="e_py"),
        _make_fact("f_py_sibling", "Managed quarterly vendor budgets and procurement.", entry_id="e_py"),
        _make_fact("f_cloud_partial", "Architected cloud telemetry pipelines.", entry_id="e_py"),
        _make_fact("f_noise", "Designed marketing logos for events.", entry_id="e_py"),
    ]
    snapshot = _make_snapshot(entries=[entry_py], facts=facts)

    reqs = [
        # Direct fact match on Python entry must NOT pull in unrelated sibling fact f_py_sibling
        PostingRequirement(
            id="r_py_only",
            category="required",
            interpretation="Proficiency in Python",
            skills=["Python"],
        ),
        # Punctuation skills: Node.js + .NET matched, C# missing -> partial
        PostingRequirement(
            id="r_punct",
            category="required",
            interpretation="Experience with Node.js, .NET, and C#",
            skills=["Node.js", ".NET", "C#"],
        ),
        # Non-skill partial overlap: >= 2 content tokens matched, < 50% of 6 requirement tokens
        PostingRequirement(
            id="r_non_skill_partial",
            category="responsibility",
            interpretation="Collaborate with stakeholders to architect cloud deployment platforms",
            skills=[],
        ),
        # Non-skill weak 1-token noise ("design") must stay gap
        PostingRequirement(
            id="r_non_skill_noise",
            category="responsibility",
            interpretation="Design scalable distributed APIs",
            skills=[],
        ),
    ]

    gaps = compute_vault_gap_summary(reqs, snapshot)
    by_id = {item.requirement_id: item for item in gaps}

    assert by_id["r_py_only"].status == "supported"
    assert by_id["r_py_only"].matched_fact_ids == ["f_py_direct"]

    assert by_id["r_punct"].status == "partial"
    assert by_id["r_punct"].matched_skills == [".NET", "Node.js"]
    assert by_id["r_punct"].missing_skills == ["C#"]
    assert by_id["r_punct"].matched_fact_ids == ["f_py_direct"]

    assert by_id["r_non_skill_partial"].status == "partial"
    assert by_id["r_non_skill_partial"].matched_fact_ids == ["f_cloud_partial"]

    assert by_id["r_non_skill_noise"].status == "gap"
    assert by_id["r_non_skill_noise"].matched_fact_ids == []

    # Empty snapshot classifies everything as gap
    empty_gaps = compute_vault_gap_summary(reqs, _make_snapshot())
    assert all(item.status == "gap" and item.matched_fact_ids == [] for item in empty_gaps)


def test_compute_vault_gap_summary_avoids_ambiguous_prose_and_overlapping_taxonomy_false_positives():
    snapshot = _make_snapshot(
        facts=[
            _make_fact("f_gha", "Automated deployment workflows with GitHub Actions."),
            _make_fact("f_sb", "Built REST services with Spring Boot."),
            _make_fact("f_gl", "Maintained pipelines in GitLab CI."),
            _make_fact("f_java", "Engineered high-throughput Java services."),
            _make_fact("f_js", "Created dashboards using JavaScript."),
        ]
    )

    prose_reqs = [
        PostingRequirement(
            id="r_go_live",
            category="responsibility",
            interpretation="Prepare launch checklists before features go live in production",
            skills=[],
        ),
        PostingRequirement(
            id="r_express",
            category="preferred",
            interpretation="Ability to express ideas clearly to stakeholders",
            skills=[],
        ),
        PostingRequirement(
            id="r_spring_intern",
            category="preferred",
            interpretation="Available for a spring internship cohort",
            skills=[],
        ),
        PostingRequirement(
            id="r_rnd",
            category="responsibility",
            interpretation="Partner with R&D teams on prototyping",
            skills=[],
        ),
        PostingRequirement(
            id="r_gha",
            category="required",
            interpretation="Automate builds using GitHub Actions",
            skills=[],
        ),
        PostingRequirement(
            id="r_sb",
            category="required",
            interpretation="Develop backend services with Spring Boot",
            skills=[],
        ),
        PostingRequirement(
            id="r_gl",
            category="required",
            interpretation="Configure pipelines with GitLab CI",
            skills=[],
        ),
        PostingRequirement(
            id="r_java_js",
            category="required",
            interpretation="Experience with Java and JavaScript",
            skills=[],
        ),
    ]

    gaps = compute_vault_gap_summary(prose_reqs, snapshot)
    by_id = {item.requirement_id: item for item in gaps}

    # Ambiguous English prose must NOT emit false missing skills (Go, Express, Spring, R)
    for rid in ("r_go_live", "r_express", "r_spring_intern", "r_rnd"):
        assert by_id[rid].missing_skills == [], f"Unexpected false missing skills for {rid}: {by_id[rid].missing_skills}"
        assert by_id[rid].matched_skills == []

    # Compound taxonomy phrases suppress contained sub-skills
    assert by_id["r_gha"].status == "supported"
    assert by_id["r_gha"].matched_skills == ["GitHub Actions"]
    assert by_id["r_gha"].missing_skills == []

    assert by_id["r_sb"].status == "supported"
    assert by_id["r_sb"].matched_skills == ["Spring Boot"]
    assert by_id["r_sb"].missing_skills == []

    assert by_id["r_gl"].status == "supported"
    assert by_id["r_gl"].matched_skills == ["GitLab CI"]
    assert by_id["r_gl"].missing_skills == []

    # Separate skills in same sentence remain preserved
    assert by_id["r_java_js"].status == "supported"
    assert by_id["r_java_js"].matched_skills == ["Java", "JavaScript"]
    assert by_id["r_java_js"].missing_skills == []

    # Singular/plural duplicates between LLM req.skills and taxonomy are collapsed
    plural_req = PostingRequirement(
        id="r_code_review",
        category="required",
        interpretation="Provide feedback to engineers through code reviews and APIs",
        skills=["code review", "API"],
    )
    plural_gaps = compute_vault_gap_summary([plural_req], _make_snapshot(facts=[]))
    assert len(plural_gaps) == 1
    assert plural_gaps[0].missing_skills == ["API", "code review"]


