from types import SimpleNamespace

from backend import main
from backend.models import SettingsUpdate
from backend.models_vault import VaultContactProfile, VaultEntryCreate, VaultFactCreate
from backend.services.rate_limiter import RateLimiter

SAMPLE_JOB_TEXT = (
    "Senior Backend Engineer - Cloud Platform\n"
    "Build and scale Python and PostgreSQL microservices serving high-throughput APIs.\n"
    "Required: 3+ years of experience with Python, PostgreSQL, and Redis caching.\n"
    "Required: Production experience managing Kubernetes clusters.\n"
    "Preferred: Familiarity with Docker and FastAPI.\n"
    "Must be legally authorized to work in the United States without visa sponsorship.\n"
)


def _seed_approved_vault(user_id: str) -> dict:
    main.storage.vault.upsert_contact_profile(
        user_id,
        VaultContactProfile(
            full_name="Alice Vance",
            phone="555-010-9999",
            email="alice@secret.test",
            location="Seattle, WA",
            work_authorization="Authorized to work in the US",
            linkedin_url="https://linkedin.com/in/alicevance",
            github_url="https://github.com/alicevance",
            portfolio_url="https://alicevance.dev",
        ),
    )

    work = main.storage.vault.create_entry(
        user_id,
        VaultEntryCreate(
            kind="work",
            title="Backend Engineer",
            organization="Acme Corp",
            location="Seattle, WA",
            start_date="Jan 2022",
            end_date="Present",
            is_current=True,
        ),
    )
    f_work_1 = main.storage.vault.create_manual_fact(
        user_id,
        VaultFactCreate(
            entry_id=work.id,
            kind="bullet",
            value_text="Reduced checkout API latency by 35% using Redis caching and Python.",
        ),
    )
    f_work_2 = main.storage.vault.create_manual_fact(
        user_id,
        VaultFactCreate(
            entry_id=work.id,
            kind="bullet",
            value_text="Designed PostgreSQL schemas supporting 50k daily active users.",
        ),
    )

    proj = main.storage.vault.create_entry(
        user_id,
        VaultEntryCreate(
            kind="project",
            title="FlowEngine",
            organization="Open Source",
            start_date="2024",
            end_date="2024",
            project_url="https://github.com/alicevance/flowengine",
        ),
    )
    f_proj = main.storage.vault.create_manual_fact(
        user_id,
        VaultFactCreate(
            entry_id=proj.id,
            kind="bullet",
            value_text="Built asynchronous workflow scheduler with FastAPI and Docker.",
        ),
    )

    edu = main.storage.vault.create_entry(
        user_id,
        VaultEntryCreate(
            kind="education",
            title="B.S. Computer Science",
            organization="State University",
            start_date="2018",
            end_date="2022",
        ),
    )
    f_edu = main.storage.vault.create_manual_fact(
        user_id,
        VaultFactCreate(
            entry_id=edu.id,
            kind="bullet",
            value_text="Completed distributed systems and database internals coursework.",
        ),
    )

    f_skill = main.storage.vault.create_manual_fact(
        user_id,
        VaultFactCreate(
            entry_id=None,
            kind="skill",
            value_text="Python, PostgreSQL, Redis, Docker, FastAPI",
        ),
    )

    return {
        "work_entry_id": work.id,
        "proj_entry_id": proj.id,
        "edu_entry_id": edu.id,
        "work_fact_1": f_work_1.id,
        "work_fact_2": f_work_2.id,
        "proj_fact": f_proj.id,
        "edu_fact": f_edu.id,
        "skill_fact": f_skill.id,
    }


class _StubTailorAI:
    def __init__(self, vault_ids: dict, *, api_key: str = "test-byok-secret-key"):
        self.api_key = api_key
        self.model_name = "stub-tailor-model"
        self.vault_ids = vault_ids
        self.extract_calls = 0
        self.section_payloads = []
        self.rewrite_payloads = []
        self.cover_letter_payloads = []
        self.answer_payloads = []
        self.fail_section = None
        self.fail_error_message = None
        self.inject_placeholder_bullet = False

    def extract_job_requirements(self, payload):
        self.extract_calls += 1
        passages = payload["passages"]
        p_ids = [p["id"] for p in passages]
        items = [
            {
                "category": "required",
                "interpretation": "Build backend services with Python, PostgreSQL, and Redis caching.",
                "source_passage_ids": [p_ids[2] if len(p_ids) > 2 else p_ids[0]],
                "skills": ["Python", "PostgreSQL", "Redis"],
            },
            {
                "category": "required",
                "interpretation": "Manage production Kubernetes clusters.",
                "source_passage_ids": [p_ids[3] if len(p_ids) > 3 else p_ids[0]],
                "skills": ["Kubernetes"],
            },
            {
                "category": "preferred",
                "interpretation": "Experience with Docker and FastAPI services.",
                "source_passage_ids": [p_ids[4] if len(p_ids) > 4 else p_ids[0]],
                "skills": ["Docker", "FastAPI"],
            },
        ]
        if len(p_ids) > 5:
            items.append(
                {
                    "category": "required",
                    "interpretation": "Must be legally authorized to work in the United States.",
                    "source_passage_ids": [p_ids[5]],
                    "skills": [],
                }
            )
        return {"items": items}

    def draft_resume_section(self, payload):
        self.section_payloads.append(payload)
        section = payload["section"]
        if self.fail_section == section:
            msg = self.fail_error_message or f"Simulated upstream failure for {section}"
            raise RuntimeError(msg)

        if section == "skills":
            return {
                "skills": [
                    {
                        "category": "Backend & Infrastructure",
                        "skills": ["Python", "PostgreSQL", "Redis", "Docker", "Kubernetes"],
                    }
                ]
            }
        if section == "work":
            bullets = [
                {
                    "text": "Reduced checkout API latency by 35% using Redis caching and Python.",
                    "fact_ids": [self.vault_ids["work_fact_1"]],
                    "bold_spans": ["35%"],
                },
                {
                    "text": "Designed PostgreSQL schemas on Kubernetes supporting 50k daily active users.",
                    "fact_ids": [self.vault_ids["work_fact_2"]],
                    "bold_spans": ["50k"],
                },
            ]
            if self.inject_placeholder_bullet:
                bullets.append(
                    {
                        "text": "Improved Python API throughput by [X%] with Redis caching.",
                        "fact_ids": [self.vault_ids["work_fact_1"]],
                        "bold_spans": [],
                    }
                )
            return {
                "entries": [
                    {
                        "entry_id": self.vault_ids["work_entry_id"],
                        "bullets": bullets,
                    }
                ]
            }
        if section == "projects":
            return {
                "entries": [
                    {
                        "entry_id": self.vault_ids["proj_entry_id"],
                        "bullets": [
                            {
                                "text": "Built asynchronous workflow scheduler with FastAPI and Docker.",
                                "fact_ids": [self.vault_ids["proj_fact"]],
                                "bold_spans": ["FastAPI"],
                            }
                        ],
                    }
                ]
            }
        if section == "education":
            return {
                "entries": [
                    {
                        "entry_id": self.vault_ids["edu_entry_id"],
                        "bullets": [
                            {
                                "text": "Completed distributed systems and database internals coursework.",
                                "fact_ids": [self.vault_ids["edu_fact"]],
                                "bold_spans": [],
                            }
                        ],
                    }
                ]
            }
        raise ValueError(f"Unexpected section {section}")

    def rewrite_single_bullet(self, payload):
        self.rewrite_payloads.append(payload)
        return {
            "text": "Accelerated checkout API response times by 35% through Redis caching in Python.",
            "fact_ids": [self.vault_ids["work_fact_1"]],
            "bold_spans": ["35%", "Redis"],
        }

    def draft_cover_letter_v3(self, payload):
        self.cover_letter_payloads.append(payload)
        return {
            "subject_line": "Application for Senior Backend Engineer at CloudCo",
            "paragraphs": [
                "I bring hands-on backend engineering experience building Python and PostgreSQL systems at Acme Corp.",
                "By introducing Redis caching, I reduced checkout API latency by 35% while maintaining service reliability.",
            ],
            "linkedin_note": "Hi team, I applied for the Senior Backend Engineer role and would love to connect.",
            "citations": [self.vault_ids["work_fact_1"], self.vault_ids["work_fact_2"]],
        }

    def draft_application_answer(self, payload):
        self.answer_payloads.append(payload)
        return {
            "answer_text": "At Acme Corp I reduced checkout API latency by 35% using Redis and Python and built PostgreSQL schemas for 50k daily active users.",
            "citations": [self.vault_ids["work_fact_1"], self.vault_ids["work_fact_2"]],
            "needs_user_input": False,
            "clarifying_question": "",
        }


def test_full_tailor_e2e_lifecycle(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    vault_ids = _seed_approved_vault(alpha_user["id"])
    stub_ai = _StubTailorAI(vault_ids)
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)

    # 1. Create job posting with tracking params stripped into canonical_url
    create_job = client.post(
        "/api/v3/jobs",
        headers=alpha,
        json={
            "url": "https://jobs.example.test/backend-eng?utm_source=linkedin&ref=abc",
            "raw_text": SAMPLE_JOB_TEXT,
            "title": "Senior Backend Engineer",
            "company": "CloudCo",
            "location": "Remote",
            "work_mode": "Remote",
            "salary_range": "$150k - $180k",
        },
    )
    assert create_job.status_code == 200, create_job.text
    job = create_job.json()
    job_id = job["id"]
    assert job["canonical_url"] == "https://jobs.example.test/backend-eng"
    assert job["title"] == "Senior Backend Engineer"

    # List & get job
    list_resp = client.get("/api/v3/jobs", headers=alpha)
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    get_job = client.get(f"/api/v3/jobs/{job_id}", headers=alpha)
    assert get_job.status_code == 200
    assert get_job.json()["posting"]["id"] == job_id
    assert get_job.json()["gap_summary"] == []

    # 2. Extract requirements (eligibility boilerplate stripped)
    extract_resp = client.post(f"/api/v3/jobs/{job_id}/requirements", headers=alpha)
    assert extract_resp.status_code == 200, extract_resp.text
    ext_body = extract_resp.json()
    reqs = ext_body["posting"]["requirements"]
    assert len(reqs) == 3
    assert all("authorized to work" not in r["interpretation"].lower() for r in reqs)
    gap_by_req = {g["requirement_id"]: g for g in ext_body["gap_summary"]}
    k8s_req = next(r for r in reqs if "Kubernetes" in r["skills"])
    assert gap_by_req[k8s_req["id"]]["status"] == "gap"

    # Calling without force returns cached requirements without another LLM call
    cached_extract = client.post(f"/api/v3/jobs/{job_id}/requirements", headers=alpha)
    assert cached_extract.status_code == 200
    assert stub_ai.extract_calls == 1

    # Calling with force=true (query) and JSON body force=True re-runs extraction
    force_query = client.post(f"/api/v3/jobs/{job_id}/requirements?force=true", headers=alpha)
    assert force_query.status_code == 200
    assert stub_ai.extract_calls == 2

    force_body = client.post(
        f"/api/v3/jobs/{job_id}/requirements",
        headers=alpha,
        json={"force": True},
    )
    assert force_body.status_code == 200
    assert stub_ai.extract_calls == 3

    # 3. Requirement item CRUD (add -> edit -> delete)
    add_item = client.post(
        f"/api/v3/jobs/{job_id}/requirements/items",
        headers=alpha,
        json={
            "category": "responsibility",
            "interpretation": "Optimize Redis caching layer for high throughput.",
            "skills": ["Redis"],
        },
    )
    assert add_item.status_code == 200, add_item.text
    added_req = add_item.json()["posting"]["requirements"][-1]
    added_req_id = added_req["id"]

    edit_item = client.put(
        f"/api/v3/jobs/{job_id}/requirements/items/{added_req_id}",
        headers=alpha,
        json={
            "category": "required",
            "interpretation": "Optimize Redis and Python caching layer.",
            "skills": ["Redis", "Python"],
        },
    )
    assert edit_item.status_code == 200, edit_item.text
    updated_req = next(
        r for r in edit_item.json()["posting"]["requirements"] if r["id"] == added_req_id
    )
    assert updated_req["category"] == "required"
    assert "Python" in updated_req["skills"]

    del_item = client.delete(
        f"/api/v3/jobs/{job_id}/requirements/items/{added_req_id}",
        headers=alpha,
    )
    assert del_item.status_code == 200, del_item.text
    assert all(r["id"] != added_req_id for r in del_item.json()["posting"]["requirements"])

    # 4. Create tailored draft
    create_draft = client.post(
        "/api/tailor/drafts",
        headers=alpha,
        json={"job_posting_id": job_id, "template_id": "classic_ats"},
    )
    assert create_draft.status_code == 200, create_draft.text
    draft = create_draft.json()
    draft_id = draft["id"]
    assert draft["template_id"] == "classic_ats"

    list_drafts = client.get(f"/api/tailor/drafts?job_posting_id={job_id}", headers=alpha)
    assert list_drafts.status_code == 200
    assert len(list_drafts.json()) == 1

    # 5. Generate all sections
    gen_all = client.post(f"/api/tailor/drafts/{draft_id}/sections/all", headers=alpha)
    assert gen_all.status_code == 200, gen_all.text
    detail = gen_all.json()
    assert detail["draft"]["section_status"] == {
        "skills": "complete",
        "work": "complete",
        "projects": "complete",
        "education": "complete",
    }
    assert detail["vault_changed"] is False
    assert detail["posting_changed"] is False

    # Verify ZERO PII leaked in section payloads
    all_sec_str = str(stub_ai.section_payloads)
    assert "alice@secret.test" not in all_sec_str
    assert "555-010-9999" not in all_sec_str
    assert "Alice Vance" not in all_sec_str

    # Verify skills verifier dropped hallucinated Kubernetes
    rendered_skills = [
        s for grp in detail["draft"]["sections"]["skills"] for s in grp["skills"]
    ]
    assert "Python" in rendered_skills
    assert "Kubernetes" not in rendered_skills

    # Verify project dates stripped
    proj_entries = detail["draft"]["sections"]["projects"]
    assert len(proj_entries) == 1
    assert proj_entries[0]["start_date"] == ""
    assert proj_entries[0]["end_date"] == ""

    # Verify work bullet with hallucinated Kubernetes blocks export readiness
    work_bullets = detail["draft"]["sections"]["work"][0]["bullets"]
    assert len(work_bullets) == 2
    verified_bullet = next(b for b in work_bullets if b["claim_status"] == "VERIFIED")
    k8s_bullet = next(b for b in work_bullets if b["claim_status"] == "UNVERIFIED_SKILL")
    assert "Kubernetes" in k8s_bullet["unverified_tools"]
    assert k8s_bullet["user_confirmed"] is False
    assert detail["export_readiness"]["ready"] is False
    assert k8s_bullet["id"] in detail["export_readiness"]["blocking_bullet_ids"]

    # 6. User confirms hallucinated bullet AND saves it to Vault
    confirm_resp = client.put(
        f"/api/tailor/drafts/{draft_id}/bullets/{k8s_bullet['id']}",
        headers=alpha,
        json={"confirm": True, "save_to_vault": True},
    )
    assert confirm_resp.status_code == 200, confirm_resp.text
    confirmed_detail = confirm_resp.json()
    assert confirmed_detail["export_readiness"]["ready"] is True
    assert confirmed_detail["export_readiness"]["blocking_bullet_ids"] == []
    updated_k8s_bullet = next(
        b
        for b in confirmed_detail["draft"]["sections"]["work"][0]["bullets"]
        if b["id"] == k8s_bullet["id"]
    )
    assert updated_k8s_bullet["user_confirmed"] is True
    assert updated_k8s_bullet["claim_status"] == "VERIFIED"

    # Verify fact was persisted as approved in the Vault
    vault_view = client.get("/api/vault", headers=alpha).json()
    work_group = next(
        g for g in vault_view["entries"] if g["entry"]["id"] == vault_ids["work_entry_id"]
    )
    assert any(
        f["status"] == "approved"
        and any(alt["value_text"] == k8s_bullet["text"] for alt in f["alternatives"])
        for f in work_group["facts"]
    )

    # 7. Regenerate single bullet
    regen_resp = client.post(
        f"/api/tailor/drafts/{draft_id}/bullets/{verified_bullet['id']}/regenerate",
        headers=alpha,
        json={"target_keyword": "Redis", "instruction": "Emphasize speed"},
    )
    assert regen_resp.status_code == 200, regen_resp.text
    regen_bullet = next(
        b
        for b in regen_resp.json()["draft"]["sections"]["work"][0]["bullets"]
        if b["id"] == verified_bullet["id"]
    )
    assert "Accelerated checkout API" in regen_bullet["text"]
    assert regen_bullet["claim_status"] == "VERIFIED"

    # 8. Switch template
    switch_resp = client.patch(
        f"/api/tailor/drafts/{draft_id}/template",
        headers=alpha,
        json={"template_id": "modern_minimal"},
    )
    assert switch_resp.status_code == 200, switch_resp.text
    assert switch_resp.json()["draft"]["template_id"] == "modern_minimal"

    # 9. Cover letter generation (PII stripped from LLM, signature attached locally)
    cl_resp = client.post(f"/api/tailor/drafts/{draft_id}/cover-letter", headers=alpha)
    assert cl_resp.status_code == 200, cl_resp.text
    cl = cl_resp.json()
    assert cl["signature_name"] == "Alice Vance"
    assert len(cl["paragraphs"]) == 2
    assert cl["linkedin_note"]
    cl_payload_str = str(stub_ai.cover_letter_payloads)
    assert "alice@secret.test" not in cl_payload_str
    assert "555-010-9999" not in cl_payload_str
    assert "Alice Vance" not in cl_payload_str

    # 10. Application Q&A: regular question + unknown salary question
    ans_regular = client.post(
        f"/api/tailor/drafts/{draft_id}/answers",
        headers=alpha,
        json={
            "question": "Why are you a strong fit for this backend engineering role?",
            "word_limit": 120,
            "tone": "confident",
        },
    )
    assert ans_regular.status_code == 200, ans_regular.text
    ans1 = ans_regular.json()
    assert ans1["needs_user_input"] is False
    assert ans1["is_stale"] is False
    assert "35%" in ans1["answer_text"]
    assert len(stub_ai.answer_payloads) == 1

    ans_salary = client.post(
        f"/api/tailor/drafts/{draft_id}/answers",
        headers=alpha,
        json={"question": "What are your desired salary expectations?"},
    )
    assert ans_salary.status_code == 200, ans_salary.text
    ans2 = ans_salary.json()
    assert ans2["needs_user_input"] is True
    assert ans2["answer_text"] == ""
    assert "salary" in ans2["clarifying_question"].lower()
    # Unknown personal fact must NOT invoke the LLM
    assert len(stub_ai.answer_payloads) == 1

    # List answers before edit -> not stale
    answers_before = client.get(f"/api/tailor/drafts/{draft_id}/answers", headers=alpha)
    assert answers_before.status_code == 200
    assert len(answers_before.json()) == 2
    assert all(a["is_stale"] is False for a in answers_before.json())

    # 11. Inline edit a bullet -> bumps draft_revision -> answers become stale!
    edit_bullet = client.put(
        f"/api/tailor/drafts/{draft_id}/bullets/{verified_bullet['id']}",
        headers=alpha,
        json={
            "text": "Cut checkout API latency by 35% with Redis caching in Python.",
        },
    )
    assert edit_bullet.status_code == 200, edit_bullet.text

    answers_after = client.get(f"/api/tailor/drafts/{draft_id}/answers", headers=alpha)
    assert answers_after.status_code == 200
    assert len(answers_after.json()) == 2
    assert all(a["is_stale"] is True for a in answers_after.json())

    # 12. Remove a bullet
    rm_bullet = client.put(
        f"/api/tailor/drafts/{draft_id}/bullets/{verified_bullet['id']}",
        headers=alpha,
        json={"remove": True},
    )
    assert rm_bullet.status_code == 200
    remaining_ids = [
        b["id"] for b in rm_bullet.json()["draft"]["sections"]["work"][0]["bullets"]
    ]
    assert verified_bullet["id"] not in remaining_ids

    # 13. Delete draft and job posting
    del_draft = client.delete(f"/api/tailor/drafts/{draft_id}", headers=alpha)
    assert del_draft.status_code == 200
    assert del_draft.json() == {"success": True}
    assert client.get(f"/api/tailor/drafts/{draft_id}", headers=alpha).status_code == 404

    del_job = client.delete(f"/api/v3/jobs/{job_id}", headers=alpha)
    assert del_job.status_code == 200
    assert del_job.json() == {"success": True}
    assert client.get(f"/api/v3/jobs/{job_id}", headers=alpha).status_code == 404


def test_multi_tenant_auth_and_isolation_all_routes(two_users, monkeypatch):
    client, alpha, beta = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    beta_user = main.storage.get_user_by_email("beta@example.test")
    alpha_vault = _seed_approved_vault(alpha_user["id"])
    _seed_approved_vault(beta_user["id"])

    stub_ai = _StubTailorAI(alpha_vault)
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)

    # Seed Alpha's job, requirements, draft, bullets, and answers
    job = client.post(
        "/api/v3/jobs",
        headers=alpha,
        json={"raw_text": SAMPLE_JOB_TEXT, "title": "Backend Engineer", "company": "AlphaCo"},
    ).json()
    job_id = job["id"]
    ext = client.post(f"/api/v3/jobs/{job_id}/requirements", headers=alpha).json()
    req_id = ext["posting"]["requirements"][0]["id"]
    draft = client.post(
        "/api/tailor/drafts",
        headers=alpha,
        json={"job_posting_id": job_id},
    ).json()
    draft_id = draft["id"]
    sec = client.post(f"/api/tailor/drafts/{draft_id}/sections/work", headers=alpha).json()
    bullet_id = sec["draft"]["sections"]["work"][0]["bullets"][0]["id"]
    client.post(
        f"/api/tailor/drafts/{draft_id}/answers",
        headers=alpha,
        json={"question": "Why AlphaCo?"},
    )

    # 1. Unauthenticated (401) across ALL /api/v3/jobs/* and /api/tailor/* routes
    unauth_cases = [
        ("POST", "/api/v3/jobs", {"raw_text": SAMPLE_JOB_TEXT}),
        ("GET", "/api/v3/jobs", None),
        ("GET", f"/api/v3/jobs/{job_id}", None),
        ("DELETE", f"/api/v3/jobs/{job_id}", None),
        ("POST", f"/api/v3/jobs/{job_id}/requirements", None),
        (
            "POST",
            f"/api/v3/jobs/{job_id}/requirements/items",
            {"category": "required", "interpretation": "Python"},
        ),
        (
            "PUT",
            f"/api/v3/jobs/{job_id}/requirements/items/{req_id}",
            {"interpretation": "Edited"},
        ),
        ("DELETE", f"/api/v3/jobs/{job_id}/requirements/items/{req_id}", None),
        ("POST", "/api/tailor/drafts", {"job_posting_id": job_id}),
        ("GET", "/api/tailor/drafts", None),
        ("GET", f"/api/tailor/drafts/{draft_id}", None),
        ("DELETE", f"/api/tailor/drafts/{draft_id}", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/sections/work", None),
        ("PATCH", f"/api/tailor/drafts/{draft_id}/template", {"template_id": "modern_minimal"}),
        ("PUT", f"/api/tailor/drafts/{draft_id}/bullets/{bullet_id}", {"confirm": True}),
        ("POST", f"/api/tailor/drafts/{draft_id}/bullets/{bullet_id}/regenerate", {}),
        ("POST", f"/api/tailor/drafts/{draft_id}/cover-letter", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/answers", {"question": "Why?"}),
        ("GET", f"/api/tailor/drafts/{draft_id}/answers", None),
    ]
    for method, path, payload in unauth_cases:
        resp = client.request(method, path, json=payload)
        assert resp.status_code == 401, f"Expected 401 for {method} {path}, got {resp.status_code}"

    # 2. Cross-tenant isolation: Beta gets 404 on EVERY Alpha resource (even without BYOK!)
    monkeypatch.setattr(
        main,
        "get_ai_engine",
        lambda user_id=None: SimpleNamespace(api_key="", model_name="offline-heuristic"),
    )
    assert client.get("/api/v3/jobs", headers=beta).json() == []
    assert client.get("/api/tailor/drafts", headers=beta).json() == []
    assert client.get(f"/api/tailor/drafts?job_posting_id={job_id}", headers=beta).json() == []

    foreign_cases = [
        ("GET", f"/api/v3/jobs/{job_id}", None),
        ("DELETE", f"/api/v3/jobs/{job_id}", None),
        ("POST", f"/api/v3/jobs/{job_id}/requirements", None),
        (
            "POST",
            f"/api/v3/jobs/{job_id}/requirements/items",
            {"category": "required", "interpretation": "Hijack"},
        ),
        (
            "PUT",
            f"/api/v3/jobs/{job_id}/requirements/items/{req_id}",
            {"interpretation": "Hijack"},
        ),
        ("DELETE", f"/api/v3/jobs/{job_id}/requirements/items/{req_id}", None),
        ("POST", "/api/tailor/drafts", {"job_posting_id": job_id}),
        ("GET", f"/api/tailor/drafts/{draft_id}", None),
        ("DELETE", f"/api/tailor/drafts/{draft_id}", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/sections/work", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/sections/all", None),
        ("PATCH", f"/api/tailor/drafts/{draft_id}/template", {"template_id": "compact_1page"}),
        ("PUT", f"/api/tailor/drafts/{draft_id}/bullets/{bullet_id}", {"confirm": True}),
        ("POST", f"/api/tailor/drafts/{draft_id}/bullets/{bullet_id}/regenerate", {}),
        ("POST", f"/api/tailor/drafts/{draft_id}/cover-letter", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/answers", {"question": "Why?"}),
        ("GET", f"/api/tailor/drafts/{draft_id}/answers", None),
    ]
    for method, path, payload in foreign_cases:
        resp = client.request(method, path, headers=beta, json=payload)
        assert resp.status_code == 404, f"Expected 404 for Beta {method} {path}, got {resp.status_code}: {resp.text}"

    # Verify Alpha's resources are completely untouched
    assert client.get(f"/api/v3/jobs/{job_id}", headers=alpha).status_code == 200
    assert client.get(f"/api/tailor/drafts/{draft_id}", headers=alpha).status_code == 200


def test_url_validation_and_posting_creation_guards(two_users, monkeypatch):
    client, alpha, _ = two_users

    # Unsafe URL schemes, private IPs, userinfo, and disallowed ports rejected with 400
    # BOTH alone and when raw_text is also provided (100% offline, zero DNS)
    for bad_url in (
        "javascript:alert(1)",
        "file:///etc/passwd",
        "ftp://jobs.example.test/role",
        "not-a-valid-url",
        "https://bad host/path",
        "http://127.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost/internal",
        "http://user:pass@jobs.example.test/role",
        "https://jobs.example.test:8443/role",
    ):
        r1 = client.post("/api/v3/jobs", headers=alpha, json={"url": bad_url})
        assert r1.status_code == 400, f"Expected 400 for url={bad_url}, got {r1.status_code}"

        r2 = client.post(
            "/api/v3/jobs",
            headers=alpha,
            json={"url": bad_url, "raw_text": SAMPLE_JOB_TEXT},
        )
        assert r2.status_code == 400, f"Expected 400 for url={bad_url} with raw_text, got {r2.status_code}"

    # Private / loopback URL blocked offline by scraper SSRF guard -> 400
    ssrf_resp = client.post(
        "/api/v3/jobs",
        headers=alpha,
        json={"url": "http://127.0.0.1/internal-job"},
    )
    assert ssrf_resp.status_code == 400

    # Short raw_text (< 30 chars) and empty body -> 400
    assert client.post("/api/v3/jobs", headers=alpha, json={"raw_text": "Too short"}).status_code == 400
    assert client.post("/api/v3/jobs", headers=alpha, json={}).status_code == 400

    # Monkeypatched main.scraper works dynamically (success + failure)
    class _FakeScraper:
        def scrape_url(self, url):
            if "broken" in url:
                return SimpleNamespace(
                    title="",
                    company="",
                    location="",
                    raw_text="Error fetching URL: 403 Forbidden",
                )
            return SimpleNamespace(
                title="Platform Engineer",
                company="ScrapedCo",
                location="NYC",
                raw_text=SAMPLE_JOB_TEXT,
            )

    monkeypatch.setattr(main, "scraper", _FakeScraper())

    ok_scrape = client.post(
        "/api/v3/jobs",
        headers=alpha,
        json={"url": "https://jobs.example.test/platform"},
    )
    assert ok_scrape.status_code == 200, ok_scrape.text
    assert ok_scrape.json()["title"] == "Platform Engineer"
    assert ok_scrape.json()["company"] == "ScrapedCo"

    fail_scrape = client.post(
        "/api/v3/jobs",
        headers=alpha,
        json={"url": "https://jobs.example.test/broken"},
    )
    assert fail_scrape.status_code == 400


def test_byok_409_guard_on_all_llm_routes(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    vault_ids = _seed_approved_vault(alpha_user["id"])

    # Create job, draft, and one bullet using stub AI first
    stub_ai = _StubTailorAI(vault_ids)
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)
    job_id = client.post(
        "/api/v3/jobs",
        headers=alpha,
        json={"raw_text": SAMPLE_JOB_TEXT, "title": "Backend Engineer"},
    ).json()["id"]
    draft_id = client.post(
        "/api/tailor/drafts",
        headers=alpha,
        json={"job_posting_id": job_id},
    ).json()["id"]
    sec = client.post(f"/api/tailor/drafts/{draft_id}/sections/work", headers=alpha).json()
    bullet_id = sec["draft"]["sections"]["work"][0]["bullets"][0]["id"]

    # Case 1: Real get_ai_engine with no API key configured (offline/empty key)
    monkeypatch.undo()
    llm_routes = [
        ("POST", f"/api/v3/jobs/{job_id}/requirements", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/sections/skills", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/sections/all", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/bullets/{bullet_id}/regenerate", {}),
        ("POST", f"/api/tailor/drafts/{draft_id}/cover-letter", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/answers", {"question": "Why us?"}),
    ]
    for method, path, payload in llm_routes:
        resp = client.request(method, path, headers=alpha, json=payload)
        assert resp.status_code == 409, f"Expected 409 for {method} {path}, got {resp.status_code}"
        assert resp.json()["detail"]["error_type"] == "ai_provider_required"

    # Case 2: Configured key but offline mode enabled or case-variant Offline-Heuristic model
    main.storage.update_settings(
        SettingsUpdate(api_key="real-key", use_offline_mode=True, model_name="gpt-4o-mini"),
        user_id=alpha_user["id"],
    )
    resp_offline = client.post(f"/api/v3/jobs/{job_id}/requirements", headers=alpha)
    assert resp_offline.status_code == 409
    assert resp_offline.json()["detail"]["error_type"] == "ai_provider_required"

    monkeypatch.setattr(
        main,
        "get_ai_engine",
        lambda user_id=None: SimpleNamespace(api_key="some-key", model_name="OFFLINE-HEURISTIC"),
    )
    resp_case = client.post(f"/api/tailor/drafts/{draft_id}/cover-letter", headers=alpha)
    assert resp_case.status_code == 409
    assert resp_case.json()["detail"]["error_type"] == "ai_provider_required"


def test_rate_limit_429_and_per_section_all_enforcement(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    vault_ids = _seed_approved_vault(alpha_user["id"])
    stub_ai = _StubTailorAI(vault_ids)
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)

    job_id = client.post(
        "/api/v3/jobs",
        headers=alpha,
        json={"raw_text": SAMPLE_JOB_TEXT, "title": "Backend Engineer"},
    ).json()["id"]
    draft_id = client.post(
        "/api/tailor/drafts",
        headers=alpha,
        json={"job_posting_id": job_id},
    ).json()["id"]

    # Pre-consume 28 of 30 tokens -> only 2 tokens remain
    limiter = RateLimiter(main.storage)
    for _ in range(28):
        allowed, _, _ = limiter.check("user_ai_ops", alpha_user["id"], limit=30, window_seconds=60)
        assert allowed is True

    # section="all" must consume per section: skills (29) + work (30) succeed, projects (31) -> 429!
    rl_all = client.post(f"/api/tailor/drafts/{draft_id}/sections/all", headers=alpha)
    assert rl_all.status_code == 429, rl_all.text
    assert "retry-after" in {k.lower() for k in rl_all.headers.keys()}

    # Earlier 2 sections must remain persisted as complete; projects & education stayed pending
    detail = client.get(f"/api/tailor/drafts/{draft_id}", headers=alpha).json()
    assert detail["draft"]["section_status"] == {
        "skills": "complete",
        "work": "complete",
        "projects": "pending",
        "education": "pending",
    }
    bullet_id = detail["draft"]["sections"]["work"][0]["bullets"][0]["id"]

    # All other LLM endpoints also enforce 429 when exhausted
    for method, path, payload in (
        ("POST", f"/api/v3/jobs/{job_id}/requirements", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/bullets/{bullet_id}/regenerate", {}),
        ("POST", f"/api/tailor/drafts/{draft_id}/cover-letter", None),
        ("POST", f"/api/tailor/drafts/{draft_id}/answers", {"question": "Why this role?"}),
    ):
        resp = client.request(method, path, headers=alpha, json=payload)
        assert resp.status_code == 429, f"Expected 429 for {method} {path}, got {resp.status_code}"
        assert "retry-after" in {k.lower() for k in resp.headers.keys()}


def test_partial_failure_placeholder_confirm_and_error_safety(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")

    # Creating a draft with zero approved Vault facts -> 400
    job_id = client.post(
        "/api/v3/jobs",
        headers=alpha,
        json={"raw_text": SAMPLE_JOB_TEXT, "title": "Backend Engineer"},
    ).json()["id"]
    no_facts_resp = client.post(
        "/api/tailor/drafts",
        headers=alpha,
        json={"job_posting_id": job_id},
    )
    assert no_facts_resp.status_code == 400

    # Seed approved vault and configure stub AI with placeholder bullet + partial failure on work
    vault_ids = _seed_approved_vault(alpha_user["id"])
    stub_ai = _StubTailorAI(vault_ids, api_key="sk-super-secret-value-12345")
    stub_ai.inject_placeholder_bullet = True
    stub_ai.fail_section = "projects"
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)

    draft_id = client.post(
        "/api/tailor/drafts",
        headers=alpha,
        json={"job_posting_id": job_id},
    ).json()["id"]

    # section="all" where projects fails after skills & work succeed -> returns partial success
    partial = client.post(f"/api/tailor/drafts/{draft_id}/sections/all", headers=alpha)
    assert partial.status_code == 200, partial.text
    p_body = partial.json()
    assert p_body["draft"]["section_status"] == {
        "skills": "complete",
        "work": "complete",
        "projects": "failed",
        "education": "complete",
    }

    # Confirming a bullet that still has [X%] placeholder -> 400
    work_bullets = p_body["draft"]["sections"]["work"][0]["bullets"]
    placeholder_bullet = next(b for b in work_bullets if "[X%]" in b["text"])
    bad_confirm = client.put(
        f"/api/tailor/drafts/{draft_id}/bullets/{placeholder_bullet['id']}",
        headers=alpha,
        json={"confirm": True},
    )
    assert bad_confirm.status_code == 400

    # Inline edit length cap (> 500 chars) -> 422
    too_long = client.put(
        f"/api/tailor/drafts/{draft_id}/bullets/{placeholder_bullet['id']}",
        headers=alpha,
        json={"text": "A" * 501},
    )
    assert too_long.status_code == 422

    # Missing requirement / bullet IDs -> 404; invalid template -> 422
    assert (
        client.put(
            f"/api/v3/jobs/{job_id}/requirements/items/req_missing",
            headers=alpha,
            json={"interpretation": "Updated"},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/api/v3/jobs/{job_id}/requirements/items/req_missing",
            headers=alpha,
        ).status_code
        == 404
    )
    assert (
        client.put(
            f"/api/tailor/drafts/{draft_id}/bullets/bul_missing",
            headers=alpha,
            json={"confirm": True},
        ).status_code
        == 404
    )
    assert (
        client.patch(
            f"/api/tailor/drafts/{draft_id}/template",
            headers=alpha,
            json={"template_id": "invalid_template"},
        ).status_code
        == 422
    )

    # Single-section failure -> 502 and NEVER leaks API key in error detail
    stub_ai.fail_section = "projects"
    stub_ai.fail_error_message = "Upstream 500 with Bearer sk-super-secret-value-12345"
    fail_single = client.post(f"/api/tailor/drafts/{draft_id}/sections/projects", headers=alpha)
    assert fail_single.status_code == 502
    assert "sk-super-secret-value-12345" not in fail_single.text
    assert fail_single.json()["detail"]["error_type"] == "ai_api_error"


def test_local_short_circuits_and_500_vs_502_error_isolation(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")
    vault_ids = _seed_approved_vault(alpha_user["id"])
    stub_ai = _StubTailorAI(vault_ids, api_key="sk-secret-key-99999")
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)

    # Seed job with extracted requirements and a draft with a bullet
    job_id = client.post(
        "/api/v3/jobs",
        headers=alpha,
        json={"raw_text": SAMPLE_JOB_TEXT, "title": "Backend Engineer"},
    ).json()["id"]
    ext = client.post(f"/api/v3/jobs/{job_id}/requirements", headers=alpha)
    assert ext.status_code == 200
    draft_id = client.post(
        "/api/tailor/drafts",
        headers=alpha,
        json={"job_posting_id": job_id},
    ).json()["id"]
    sec = client.post(f"/api/tailor/drafts/{draft_id}/sections/work", headers=alpha).json()
    bullet_id = sec["draft"]["sections"]["work"][0]["bullets"][0]["id"]

    # Reset user_ai_ops quota and remove BYOK key (switch to unconfigured offline engine)
    with main.storage._get_cursor() as cursor:
        cursor.execute(
            main.storage._format_sql("DELETE FROM rate_limits WHERE subject = ?"),
            (alpha_user["id"],),
        )
    monkeypatch.setattr(
        main,
        "get_ai_engine",
        lambda user_id=None: SimpleNamespace(api_key="", model_name="offline-heuristic"),
    )

    # 1. Missing bullet_id on regenerate -> 404 BEFORE BYOK 409 check!
    missing_regen = client.post(
        f"/api/tailor/drafts/{draft_id}/bullets/bul_nonexistent/regenerate",
        headers=alpha,
        json={},
    )
    assert missing_regen.status_code == 404

    # 2. Cached POST /requirements (force=False) succeeds with 200 without BYOK and burns 0 user_ai_ops
    cached_req = client.post(f"/api/v3/jobs/{job_id}/requirements", headers=alpha)
    assert cached_req.status_code == 200, cached_req.text
    assert len(cached_req.json()["posting"]["requirements"]) == 3

    # Force re-extraction still requires BYOK -> 409
    forced_req = client.post(f"/api/v3/jobs/{job_id}/requirements?force=true", headers=alpha)
    assert forced_req.status_code == 409

    # 3. Local short-circuit Q&A (salary + pure work authorization) succeeds without BYOK
    #    and burns 0 user_ai_ops quota!
    salary_ans = client.post(
        f"/api/tailor/drafts/{draft_id}/answers",
        headers=alpha,
        json={"question": "What are your salary expectations?"},
    )
    assert salary_ans.status_code == 200, salary_ans.text
    assert salary_ans.json()["needs_user_input"] is True

    work_auth_ans = client.post(
        f"/api/tailor/drafts/{draft_id}/answers",
        headers=alpha,
        json={"question": "Are you legally authorized to work in the US?"},
    )
    assert work_auth_ans.status_code == 200, work_auth_ans.text
    assert work_auth_ans.json()["needs_user_input"] is False
    assert "Authorized to work in the US" in work_auth_ans.json()["answer_text"]

    # Verify user_ai_ops count is still 0 (full 30 tokens available)
    limiter = RateLimiter(main.storage)
    for _ in range(30):
        allowed, _, _ = limiter.check("user_ai_ops", alpha_user["id"], limit=30, window_seconds=60)
        assert allowed is True

    # Reset quota and restore configured stub AI to test 500 vs 502 isolation
    with main.storage._get_cursor() as cursor:
        cursor.execute(
            main.storage._format_sql("DELETE FROM rate_limits WHERE subject = ?"),
            (alpha_user["id"],),
        )
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)

    # 4. Unexpected DB/repository error -> generic HTTP 500 (never 502 ai_api_error, never leaks DB text)
    def _boom_db(*args, **kwargs):
        raise RuntimeError("sqlite internal secret path /var/lib/private.db")

    monkeypatch.setattr(main.storage.jobs, "update_requirements", _boom_db)
    db_err_jobs = client.post(f"/api/v3/jobs/{job_id}/requirements?force=true", headers=alpha)
    assert db_err_jobs.status_code == 500
    assert db_err_jobs.json() == {"detail": "Internal server error."}
    assert "private.db" not in db_err_jobs.text

    monkeypatch.setattr(main.storage.tailor, "save_draft_sections", _boom_db)
    db_err_sec = client.post(f"/api/tailor/drafts/{draft_id}/sections/skills", headers=alpha)
    assert db_err_sec.status_code == 500
    assert db_err_sec.json() == {"detail": "Internal server error."}
    assert "private.db" not in db_err_sec.text

    db_err_all = client.post(f"/api/tailor/drafts/{draft_id}/sections/all", headers=alpha)
    assert db_err_all.status_code == 500
    assert db_err_all.json() == {"detail": "Internal server error."}
    assert "private.db" not in db_err_all.text

    db_err_regen = client.post(
        f"/api/tailor/drafts/{draft_id}/bullets/{bullet_id}/regenerate",
        headers=alpha,
        json={},
    )
    assert db_err_regen.status_code == 500
    assert db_err_regen.json() == {"detail": "Internal server error."}
    assert "private.db" not in db_err_regen.text

    monkeypatch.setattr(main.storage.tailor, "create_answer", _boom_db)
    db_err_ans = client.post(
        f"/api/tailor/drafts/{draft_id}/answers",
        headers=alpha,
        json={"question": "Why are you excited about this role?"},
    )
    assert db_err_ans.status_code == 500
    assert db_err_ans.json() == {"detail": "Internal server error."}
    assert "private.db" not in db_err_ans.text

    # 5. Upstream AI exception still maps to HTTP 502 with API key redacted
    def _boom_ai(*args, **kwargs):
        raise RuntimeError("Provider rejected Bearer sk-secret-key-99999 with 503")

    monkeypatch.setattr(stub_ai, "draft_cover_letter_v3", _boom_ai)
    ai_err_cl = client.post(f"/api/tailor/drafts/{draft_id}/cover-letter", headers=alpha)
    assert ai_err_cl.status_code == 502
    assert ai_err_cl.json()["detail"]["error_type"] == "ai_api_error"
    assert "sk-secret-key-99999" not in ai_err_cl.text
    assert "[REDACTED]" in ai_err_cl.json()["detail"]["message"]

    # 6. Unmatched /api/... paths containing URL-encoded slashes/colons return 404 (not 500 on Windows SPAStaticFiles)
    bad_path = client.get(
        "/api/v3/jobs/https%3A%2F%2Fjob-boards.greenhouse.io%2Faffirm%2Fjobs%2F8234910003",
        headers=alpha,
    )
    assert bad_path.status_code == 404


