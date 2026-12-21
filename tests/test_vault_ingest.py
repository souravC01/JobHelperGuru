import io
import json
import zipfile
from types import SimpleNamespace

import docx
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
import pypdf
from pypdf.generic import DictionaryObject, NameObject, ArrayObject, FloatObject, TextStringObject
import pytest

from backend.services.ai_engine import AIEngine
from backend.services.document_parser import (
    BlockLink,
    BlockRef,
    MAX_EXTRACTED_CHARS,
    MAX_PDF_PAGES,
    extract_structured_blocks,
)
from backend.services.vault_ingest import (
    MAX_BATCH_BLOCKS,
    MAX_BATCH_CHARS,
    VaultIngestService,
    extract_contact_profile,
    partition_blocks,
    strip_contact_blocks,
)
from backend.storage import StorageService


def _add_hyperlink(paragraph, text: str, url: str, is_external: bool = True) -> None:
    part = paragraph.part
    r_id = part.relate_to(url, RT.HYPERLINK, is_external=is_external)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    new_run = OxmlElement("w:r")
    r_pr = OxmlElement("w:rPr")
    new_run.append(r_pr)
    t_elem = OxmlElement("w:t")
    t_elem.text = text
    new_run.append(t_elem)
    hyperlink.append(new_run)
    paragraph._p.append(hyperlink)


def _build_pdf_with_text_and_link(line_text: str, uri: str | None = None) -> bytes:
    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(width=612, height=792)

    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )

    escaped = line_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content_bytes = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
    stream = pypdf.generic.DecodedStreamObject()
    stream.set_data(content_bytes)
    stream_ref = writer._add_object(stream)
    page[NameObject("/Contents")] = stream_ref

    if uri:
        annot = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Link"),
                NameObject("/Rect"): ArrayObject(
                    [FloatObject(72), FloatObject(710), FloatObject(250), FloatObject(735)]
                ),
                NameObject("/A"): DictionaryObject(
                    {
                        NameObject("/S"): NameObject("/URI"),
                        NameObject("/URI"): TextStringObject(uri),
                    }
                ),
            }
        )
        annot_ref = writer._add_object(annot)
        page[NameObject("/Annots")] = ArrayObject([annot_ref])

    bio = io.BytesIO()
    writer.write(bio)
    return bio.getvalue()


def _create_user_and_repo(tmp_path):
    storage = StorageService(db_path=str(tmp_path / "vault_ingest.db"), force_sqlite=True)
    user = storage.create_user(
        email="alice@example.test",
        hashed_password="not-used-in-ingest-test",
        name="Alice Smith",
        email_verified=True,
    )
    return storage, storage.vault, user.id


def test_extract_structured_blocks_handles_docx_with_tables_and_hyperlinks():
    doc = docx.Document()
    doc.add_heading("Projects", level=1)
    bullet_p = doc.add_paragraph("Built distributed queue ")
    _add_hyperlink(bullet_p, "QueueRepo", "https://github.com/alice/queue-repo")
    _add_hyperlink(bullet_p, "BadLink", "javascript:alert(1)")

    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Skill"
    table.cell(0, 1).text = "Tooling"
    p_cell = table.cell(1, 0).paragraphs[0]
    p_cell.text = "Backend "
    _add_hyperlink(p_cell, "LiveDemo", "https://demo.alice.dev/app")
    table.cell(1, 1).text = "Python, FastAPI"

    tb_para = doc.add_paragraph()
    txbx_content = OxmlElement("w:txbxContent")
    tb_inner_p = OxmlElement("w:p")
    tb_run = OxmlElement("w:r")
    tb_text = OxmlElement("w:t")
    tb_text.text = "Sidebar Certification: AWS SAA"
    tb_run.append(tb_text)
    tb_inner_p.append(tb_run)
    txbx_content.append(tb_inner_p)
    tb_para._p.append(txbx_content)

    bio = io.BytesIO()
    doc.save(bio)

    blocks = extract_structured_blocks(bio.getvalue(), "resume.docx")
    assert [b.index for b in blocks] == list(range(len(blocks)))
    assert any(b.is_heading and "Projects" in b.text for b in blocks)
    assert any("QueueRepo" in b.text for b in blocks)
    assert any("Skill" in b.text and "Tooling" in b.text for b in blocks)
    assert any("Backend" in b.text and "Python, FastAPI" in b.text for b in blocks)
    assert any("Sidebar Certification: AWS SAA" in b.text for b in blocks)

    all_urls = [link.url for b in blocks for link in b.links]
    assert "https://github.com/alice/queue-repo" in all_urls
    assert "https://demo.alice.dev/app" in all_urls
    assert all(not url.lower().startswith("javascript:") for url in all_urls)


def test_extract_structured_blocks_handles_pdf_and_txt():
    pdf_bytes = _build_pdf_with_text_and_link(
        "Built Cloud Watcher project",
        uri="https://github.com/alice/cloud-watcher",
    )
    pdf_blocks = extract_structured_blocks(pdf_bytes, "resume.pdf")
    assert len(pdf_blocks) >= 1
    assert [b.index for b in pdf_blocks] == list(range(len(pdf_blocks)))
    assert any("Cloud Watcher" in b.text for b in pdf_blocks)
    assert any(
        link.url == "https://github.com/alice/cloud-watcher"
        for b in pdf_blocks
        for link in b.links
    )

    txt_bytes = b"# Experience\nSoftware Engineer at Acme Corp\n\nBuilt REST APIs in Python\n"
    txt_blocks = extract_structured_blocks(txt_bytes, "resume.md")
    assert [b.index for b in txt_blocks] == [0, 1, 2]
    assert txt_blocks[0].is_heading is True
    assert "Software Engineer at Acme Corp" in txt_blocks[1].text
    assert "Built REST APIs in Python" in txt_blocks[2].text

    rtf_bytes = br"{\rtf1\ansi\deff0 {\fonttbl{\f0 Arial;}} Experienced Engineer \par Python and SQL \par}"
    rtf_blocks = extract_structured_blocks(rtf_bytes, "resume.rtf")
    assert [b.index for b in rtf_blocks] == [0, 1]
    assert "Experienced Engineer" in rtf_blocks[0].text
    assert "Python and SQL" in rtf_blocks[1].text


def test_extract_structured_blocks_enforces_resource_limits():
    with pytest.raises(ValueError, match="characters"):
        extract_structured_blocks(b"a" * (MAX_EXTRACTED_CHARS + 1), "big.txt")

    writer = pypdf.PdfWriter()
    for _ in range(MAX_PDF_PAGES + 1):
        writer.add_blank_page(width=200, height=200)
    bio_pdf = io.BytesIO()
    writer.write(bio_pdf)
    with pytest.raises(ValueError, match="page count"):
        extract_structured_blocks(bio_pdf.getvalue(), "huge.pdf")

    bio_zip = io.BytesIO()
    with zipfile.ZipFile(bio_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"0" * (51 * 1024 * 1024))
    with pytest.raises(ValueError, match="50 MB"):
        extract_structured_blocks(bio_zip.getvalue(), "bomb.docx")


def test_contact_profile_extracted_locally_and_stripped_from_llm_payload(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        blocks = [
            BlockRef(index=0, text="Alice Smith"),
            BlockRef(
                index=1,
                text=(
                    "alice.smith@example.com | (415) 555-0199 | San Francisco, CA | "
                    "https://linkedin.com/in/alicesmith | https://github.com/alicesmith | "
                    "https://alice.dev"
                ),
            ),
            BlockRef(index=2, text="Experience", is_heading=True),
            BlockRef(index=3, text="Software Engineer | Acme Corp | 2023 - 2025"),
            BlockRef(
                index=4,
                text="Sent alert notifications to ops@example.com and called 415-555-0123",
            ),
        ]

        profile = extract_contact_profile(blocks)
        assert profile.full_name == "Alice Smith"
        assert profile.email == "alice.smith@example.com"
        assert "415" in profile.phone and "0199" in profile.phone
        assert profile.location == "San Francisco, CA"
        assert profile.linkedin_url == "https://linkedin.com/in/alicesmith"
        assert profile.github_url == "https://github.com/alicesmith"
        assert profile.portfolio_url == "https://alice.dev"

        stripped = strip_contact_blocks(blocks)
        joined = "\n".join(b.text for b in stripped)
        assert "alice.smith@example.com" not in joined
        assert "ops@example.com" not in joined
        assert "415-555-0123" not in joined
        assert "555-0199" not in joined
        assert "linkedin.com" not in joined
        assert "github.com" not in joined
        assert "Software Engineer | Acme Corp" in joined

        # Verify payload passed into AIEngine.extract_vault_facts also lacks PII
        source = repo.create_source(user_id, "resume.txt", total_batches=1)
        captured_payloads = []

        class StubAI:
            def extract_vault_facts(self, payload):
                captured_payloads.append(payload)
                return {"entries": [], "claims": []}

        service = VaultIngestService(repo)
        service.ingest_next_batch(user_id, source.id, blocks, StubAI())
        assert len(captured_payloads) == 1
        serialized = json.dumps(captured_payloads[0])
        assert "alice.smith@example.com" not in serialized
        assert "ops@example.com" not in serialized
        assert "555-0199" not in serialized
        assert "linkedin.com" not in serialized
        assert "github.com" not in serialized
    finally:
        storage.close()


def test_ingest_batch_verifies_quotes_supports_two_line_headers_and_rejects_hallucinations(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        blocks = [
            BlockRef(index=0, text="Experience", is_heading=True),
            BlockRef(index=1, text="Software Engineer"),
            BlockRef(index=2, text="Acme Corp | 2024 - 2025"),
            BlockRef(index=3, text="Automated 25 API tests in Java and reduced failures by 30%"),
            BlockRef(index=4, text="Projects", is_heading=True),
            BlockRef(
                index=5,
                text="CloudPulse - Distributed Metrics Collector",
                links=[BlockLink(text="CloudPulse", url="https://github.com/alice/cloudpulse")],
            ),
            BlockRef(index=6, text="Processed 10k events per second using Go and Kafka"),
        ]
        source = repo.create_source(user_id, "resume.docx")

        class StubAI:
            def extract_vault_facts(self, payload):
                return {
                    "entries": [
                        {
                            "kind": "work",
                            "title": "Software Engineer",
                            "organization": "Acme Corp",
                            "location": "",
                            "start_date": "2024",
                            "end_date": "2025",
                            "is_current": False,
                            "heading_block_indices": [1, 2],
                        },
                        {
                            "kind": "project",
                            "title": "CloudPulse",
                            "organization": "",
                            "location": "",
                            "start_date": "",
                            "end_date": "",
                            "is_current": False,
                            "heading_block_indices": [5],
                        },
                    ],
                    "claims": [
                        # Valid verbatim claim linked to 2-line work entry
                        {
                            "entry_ref_index": 0,
                            "kind": "bullet",
                            "value_text": "automated 25 API tests in Java",
                            "block_index": 3,
                            "quote_text": "Automated 25 API tests in Java and reduced failures by 30%",
                        },
                        # Valid project claim
                        {
                            "entry_ref_index": 1,
                            "kind": "metric",
                            "value_text": "10k events per second",
                            "block_index": 6,
                            "quote_text": "Processed 10k events per second using Go and Kafka",
                        },
                        # Hallucinated quote not present in block 3 -> omitted
                        {
                            "entry_ref_index": 0,
                            "kind": "bullet",
                            "value_text": "Led a team of 12 engineers",
                            "block_index": 3,
                            "quote_text": "Led a team of 12 engineers in production",
                        },
                        # LLM-invented URL in value_text -> omitted
                        {
                            "entry_ref_index": 1,
                            "kind": "bullet",
                            "value_text": "See demo at https://evil.com/fake",
                            "block_index": 6,
                            "quote_text": "Processed 10k events per second using Go and Kafka",
                        },
                        # Out-of-batch / unknown block_index -> omitted
                        {
                            "entry_ref_index": 0,
                            "kind": "skill",
                            "value_text": "Kubernetes",
                            "block_index": 99,
                            "quote_text": "Kubernetes",
                        },
                        # Value not in quote or block -> omitted
                        {
                            "entry_ref_index": 0,
                            "kind": "skill",
                            "value_text": "Rust",
                            "block_index": 3,
                            "quote_text": "Automated 25 API tests in Java",
                        },
                    ],
                }

        service = VaultIngestService(repo)
        result = service.ingest_next_batch(user_id, source.id, blocks, StubAI())

        assert result["import_status"] == "imported"
        assert result["completed_batches"] == 1
        assert result["total_batches"] == 1
        assert result["claims_imported"] == 2
        assert result["omitted_claims"] == 4

        view = repo.get_vault_view(user_id)
        entries_by_title = {e.entry.title: e for e in view.entries}
        assert "Software Engineer" in entries_by_title
        acme_group = entries_by_title["Software Engineer"]
        assert acme_group.entry.organization == "Acme Corp"
        assert len(acme_group.facts) == 1
        assert acme_group.facts[0].alternatives[0].value_text == "automated 25 API tests in Java"

        assert "CloudPulse" in entries_by_title
        project_group = entries_by_title["CloudPulse"]
        assert project_group.entry.project_url == "https://github.com/alice/cloudpulse"
        assert len(project_group.facts) == 1
    finally:
        storage.close()


def test_ingest_batch_provider_error_does_not_advance_completed_batches(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        blocks = [
            BlockRef(index=i, text=f"Experience line {i}: Built backend service component {i}")
            for i in range(MAX_BATCH_BLOCKS + 2)
        ]
        batches = partition_blocks(blocks)
        assert len(batches) == 2

        source = repo.create_source(user_id, "multi_batch.txt")
        service = VaultIngestService(repo)

        calls = {"count": 0}

        class FlakyAI:
            def extract_vault_facts(self, payload):
                calls["count"] += 1
                if calls["count"] == 1:
                    return {
                        "entries": [],
                        "claims": [
                            {
                                "entry_ref_index": None,
                                "kind": "bullet",
                                "value_text": "Built backend service component 0",
                                "block_index": 0,
                                "quote_text": "Experience line 0: Built backend service component 0",
                            }
                        ],
                    }
                if calls["count"] == 2:
                    raise RuntimeError("AI API Provider Failed (429 rate limit)")
                return {
                    "entries": [],
                    "claims": [
                        {
                            "entry_ref_index": None,
                            "kind": "bullet",
                            "value_text": f"Built backend service component {MAX_BATCH_BLOCKS}",
                            "block_index": MAX_BATCH_BLOCKS,
                            "quote_text": f"Experience line {MAX_BATCH_BLOCKS}: Built backend service component {MAX_BATCH_BLOCKS}",
                        }
                    ],
                }

        ai = FlakyAI()
        res1 = service.ingest_next_batch(user_id, source.id, blocks, ai)
        assert res1["import_status"] == "in_progress"
        assert res1["completed_batches"] == 1
        assert res1["total_batches"] == 2

        with pytest.raises(RuntimeError, match="429"):
            service.ingest_next_batch(user_id, source.id, blocks, ai)

        after_fail = repo.get_source(user_id, source.id)
        assert after_fail.completed_batches == 1
        assert after_fail.import_status == "failed"

        # Retry resumes cleanly at batch 2
        res2 = service.ingest_next_batch(user_id, source.id, blocks, ai)
        assert res2["import_status"] == "imported"
        assert res2["completed_batches"] == 2
        assert res2["total_batches"] == 2
        assert res2["claims_imported"] == 1

        # Already complete returns immediately without calling AI again
        res3 = service.ingest_next_batch(user_id, source.id, blocks, ai)
        assert res3["import_status"] == "imported"
        assert calls["count"] == 3
    finally:
        storage.close()


def test_partition_blocks_respects_max_chars():
    blocks = [BlockRef(index=i, text="x" * 1200) for i in range(5)]
    batches = partition_blocks(blocks)
    assert len(batches) == 3
    for batch in batches:
        assert len(batch) <= MAX_BATCH_BLOCKS
        assert sum(len(b.text) for b in batch) <= MAX_BATCH_CHARS


def test_ai_engine_extract_vault_facts_contract(monkeypatch):
    offline_engine = AIEngine(api_key=None)
    with pytest.raises(RuntimeError, match="AI provider API key is required for vault extraction."):
        offline_engine.extract_vault_facts({"blocks": []})

    online_engine = AIEngine(
        api_base_url="https://api.openai.com/v1",
        api_key="sk-test-vault",
        model_name="gpt-4o-mini",
    )
    recorded_kwargs = []
    closed = {"called": False}

    class FakeCompletions:
        def create(self, **kwargs):
            recorded_kwargs.append(kwargs)
            if len(recorded_kwargs) == 1 and "response_format" in kwargs:
                raise ValueError("Unsupported parameter: response_format")
            msg = SimpleNamespace(
                content='{"entries": [], "claims": []}',
                reasoning_content=None,
                model_extra={},
            )
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    class FakeClient:
        chat = SimpleNamespace(completions=FakeCompletions())

        def close(self):
            closed["called"] = True

    monkeypatch.setattr(online_engine, "_get_client", lambda: FakeClient())
    result = online_engine.extract_vault_facts(
        {"blocks": [{"index": 0, "text": "Python, Docker", "is_heading": False}]}
    )
    assert result == {"entries": [], "claims": []}
    assert closed["called"] is True
    assert recorded_kwargs[0]["temperature"] == 0.0
    assert recorded_kwargs[0]["max_tokens"] == 2000
    assert recorded_kwargs[0]["response_format"] == {"type": "json_object"}
    assert "response_format" not in recorded_kwargs[1]


def test_ingest_batch_existing_entry_id_case_sensitivity_and_single_line_header(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        other_user = storage.create_user(
            email="bob@example.test",
            hashed_password="not-used-in-ingest-test",
            name="Bob Jones",
            email_verified=True,
        )
        from backend.models_vault import VaultEntryCreate

        foreign_entry = repo.create_entry(
            other_user.id,
            VaultEntryCreate(kind="work", title="Staff Engineer", organization="OtherCo"),
        )
        blocks = [
            BlockRef(
                index=0,
                text="Backend Engineer | BetaCorp | 2022 - 2024",
                links=[BlockLink(text="BetaCorp", url="https://betacorp.example")],
            ),
            BlockRef(index=1, text="Reduced API latency by 40% using Redis"),
            BlockRef(index=2, text="Migrated billing pipeline to PostgreSQL"),
        ]
        source = repo.create_source(user_id, "single_line.txt")
        service = VaultIngestService(repo)

        class BatchAI:
            def extract_vault_facts(self, payload):
                return {
                    "entries": [
                        {
                            "kind": "work",
                            "title": "Backend Engineer",
                            "organization": "BetaCorp",
                            "start_date": "2022",
                            "end_date": "2024",
                            "is_current": False,
                            "heading_block_indices": [0],
                        }
                    ],
                    "claims": [
                        # Valid single-line header claim
                        {
                            "entry_ref_index": 0,
                            "kind": "metric",
                            "value_text": "reduced api latency by 40%",
                            "block_index": 1,
                            "quote_text": "Reduced API latency by 40% using Redis",
                        },
                        # Wrong case in quote_text -> rejected (verbatim check)
                        {
                            "entry_ref_index": 0,
                            "kind": "bullet",
                            "value_text": "migrated billing pipeline",
                            "block_index": 2,
                            "quote_text": "migrated billing pipeline to postgresql",
                        },
                        # Foreign user's existing_entry_id -> rejected
                        {
                            "entry_ref_index": None,
                            "existing_entry_id": foreign_entry.id,
                            "kind": "bullet",
                            "value_text": "Migrated billing pipeline to PostgreSQL",
                            "block_index": 2,
                            "quote_text": "Migrated billing pipeline to PostgreSQL",
                        },
                    ],
                }

        res1 = service.ingest_next_batch(user_id, source.id, blocks, BatchAI())
        assert res1["entries_created"] == 1
        assert res1["claims_imported"] == 1
        assert res1["omitted_claims"] == 2

        entry = repo.list_entries(user_id)[0]
        # Non-project entry must NOT attach project_url
        assert entry.project_url == ""

        # Verify valid existing_entry_id links a claim from a second source batch
        source2 = repo.create_source(user_id, "followup.txt")
        blocks2 = [BlockRef(index=0, text="Built distributed cache with Redis Cluster")]

        class FollowupAI:
            def extract_vault_facts(self, payload):
                assert any(e["id"] == entry.id for e in payload["existing_entries"])
                return {
                    "entries": [],
                    "claims": [
                        {
                            "entry_ref_index": None,
                            "existing_entry_id": entry.id,
                            "kind": "bullet",
                            "value_text": "Built distributed cache with Redis Cluster",
                            "block_index": 0,
                            "quote_text": "Built distributed cache with Redis Cluster",
                        }
                    ],
                }

        res2 = service.ingest_next_batch(user_id, source2.id, blocks2, FollowupAI())
        assert res2["claims_imported"] == 1
        view = repo.get_vault_view(user_id)
        assert len(view.entries[0].facts) == 2
    finally:
        storage.close()
