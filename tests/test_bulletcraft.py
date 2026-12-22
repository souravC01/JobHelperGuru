from backend.models_tailor import (
    DraftBullet,
    DraftSectionEntry,
    DraftSections,
    TailoredDraft,
)
from backend.models_vault import (
    ApprovedVaultFact,
    ApprovedVaultSnapshot,
    VaultContactProfile,
    VaultEntry,
)
from backend.services.bulletcraft import (
    CANONICAL_TECH_TERMS,
    NUMBER_RE,
    PLACEHOLDER_METRIC_RE,
    QUALIFIER_PHRASES,
    BulletVerificationResult,
    check_export_readiness,
    detect_unverified_technologies,
    has_unfilled_placeholder,
    verify_draft_bullet,
)


def _make_entry(
    entry_id: str,
    kind: str = "work",
    title: str = "Software Engineer",
    organization: str = "Acme Corp",
) -> VaultEntry:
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
    *,
    entry_id=None,
    kind: str = "bullet",
) -> ApprovedVaultFact:
    return ApprovedVaultFact(
        fact_id=fact_id,
        entry_id=entry_id,
        kind=kind,
        value_text=value_text,
        sources=[],
    )


def _make_snapshot(entries=None, facts=None) -> ApprovedVaultSnapshot:
    return ApprovedVaultSnapshot(
        contact_profile=VaultContactProfile(full_name="Test Candidate"),
        entries=entries or [],
        facts=facts or [],
        vault_hash="snapshot_hash_1",
    )


def _make_draft(
    *,
    work=None,
    projects=None,
    education=None,
) -> TailoredDraft:
    return TailoredDraft(
        id="draft_1",
        user_id="user_1",
        job_posting_id="job_1",
        template_id="classic_ats",
        sections=DraftSections(
            work=work or [],
            projects=projects or [],
            education=education or [],
        ),
        vault_hash="snapshot_hash_1",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


def test_canonical_tech_terms_and_constants_exist():
    expected = {
        "Spring Security",
        "Spring Boot",
        "FastAPI",
        "Flask",
        "Django",
        "Express",
        "Next.js",
        "Node.js",
        "React",
        "Vue.js",
        "Angular",
        "TypeScript",
        "JavaScript",
        "Python",
        "Java",
        "Go",
        "Rust",
        "C++",
        "C#",
        ".NET",
        "SQL",
        "PostgreSQL",
        "MySQL",
        "MongoDB",
        "Oracle",
        "Redis",
        "Kafka",
        "RabbitMQ",
        "Docker",
        "Kubernetes",
        "AWS",
        "Azure",
        "GCP",
        "Terraform",
        "Jenkins",
        "GitHub Actions",
        "JUnit",
        "TestNG",
        "Pytest",
        "Playwright",
        "Selenium",
        "Postman",
        "GraphQL",
        "REST",
        "gRPC",
        "Microservices",
        "CI/CD",
        "Linux",
        "Git",
        "Maven",
        "Gradle",
        "Tailwind",
        "Vite",
        "PyTorch",
        "TensorFlow",
        "LangChain",
        "Pandas",
        "NumPy",
        "Spark",
        "Airflow",
        "Snowflake",
        "BigQuery",
        "Cloudflare",
        "Vercel",
        "Neon",
        "OAuth",
        "JWT",
        "BCrypt",
    }
    assert isinstance(CANONICAL_TECH_TERMS, tuple)
    assert expected.issubset(set(CANONICAL_TECH_TERMS))
    assert "without" in QUALIFIER_PHRASES
    assert "never" in QUALIFIER_PHRASES
    assert NUMBER_RE.findall("Cut latency by 40% and 120ms for 10,000+ users") == [
        "40%",
        "120ms",
        "10,000+",
    ]
    assert PLACEHOLDER_METRIC_RE.search("Improved latency by [X%]")


def test_detect_unverified_technologies_alias_normalization_and_punctuation():
    # Canonical aliases of evidenced tools must NEVER false-flag
    assert (
        detect_unverified_technologies(
            "Built RESTful APIs in Node and JS backed by Postgres on K8s using OOP",
            [
                "Developed REST services with Node.js, JavaScript, PostgreSQL, Kubernetes, and OOPS"
            ],
        )
        == []
    )
    assert (
        detect_unverified_technologies(
            "Architected Microservices Architecture with TS, Golang, and Vue",
            [
                "Designed Microservices in TypeScript, Go, and Vue.js on Google Cloud and Amazon Web Services"
            ],
        )
        == []
    )
    assert (
        detect_unverified_technologies(
            "Styled dashboards with Tailwind and processed ETL jobs on Spark in AWS and GCP",
            [
                "Used Tailwind CSS, Apache Spark, Amazon Web Services, and Google Cloud"
            ],
        )
        == []
    )

    # Punctuation-aware boundaries: JavaScript != Java, C# != C++, NoSQL != SQL
    assert detect_unverified_technologies(
        "Implemented backend services in Java and C++ with SQL",
        ["Built frontend in JavaScript with C# and NoSQL storage"],
    ) == ["C++", "Java", "SQL"]

    # .NET and C# match accurately
    assert (
        detect_unverified_technologies(
            "Built enterprise APIs with .NET and C#",
            ["Developed .NET services in C#"],
        )
        == []
    )

    # Ambiguous English words should not false-flag case-sensitive tools
    assert (
        detect_unverified_technologies(
            "Automated the rest of the checkout flow to go live in spring across worker node clusters",
            ["Built automated checkout deployment workflow across distributed worker clusters"],
        )
        == []
    )

    # Specific Spring Security is caught when only Spring Boot is evidenced
    assert detect_unverified_technologies(
        "Hardened endpoints with Spring Security and JWT",
        ["Built backend microservices using Spring Boot and JWT"],
    ) == ["Spring Security"]

    # Genuine hallucinations returned sorted
    assert detect_unverified_technologies(
        "Orchestrated Kubernetes clusters with Kafka event streams and Docker",
        ["Containerized Python services with Docker"],
    ) == ["Kafka", "Kubernetes"]


def test_verify_natural_what_how_result_rewrite_passes_as_verified():
    snapshot = _make_snapshot(
        entries=[_make_entry("w1", "work", "Backend Engineer", "FinTech Inc")],
        facts=[
            _make_fact(
                "f1",
                "Built FastAPI billing endpoints with PostgreSQL and Redis caching, cutting p99 latency by 40%.",
                entry_id="w1",
            )
        ],
    )
    result = verify_draft_bullet(
        "Architected high-throughput billing APIs using FastAPI, Postgres, and Redis caching to reduce p99 response latency by 40%.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
        bold_spans=["FastAPI", "40%", "NotInBullet", "FastAPI"],
    )
    assert isinstance(result, BulletVerificationResult)
    assert result.accepted is True
    assert result.claim_status == "VERIFIED"
    assert result.unverified_tools == []
    assert result.violations == []
    assert result.warning is None
    assert result.bold_spans == ["FastAPI", "40%"]


def test_rule_a_dashes_length_empty_and_single_sentence():
    snapshot = _make_snapshot(
        entries=[_make_entry("w1", "work", "Engineer", "Corp")],
        facts=[
            _make_fact(
                "f1",
                "Built .NET, ASP.NET, Node.js, Vue.js, React.js, Next.js, and Express.js apps in U.S. regions achieving 3.5x speedup on v2.4.",
                entry_id="w1",
            )
        ],
    )

    # Dash sanitization
    dash_res = verify_draft_bullet(
        "Built Node.js services \u2014 scaled 2023\u20132025 workloads by 3.5x",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert "\u2014" not in dash_res.text
    assert "\u2013" not in dash_res.text
    assert "Node.js services, scaled 2023-2025" in dash_res.text

    # Single-sentence safe with dotted tech names, abbreviations, decimals, versions
    dotted_res = verify_draft_bullet(
        "Built .NET, ASP.NET, Node.js, Vue.js, React.js, Next.js, and Express.js apps (e.g. U.S. edge nodes, i.e. v2.4) achieving 3.5x speedup.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert dotted_res.accepted is True
    assert dotted_res.claim_status == "VERIFIED"

    # Multi-sentence rejected
    multi_res = verify_draft_bullet(
        "Built Node.js APIs for U.S. users. Achieved 3.5x speedup.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert multi_res.accepted is False
    assert "Bullet must be a single sentence." in multi_res.violations

    # Multi-sentence right after Node.js rejected
    multi_tech_res = verify_draft_bullet(
        "Built backend with Node.js. Achieved 3.5x speedup.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert multi_tech_res.accepted is False
    assert "Bullet must be a single sentence." in multi_tech_res.violations

    # Empty rejected
    empty_res = verify_draft_bullet(
        "   ",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert empty_res.accepted is False
    assert empty_res.violations

    # > 300 chars rejected
    long_text = "Built Node.js APIs " + ("with scalable components " * 15)
    assert len(long_text) > 300
    long_res = verify_draft_bullet(
        long_text,
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert long_res.accepted is False
    assert "Bullet exceeds maximum length of 300 characters." in long_res.violations


def test_rule_b_fact_ownership_lock():
    snapshot = _make_snapshot(
        entries=[
            _make_entry("w1", "work", "Role A", "Org A"),
            _make_entry("w2", "work", "Role B", "Org B"),
        ],
        facts=[
            _make_fact("f_w1", "Built FastAPI services.", entry_id="w1", kind="bullet"),
            _make_fact("f_w2", "Managed Kafka streams.", entry_id="w2", kind="bullet"),
            _make_fact("f_skill", "PostgreSQL", entry_id=None, kind="skill"),
            _make_fact("f_tool", "Docker", entry_id=None, kind="tool"),
            _make_fact("f_standalone_bullet", "Led architecture reviews.", entry_id=None, kind="bullet"),
        ],
    )

    # Empty fact_ids rejected
    res_empty = verify_draft_bullet(
        "Built FastAPI services.",
        fact_ids=[],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert res_empty.accepted is False
    assert "Bullet must cite at least one approved vault fact." in res_empty.violations

    # Unknown fact_id rejected
    res_unknown = verify_draft_bullet(
        "Built FastAPI services.",
        fact_ids=["does_not_exist"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert res_unknown.accepted is False
    assert "Cited fact does not belong to this entry." in res_unknown.violations

    # Foreign entry_id rejected
    res_foreign = verify_draft_bullet(
        "Managed Kafka streams.",
        fact_ids=["f_w2"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert res_foreign.accepted is False
    assert "Cited fact does not belong to this entry." in res_foreign.violations

    # Standalone non-skill/tool fact rejected when entry_id is set
    res_standalone_bullet = verify_draft_bullet(
        "Led architecture reviews.",
        fact_ids=["f_standalone_bullet"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert res_standalone_bullet.accepted is False
    assert "Cited fact does not belong to this entry." in res_standalone_bullet.violations

    # Standalone skill/tool facts ARE allowed alongside entry fact
    res_with_skill = verify_draft_bullet(
        "Built FastAPI services backed by PostgreSQL in Docker.",
        fact_ids=["f_w1", "f_skill", "f_tool"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert res_with_skill.accepted is True
    assert res_with_skill.claim_status == "VERIFIED"


def test_rule_c_qualifier_polarity_lock():
    snapshot = _make_snapshot(
        entries=[_make_entry("w1", "work", "SRE", "CloudCo")],
        facts=[
            _make_fact(
                "f1",
                "Executed zero-downtime database migrations without service interruption.",
                entry_id="w1",
            ),
            _make_fact(
                "f2",
                "Maintained checkout API latency under 50ms for payment requests.",
                entry_id="w1",
            ),
        ],
    )

    # Dropping "without" rejected
    dropped_res = verify_draft_bullet(
        "Executed database migrations with minimal service interruption.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert dropped_res.accepted is False
    assert "Qualifier polarity changed from cited vault facts." in dropped_res.violations

    # Adding "never" rejected
    added_never = verify_draft_bullet(
        "Maintained checkout API latency under 50ms and never dropped payment requests.",
        fact_ids=["f2"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert added_never.accepted is False
    assert "Qualifier polarity changed from cited vault facts." in added_never.violations

    # Inverting "under" -> "over" rejected
    inverted_bound = verify_draft_bullet(
        "Maintained checkout API latency over 50ms for payment requests.",
        fact_ids=["f2"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert inverted_bound.accepted is False
    assert "Qualifier polarity changed from cited vault facts." in inverted_bound.violations

    # Preserving "without" passes
    preserved = verify_draft_bullet(
        "Delivered database migrations without service interruption.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert preserved.accepted is True
    assert preserved.claim_status == "VERIFIED"


def test_rule_d_placeholders_unverified_metrics_and_swapped_figures():
    snapshot = _make_snapshot(
        entries=[_make_entry("w1", "work", "Backend Engineer", "ScaleCo")],
        facts=[
            _make_fact(
                "f_dual",
                "Reduced API latency by 40% and increased throughput by 10% across checkout services.",
                entry_id="w1",
            ),
            _make_fact(
                "f_slash",
                "40% latency / 10% throughput improvement across payment pipeline.",
                entry_id="w1",
            ),
            _make_fact(
                "f_lat",
                "Reduced p99 latency by 40% via Redis caching.",
                entry_id="w1",
            ),
            _make_fact(
                "f_tp",
                "Boosted order throughput by 10% using connection pooling.",
                entry_id="w1",
            ),
        ],
    )

    # Placeholder detection helper
    assert has_unfilled_placeholder("Cut latency by [X%]") is True
    assert has_unfilled_placeholder("Served [N] enterprise clients") is True
    assert has_unfilled_placeholder("Reduced response time by [X ms]") is True
    assert has_unfilled_placeholder("Supported [Y users] daily") is True
    assert has_unfilled_placeholder("Improved conversion by [number]") is True
    assert has_unfilled_placeholder("Cut latency by 40% across 12 services") is False

    # Placeholder classified as UNVERIFIED_METRIC
    ph_res = verify_draft_bullet(
        "Improved checkout API performance by [X%] across services.",
        fact_ids=["f_dual"],
        entry_id="w1",
        snapshot=snapshot,
        requested_status="VERIFIED",
    )
    assert ph_res.accepted is True
    assert ph_res.claim_status == "UNVERIFIED_METRIC"
    assert ph_res.warning is not None
    assert "placeholder" in ph_res.warning.lower()

    # Fabricated concrete metric downgraded to UNVERIFIED_METRIC
    fab_res = verify_draft_bullet(
        "Reduced API latency by 37% across checkout services.",
        fact_ids=["f_dual"],
        entry_id="w1",
        snapshot=snapshot,
        requested_status="VERIFIED",
    )
    assert fab_res.accepted is True
    assert fab_res.claim_status == "UNVERIFIED_METRIC"
    assert fab_res.warning is not None

    # Even if LLM requests VERIFIED_DERIVED_METRIC, unknown concrete number stays UNVERIFIED_METRIC
    fab_derived = verify_draft_bullet(
        "Reduced API latency by 37% across checkout services.",
        fact_ids=["f_dual"],
        entry_id="w1",
        snapshot=snapshot,
        requested_status="VERIFIED_DERIVED_METRIC",
    )
    assert fab_derived.accepted is True
    assert fab_derived.claim_status == "UNVERIFIED_METRIC"

    # Swapped metrics in slash format rejected
    swap_slash = verify_draft_bullet(
        "Achieved 10% latency / 40% throughput improvement across payment pipeline.",
        fact_ids=["f_slash"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert swap_slash.accepted is False
    assert "Metric figure was swapped away from its source claim." in swap_slash.violations

    # Swapped metrics in prose rejected
    swap_prose = verify_draft_bullet(
        "Reduced API latency by 10% and increased throughput by 40% across checkout services.",
        fact_ids=["f_dual"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert swap_prose.accepted is False
    assert "Metric figure was swapped away from its source claim." in swap_prose.violations

    # Valid rewording keeping metrics attached to claims passes
    valid_dual = verify_draft_bullet(
        "Cut API latency by 40% while boosting throughput by 10% for checkout services.",
        fact_ids=["f_dual"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert valid_dual.accepted is True
    assert valid_dual.claim_status == "VERIFIED"

    # Valid multi-fact merge passes; swapped multi-fact merge rejected
    valid_merge = verify_draft_bullet(
        "Reduced p99 latency by 40% via Redis caching and boosted order throughput by 10%.",
        fact_ids=["f_lat", "f_tp"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert valid_merge.accepted is True
    assert valid_merge.claim_status == "VERIFIED"

    swapped_merge = verify_draft_bullet(
        "Reduced p99 latency by 10% via Redis caching and boosted order throughput by 40%.",
        fact_ids=["f_lat", "f_tp"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert swapped_merge.accepted is False
    assert "Metric figure was swapped away from its source claim." in swapped_merge.violations


def test_rule_e_tool_hallucination_and_entry_evidence_scoping():
    snapshot = _make_snapshot(
        entries=[
            _make_entry("w1", "work", "Python FastAPI Developer", "Acme"),
            _make_entry("w2", "work", "Platform Engineer", "OtherCorp"),
        ],
        facts=[
            _make_fact("f1", "Built billing APIs backed by PostgreSQL.", entry_id="w1"),
            _make_fact("f2", "Containerized local dev workflows with Docker.", entry_id="w1"),
            _make_fact("f_other", "Operated Kubernetes and Kafka pipelines.", entry_id="w2"),
        ],
    )

    # Hallucinated Kubernetes/Kafka (even though present in ANOTHER role w2) -> UNVERIFIED_SKILL
    hallucinated = verify_draft_bullet(
        "Deployed billing APIs on Kubernetes with Kafka event streaming.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
        requested_status="VERIFIED",
    )
    assert hallucinated.accepted is True
    assert hallucinated.claim_status == "UNVERIFIED_SKILL"
    assert hallucinated.unverified_tools == ["Kafka", "Kubernetes"]
    assert hallucinated.warning is not None
    assert "Kafka" in hallucinated.warning
    assert "Kubernetes" in hallucinated.warning

    # Same-entry fact (Docker) + entry title (Python, FastAPI) + alias (Postgres) -> VERIFIED
    evidenced = verify_draft_bullet(
        "Built Python FastAPI billing APIs with Postgres and Docker.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert evidenced.accepted is True
    assert evidenced.claim_status == "VERIFIED"
    assert evidenced.unverified_tools == []
    assert evidenced.warning is None


def test_rule_f_and_g_derived_status_and_bold_spans():
    snapshot = _make_snapshot(
        entries=[_make_entry("w1", "work", "Engineer", "Corp")],
        facts=[
            _make_fact(
                "f1",
                "Engineered Python ETL pipeline processing 50k records daily across 5 regions.",
                entry_id="w1",
            )
        ],
    )
    res = verify_draft_bullet(
        "Engineered Python ETL pipeline processing 50k records daily across 5 regions.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
        requested_status="VERIFIED_DERIVED_METRIC",
        bold_spans=["Python", "50k", "5 regions", "ETL", "records", "MissingSpan", "Python"],
    )
    assert res.accepted is True
    assert res.claim_status == "VERIFIED_DERIVED_METRIC"
    assert res.bold_spans == ["Python", "50k", "5 regions", "ETL"]


def test_check_export_readiness_blocks_and_passes():
    # 1. Blocks unconfirmed UNVERIFIED_SKILL, unconfirmed UNVERIFIED_METRIC,
    #    confirmed bullet WITH unfilled [X%], and project dates.
    blocking_draft = _make_draft(
        work=[
            DraftSectionEntry(
                entry_id="w1",
                kind="work",
                title="SWE",
                organization="Acme",
                start_date="Jan 2024",
                end_date="Present",
                bullets=[
                    DraftBullet(
                        id="b_ok",
                        text="Built FastAPI services cutting latency by 40%.",
                        fact_ids=["f1"],
                        claim_status="VERIFIED",
                    ),
                    DraftBullet(
                        id="b_skill",
                        text="Deployed services on Kubernetes.",
                        fact_ids=["f1"],
                        claim_status="UNVERIFIED_SKILL",
                        user_confirmed=False,
                    ),
                    DraftBullet(
                        id="b_placeholder_confirmed",
                        text="Cut API response time by [X%].",
                        fact_ids=["f1"],
                        claim_status="UNVERIFIED_METRIC",
                        user_confirmed=True,
                    ),
                ],
            )
        ],
        projects=[
            DraftSectionEntry(
                entry_id="p1",
                kind="project",
                title="JobHelperGuru",
                start_date="Jan 2025",
                end_date="Mar 2025",
                bullets=[
                    DraftBullet(
                        id="b_proj",
                        text="Built React dashboard.",
                        fact_ids=["f2"],
                        claim_status="VERIFIED",
                    )
                ],
            )
        ],
        education=[
            DraftSectionEntry(
                entry_id="e1",
                kind="education",
                title="B.S. Computer Science",
                organization="State U",
                bullets=[
                    DraftBullet(
                        id="b_edu_metric",
                        text="Ranked top 5% in capstone competition.",
                        fact_ids=["f3"],
                        claim_status="UNVERIFIED_METRIC",
                        user_confirmed=False,
                    )
                ],
            )
        ],
    )

    readiness = check_export_readiness(blocking_draft)
    assert readiness.ready is False
    assert set(readiness.blocking_bullet_ids) == {
        "b_skill",
        "b_placeholder_confirmed",
        "b_edu_metric",
    }
    assert any("JobHelperGuru" in r and "date" in r.lower() for r in readiness.reasons)
    assert any("placeholder" in r.lower() for r in readiness.reasons)

    # 2. Passes once claims are confirmed/verified, placeholders filled, and project dates cleared
    ready_draft = _make_draft(
        work=[
            DraftSectionEntry(
                entry_id="w1",
                kind="work",
                title="SWE",
                organization="Acme",
                start_date="Jan 2024",
                end_date="Present",
                bullets=[
                    DraftBullet(
                        id="b_ok",
                        text="Built FastAPI services cutting latency by 40%.",
                        fact_ids=["f1"],
                        claim_status="VERIFIED",
                    ),
                    DraftBullet(
                        id="b_derived",
                        text="Doubled throughput from 500 to 1000 req/s.",
                        fact_ids=["f1"],
                        claim_status="VERIFIED_DERIVED_METRIC",
                    ),
                    DraftBullet(
                        id="b_confirmed_skill",
                        text="Deployed services on Kubernetes.",
                        fact_ids=["f1"],
                        claim_status="UNVERIFIED_SKILL",
                        user_confirmed=True,
                    ),
                    DraftBullet(
                        id="b_confirmed_metric",
                        text="Cut API response time by 35%.",
                        fact_ids=["f1"],
                        claim_status="UNVERIFIED_METRIC",
                        user_confirmed=True,
                    ),
                ],
            )
        ],
        projects=[
            DraftSectionEntry(
                entry_id="p1",
                kind="project",
                title="JobHelperGuru",
                start_date="",
                end_date="",
                bullets=[
                    DraftBullet(
                        id="b_proj",
                        text="Built React dashboard.",
                        fact_ids=["f2"],
                        claim_status="VERIFIED",
                    )
                ],
            )
        ],
        education=[
            DraftSectionEntry(
                entry_id="e1",
                kind="education",
                title="B.S. Computer Science",
                organization="State U",
                bullets=[
                    DraftBullet(
                        id="b_edu",
                        text="Completed Distributed Systems and Algorithms coursework.",
                        fact_ids=["f3"],
                        claim_status="VERIFIED",
                    )
                ],
            )
        ],
    )

    ready_result = check_export_readiness(ready_draft)
    assert ready_result.ready is True
    assert ready_result.blocking_bullet_ids == []
    assert ready_result.reasons == []


def test_edge_cases_metric_swap_no_separator_and_one_way_implications():
    # One-way parent/child tech implications
    assert detect_unverified_technologies("Built APIs with .NET", ["Built APIs with ASP.NET"]) == []
    assert detect_unverified_technologies("Built APIs with ASP.NET", ["Built APIs with .NET"]) == ["ASP.NET"]
    assert detect_unverified_technologies("Configured GitHub Actions", ["Hosted code on GitHub"]) == [
        "GitHub Actions"
    ]
    assert detect_unverified_technologies("Hosted code on GitHub", ["Configured GitHub Actions"]) == []

    # No-separator dual metrics swap vs valid rewrite
    snapshot = _make_snapshot(
        entries=[_make_entry("w1", "work", "Engineer", "Corp")],
        facts=[
            _make_fact(
                "f1",
                "Built 3 microservices handling 50k requests per second with FastAPI.",
                entry_id="w1",
            )
        ],
    )
    valid_res = verify_draft_bullet(
        "Engineered 3 FastAPI microservices processing 50k requests per second.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert valid_res.accepted is True
    assert valid_res.claim_status == "VERIFIED"

    swapped_res = verify_draft_bullet(
        "Built 50k microservices handling 3 requests per second with FastAPI.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert swapped_res.accepted is False
    assert "Metric figure was swapped away from its source claim." in swapped_res.violations

    # Placeholder variants including [?%] and VERIFIED bullet edited with placeholder blocked at export
    assert has_unfilled_placeholder("Boosted conversion by [?%]") is True
    assert has_unfilled_placeholder("arr[i] = items[0]") is False

    edited_placeholder_draft = _make_draft(
        projects=[
            DraftSectionEntry(
                entry_id="p1",
                kind="project",
                title="SoloApp",
                start_date="",
                end_date="2025",
                bullets=[
                    DraftBullet(
                        id="b_verified_with_ph",
                        text="Cut build time by [N] seconds.",
                        fact_ids=["f1"],
                        claim_status="VERIFIED",
                        user_confirmed=True,
                    )
                ],
            )
        ]
    )
    blocked = check_export_readiness(edited_placeholder_draft)
    assert blocked.ready is False
    assert blocked.blocking_bullet_ids == ["b_verified_with_ph"]
    assert any("SoloApp" in r for r in blocked.reasons)


def test_fix_round_1_metric_swap_parallel_clauses_one_word_gap_and_dash():
    snapshot = _make_snapshot(
        entries=[_make_entry("w1", "work", "Backend Engineer", "Acme")],
        facts=[
            _make_fact(
                "f_shared_verb",
                "Reduced latency by 40% and reduced errors by 10%.",
                entry_id="w1",
            ),
            _make_fact(
                "f_shared_noun",
                "Reduced API latency by 40% and reduced API errors by 10%.",
                entry_id="w1",
            ),
            _make_fact(
                "f_p99_p95",
                "Improved p99 latency by 40% and improved p95 latency by 10%.",
                entry_id="w1",
            ),
            _make_fact(
                "f_gap_1",
                "Delivered 500ms latency for 99.9% uptime in production.",
                entry_id="w1",
            ),
            _make_fact(
                "f_gap_2",
                "Handled 500k users with 99.9% uptime.",
                entry_id="w1",
            ),
            _make_fact(
                "f_dash",
                "Achieved 500ms latency \u2013 99.9% uptime across services.",
                entry_id="w1",
            ),
            _make_fact(
                "f_valid_1",
                "Cut latency by 40% and scaled to 10k users.",
                entry_id="w1",
            ),
            _make_fact(
                "f_valid_2",
                "Reduced checkout latency by 40% and lowered error rate by 10%.",
                entry_id="w1",
            ),
        ],
    )

    swapped_cases = [
        ("f_shared_verb", "Reduced latency by 10% and reduced errors by 40%."),
        ("f_shared_noun", "Reduced API latency by 10% and reduced API errors by 40%."),
        ("f_p99_p95", "Improved p99 latency by 10% and improved p95 latency by 40%."),
        ("f_gap_1", "Delivered 99.9% latency for 500ms uptime in production."),
        ("f_gap_2", "Handled 99.9% users with 500k uptime."),
        ("f_dash", "Achieved 99.9% latency \u2013 500ms uptime across services."),
    ]
    for fid, swapped_text in swapped_cases:
        res = verify_draft_bullet(
            swapped_text, fact_ids=[fid], entry_id="w1", snapshot=snapshot
        )
        assert res.accepted is False, f"Expected swap rejection for: {swapped_text}"
        assert "Metric figure was swapped away from its source claim." in res.violations

    # Legitimate rewrites must STILL pass as VERIFIED
    valid_1 = verify_draft_bullet(
        "Cut latency by 40% while scaling to 10k users.",
        fact_ids=["f_valid_1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert valid_1.accepted is True
    assert valid_1.claim_status == "VERIFIED"

    valid_2 = verify_draft_bullet(
        "Lowered checkout latency by 40% and reduced error rates by 10%.",
        fact_ids=["f_valid_2"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert valid_2.accepted is True
    assert valid_2.claim_status == "VERIFIED"


def test_fix_round_1_ms_sentence_boundary_and_honorifics():
    snapshot = _make_snapshot(
        entries=[_make_entry("w1", "work", "Engineer", "Acme")],
        facts=[
            _make_fact(
                "f1",
                "Cut p99 latency by 50 ms using Redis caching.",
                entry_id="w1",
            ),
            _make_fact(
                "f2",
                "Collaborated with Dr. Smith and Ms. Patel on FastAPI services.",
                entry_id="w1",
            ),
        ],
    )

    # Lowercase "ms." must NOT be masked as honorific "Ms."
    multi_ms = verify_draft_bullet(
        "Cut p99 latency by 50 ms. Built Redis cache.",
        fact_ids=["f1"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert multi_ms.accepted is False
    assert "Bullet must be a single sentence." in multi_ms.violations

    # Capitalized honorifics still pass single-sentence check
    honorific_ok = verify_draft_bullet(
        "Collaborated with Dr. Smith and Ms. Patel on FastAPI services.",
        fact_ids=["f2"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert honorific_ok.accepted is True
    assert honorific_ok.claim_status == "VERIFIED"


def test_fix_round_1_cross_bound_inversions_and_directional_verb_flips():
    snapshot = _make_snapshot(
        entries=[_make_entry("w1", "work", "Engineer", "Acme")],
        facts=[
            _make_fact("f_under", "Maintained latency under 50ms.", entry_id="w1"),
            _make_fact("f_upto", "Supported up to 10k concurrent users.", entry_id="w1"),
            _make_fact("f_atleast", "Sustained at least 99% availability.", entry_id="w1"),
            _make_fact("f_dec", "Reduced API latency by 40%.", entry_id="w1"),
            _make_fact("f_inc", "Increased checkout throughput by 30%.", entry_id="w1"),
        ],
    )

    rejected_cases = [
        ("f_under", "Maintained latency more than 50ms."),
        ("f_under", "Maintained latency at least 50ms."),
        ("f_upto", "Supported over 10k concurrent users."),
        ("f_upto", "Supported at least 10k concurrent users."),
        ("f_atleast", "Sustained up to 99% availability."),
        ("f_atleast", "Sustained under 99% availability."),
        ("f_dec", "Increased API latency by 40%."),
        ("f_inc", "Reduced checkout throughput by 30%."),
    ]
    for fid, bad_text in rejected_cases:
        res = verify_draft_bullet(
            bad_text, fact_ids=[fid], entry_id="w1", snapshot=snapshot
        )
        assert res.accepted is False, f"Expected polarity rejection for: {bad_text}"
        assert "Qualifier polarity changed from cited vault facts." in res.violations

    # Neutral "improved" works cleanly for both decrease and increase facts
    dec_to_improved = verify_draft_bullet(
        "Improved API latency by 40%.",
        fact_ids=["f_dec"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert dec_to_improved.accepted is True
    assert dec_to_improved.claim_status == "VERIFIED"

    inc_to_improved = verify_draft_bullet(
        "Improved checkout throughput by 30%.",
        fact_ids=["f_inc"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert inc_to_improved.accepted is True
    assert inc_to_improved.claim_status == "VERIFIED"


def test_fix_round_1_placeholders_number_units_oauth_and_parent_implications():
    positive_placeholders = [
        "Saved [$X] annually",
        "Generated [$X million] in revenue",
        "Improved latency by [XX%]",
        "Cut p99 by [Xms]",
        "Served [Xk] users",
        "Migrated [#] services",
        "Onboarded [# users] monthly",
        "Reduced time by [TBD: latency]",
        "Delivered [placeholder] gain",
        "Achieved [X.Y%] uptime",
        "Handled [X,XXX] orders",
        "Cut cost by [~X%]",
        "Drove [% reduction] in errors",
        "Improved speed by [e.g., 20%]",
        "Processed [exact count] records",
        "Scaled across [X+] clusters",
        "Mentored [N+] engineers",
        "Delivered [?+] releases",
        "Built platform with [N+ years] uptime",
    ]
    for sample in positive_placeholders:
        assert has_unfilled_placeholder(sample) is True, f"Missed placeholder: {sample}"

    negative_non_placeholders = [
        "Indexed arr[i] efficiently",
        "Fetched items[0] in O(1)",
        "Published docs [v2] for partners",
        "Led team [remote] across timezones",
        "Cut latency by 40% across 12 services",
    ]
    for sample in negative_non_placeholders:
        assert has_unfilled_placeholder(sample) is False, f"False-flagged: {sample}"

    # NUMBER_RE currency and unit suffixes
    assert NUMBER_RE.findall(
        "Saved $100 at 500rps in 30sec using 400kb over 10min and 2hrs"
    ) == ["$100", "500rps", "30sec", "400kb", "10min", "2hrs"]

    snapshot = _make_snapshot(
        entries=[_make_entry("w1", "work", "Engineer", "Acme")],
        facts=[
            _make_fact("f_num", "Processed 100 orders at 500rps.", entry_id="w1"),
            _make_fact("f_oauth", "Implemented OAuth authentication flows.", entry_id="w1"),
            _make_fact("f_py", "Built Python 3 proxy over HTTP/2 cutting latency by 40%.", entry_id="w1"),
        ],
    )

    # "$100" != "100"
    currency_mismatch = verify_draft_bullet(
        "Saved $100 on order processing at 500rps.",
        fact_ids=["f_num"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert currency_mismatch.accepted is True
    assert currency_mismatch.claim_status == "UNVERIFIED_METRIC"

    # OAuth -> OAuth 2.0 passes cleanly without Rule D / Rule E contradiction
    oauth_res = verify_draft_bullet(
        "Implemented OAuth 2.0 authentication flows.",
        fact_ids=["f_oauth"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert oauth_res.accepted is True
    assert oauth_res.claim_status == "VERIFIED"
    assert oauth_res.unverified_tools == []

    # Shared versioned tech tokens (Python 3, HTTP/2) stay consistent
    py_http_res = verify_draft_bullet(
        "Engineered Python 3 service using HTTP/2 to cut latency by 40%.",
        fact_ids=["f_py"],
        entry_id="w1",
        snapshot=snapshot,
    )
    assert py_http_res.accepted is True
    assert py_http_res.claim_status == "VERIFIED"

    # One-way parent implications for Ruby on Rails -> Ruby and GitLab CI -> GitLab
    assert (
        detect_unverified_technologies(
            "Built backend services with Ruby on GitLab",
            ["Developed web app using Ruby on Rails and GitLab CI"],
        )
        == []
    )
    assert detect_unverified_technologies(
        "Built app with Ruby on Rails and GitLab CI",
        ["Wrote Ruby scripts hosted on GitLab"],
    ) == ["GitLab CI", "Ruby on Rails"]


