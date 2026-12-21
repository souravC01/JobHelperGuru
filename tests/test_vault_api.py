import io

import docx
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from backend import main
from backend.models import ProviderProfileCreate, SettingsUpdate
from backend.services.rate_limiter import RateLimiter


def _add_hyperlink(paragraph, text: str, url: str) -> None:
    part = paragraph.part
    r_id = part.relate_to(url, RT.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    run = OxmlElement("w:r")
    t_elem = OxmlElement("w:t")
    t_elem.text = text
    run.append(t_elem)
    hyperlink.append(run)
    paragraph._p.append(hyperlink)


def _build_resume_one_docx() -> bytes:
    doc = docx.Document()
    doc.add_paragraph("Alice Smith")
    doc.add_paragraph(
        "alice@example.test | 555-234-5678 | Seattle, WA | "
        "https://linkedin.com/in/alicesmith | https://github.com/alicesmith"
    )
    doc.add_paragraph("EXPERIENCE")
    doc.add_paragraph("Backend Engineer | Acme Corp | 2022 - 2024")
    doc.add_paragraph("Reduced checkout latency by 35% using Redis caching.")
    doc.add_paragraph("Built async worker queues in Python and PostgreSQL.")
    doc.add_paragraph("PROJECTS")
    proj_para = doc.add_paragraph("FlowEngine | 2024 | ")
    _add_hyperlink(proj_para, "FlowEngine Demo", "https://flowengine.example.dev")
    doc.add_paragraph("Implemented DAG scheduling engine with FastAPI.")
    doc.add_paragraph("SKILLS")
    doc.add_paragraph("Python, PostgreSQL, Redis, Docker")
    doc.add_paragraph("Extra line 1 for multi-batch verification")
    doc.add_paragraph("Extra line 2 for multi-batch verification")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _build_resume_two_txt() -> bytes:
    return (
        "Alice Smith\n"
        "second@example.test | 555-999-0000 | Austin, TX | https://alice.example.io\n"
        "EXPERIENCE\n"
        "Backend Engineer | Acme Incorporated | 2022 - 2024\n"
        "Reduced checkout latency by 42% using Redis caching.\n"
        "Mentored 3 junior engineers on API reliability.\n"
    ).encode("utf-8")


class _StubVaultAI:
    def __init__(self):
        self.api_key = "test-byok-key"
        self.model_name = "stub-vault-model"
        self.ingest_payloads = []
        self.assistant_payloads = []
        self._fail_next = False

    def extract_vault_facts(self, payload):
        self.ingest_payloads.append(payload)
        if self._fail_next:
            self._fail_next = False
            raise RuntimeError("Simulated upstream LLM error")

        blocks = payload["blocks"]
        entries = []
        claims = []
        block_map = {b["index"]: b["text"] for b in blocks}

        for b in blocks:
            text = b["text"]
            idx = b["index"]
            if "Backend Engineer | Acme Corp" in text:
                entries.append({
                    "kind": "work",
                    "title": "Backend Engineer",
                    "organization": "Acme Corp",
                    "start_date": "2022",
                    "end_date": "2024",
                    "heading_block_indices": [idx],
                })
                acme_ref = len(entries) - 1
                for cb in blocks:
                    if "Reduced checkout latency by 35%" in cb["text"]:
                        claims.append({
                            "entry_ref_index": acme_ref,
                            "kind": "bullet",
                            "value_text": cb["text"],
                            "block_index": cb["index"],
                            "quote_text": cb["text"],
                        })
                    elif "Built async worker queues" in cb["text"]:
                        claims.append({
                            "entry_ref_index": acme_ref,
                            "kind": "bullet",
                            "value_text": cb["text"],
                            "block_index": cb["index"],
                            "quote_text": cb["text"],
                        })
            elif "FlowEngine | 2024" in text:
                entries.append({
                    "kind": "project",
                    "title": "FlowEngine",
                    "start_date": "2024",
                    "heading_block_indices": [idx],
                })
                proj_ref = len(entries) - 1
                for cb in blocks:
                    if "Implemented DAG scheduling" in cb["text"]:
                        claims.append({
                            "entry_ref_index": proj_ref,
                            "kind": "bullet",
                            "value_text": cb["text"],
                            "block_index": cb["index"],
                            "quote_text": cb["text"],
                        })
            elif "Backend Engineer | Acme Incorporated" in text:
                entries.append({
                    "kind": "work",
                    "title": "Backend Engineer",
                    "organization": "Acme Incorporated",
                    "start_date": "2022",
                    "end_date": "2024",
                    "heading_block_indices": [idx],
                })
                acme2_ref = len(entries) - 1
                for cb in blocks:
                    if "Reduced checkout latency by 42%" in cb["text"]:
                        claims.append({
                            "entry_ref_index": acme2_ref,
                            "kind": "bullet",
                            "value_text": cb["text"],
                            "block_index": cb["index"],
                            "quote_text": cb["text"],
                        })
                    elif "Mentored 3 junior engineers" in cb["text"]:
                        claims.append({
                            "entry_ref_index": acme2_ref,
                            "kind": "bullet",
                            "value_text": cb["text"],
                            "block_index": cb["index"],
                            "quote_text": cb["text"],
                        })

        if any("Python, PostgreSQL, Redis, Docker" in t for t in block_map.values()):
            for b in blocks:
                if "Python, PostgreSQL, Redis, Docker" in b["text"]:
                    claims.append({
                        "entry_ref_index": None,
                        "kind": "skill",
                        "value_text": "PostgreSQL",
                        "block_index": b["index"],
                        "quote_text": "Python, PostgreSQL, Redis, Docker",
                    })

        return {"entries": entries, "claims": claims}

    def run_vault_assistant(self, payload):
        self.assistant_payloads.append(payload)
        if self._fail_next:
            self._fail_next = False
            raise RuntimeError("Simulated assistant failure")
        return {
            "reply": "Added Go skill and ignored unsupported hallucination.",
            "needs_clarification": False,
            "mutations": [
                {
                    "action": "add_fact",
                    "entry_id": None,
                    "kind": "skill",
                    "value_text": "Go",
                    "user_quote": "add Go",
                },
                {
                    "action": "add_fact",
                    "entry_id": None,
                    "kind": "skill",
                    "value_text": "Kubernetes",
                    "user_quote": "I definitely master Kubernetes",
                },
            ],
        }


def test_full_two_resume_vault_lifecycle(two_users, monkeypatch):
    client, alpha, _ = two_users
    stub_ai = _StubVaultAI()
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)

    # 1. Upload Resume 1 (.docx with contact header and project hyperlink)
    docx_bytes = _build_resume_one_docx()
    upload1 = client.post(
        "/api/vault/sources",
        headers=alpha,
        files={
            "file": (
                "resume_one.docx",
                io.BytesIO(docx_bytes),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
        data={"name": "Primary Resume"},
    )
    assert upload1.status_code == 200, upload1.text
    body1 = upload1.json()
    source1_id = body1["source"]["id"]
    assert body1["source"]["name"] == "Primary Resume"
    assert body1["source"]["import_status"] == "pending"
    assert body1["source"]["completed_batches"] == 0
    assert body1["source"]["total_batches"] == 2
    assert body1["contact_profile"]["full_name"] == "Alice Smith"
    assert body1["contact_profile"]["email"] == "alice@example.test"
    assert body1["contact_profile"]["phone"] == "555-234-5678"
    assert body1["contact_profile"]["location"] == "Seattle, WA"
    assert "linkedin.com/in/alicesmith" in body1["contact_profile"]["linkedin_url"]
    assert "github.com/alicesmith" in body1["contact_profile"]["github_url"]
    assert body1["contact_profile"]["portfolio_url"] == ""
    assert len(stub_ai.ingest_payloads) == 0

    # List sources
    sources_list = client.get("/api/vault/sources", headers=alpha)
    assert sources_list.status_code == 200
    assert len(sources_list.json()) == 1

    # Import batch 1 only (run_all=False)
    imp1_step = client.post(
        f"/api/vault/sources/{source1_id}/import?run_all=false",
        headers=alpha,
    )
    assert imp1_step.status_code == 200, imp1_step.text
    step_json = imp1_step.json()
    assert step_json["source"]["import_status"] == "in_progress"
    assert step_json["source"]["completed_batches"] == 1
    assert step_json["source"]["total_batches"] == 2

    # Verify PII stripped from LLM payload
    payload_str = str(stub_ai.ingest_payloads[0])
    assert "alice@example.test" not in payload_str
    assert "555-234-5678" not in payload_str
    assert "linkedin.com/in/alicesmith" not in payload_str

    # Import remaining batch (run_all=True)
    imp1_done = client.post(
        f"/api/vault/sources/{source1_id}/import?run_all=true",
        headers=alpha,
    )
    assert imp1_done.status_code == 200, imp1_done.text
    done1 = imp1_done.json()
    assert done1["source"]["import_status"] == "imported"
    assert done1["source"]["completed_batches"] == 2
    vault1 = done1["vault"]
    empty_approved_hash = client.get("/api/vault", headers=alpha).json()["vault_hash"]
    assert vault1["vault_hash"] == empty_approved_hash
    assert vault1["approved_count"] == 0
    assert vault1["pending_count"] >= 4
    project_group = next(g for g in vault1["entries"] if g["entry"]["kind"] == "project")
    assert project_group["entry"]["project_url"] == "https://flowengine.example.dev"

    # 2. Upload Resume 2 (.txt with blank portfolio_url fill + non-blank preservation)
    txt_bytes = _build_resume_two_txt()
    upload2 = client.post(
        "/api/vault/sources",
        headers=alpha,
        files={"file": ("resume_two.txt", io.BytesIO(txt_bytes), "text/plain")},
    )
    assert upload2.status_code == 200, upload2.text
    body2 = upload2.json()
    source2_id = body2["source"]["id"]
    # Existing non-blank fields preserved; previously blank portfolio_url filled
    assert body2["contact_profile"]["email"] == "alice@example.test"
    assert body2["contact_profile"]["phone"] == "555-234-5678"
    assert body2["contact_profile"]["location"] == "Seattle, WA"
    assert body2["contact_profile"]["portfolio_url"] == "https://alice.example.io"

    # Import Resume 2
    imp2 = client.post(
        f"/api/vault/sources/{source2_id}/import?run_all=true",
        headers=alpha,
    )
    assert imp2.status_code == 200, imp2.text
    vault2 = imp2.json()["vault"]
    assert len(vault2["merge_suggestions"]) >= 1

    # Merge Acme Incorporated into Acme Corp to trigger the latency conflict
    work_groups = [g for g in vault2["entries"] if g["entry"]["kind"] == "work"]
    assert len(work_groups) == 2
    acme1_id = next(g["entry"]["id"] for g in work_groups if g["entry"]["organization"] == "Acme Corp")
    acme2_id = next(g["entry"]["id"] for g in work_groups if g["entry"]["organization"] == "Acme Incorporated")

    merge_resp = client.post(
        f"/api/vault/entries/{acme2_id}/merge",
        headers=alpha,
        json={"target_entry_id": acme1_id},
    )
    assert merge_resp.status_code == 200, merge_resp.text
    merged_vault = merge_resp.json()["vault"]
    assert merged_vault["conflicted_count"] == 1
    assert len(merged_vault["merge_suggestions"]) == 0

    # Batch approve approves ONLY consistent pending facts
    approve_resp = client.post("/api/vault/approve-batch", headers=alpha)
    assert approve_resp.status_code == 200, approve_resp.text
    approve_data = approve_resp.json()
    assert approve_data["approved_count"] >= 4
    after_batch_vault = approve_data["vault"]
    assert after_batch_vault["pending_count"] == 0
    assert after_batch_vault["conflicted_count"] == 1
    assert after_batch_vault["vault_hash"] != empty_approved_hash

    # Locate conflicted fact and exercise decision endpoints
    acme_facts = next(g["facts"] for g in after_batch_vault["entries"] if g["entry"]["id"] == acme1_id)
    conflicted = next(f for f in acme_facts if f["status"] == "conflicted")
    assert len(conflicted["alternatives"]) == 2
    alt_id = conflicted["alternatives"][1]["id"]

    # Approving conflicted fact without resolve -> 400
    bad_approve = client.put(
        f"/api/vault/facts/{conflicted['id']}/decision",
        headers=alpha,
        json={"action": "approve"},
    )
    assert bad_approve.status_code == 400

    # Resolving with invalid alternative_id -> 400
    bad_alt = client.put(
        f"/api/vault/facts/{conflicted['id']}/decision",
        headers=alpha,
        json={"action": "resolve", "alternative_id": "nonexistent-alt"},
    )
    assert bad_alt.status_code == 400

    # Valid resolve -> 200
    resolved = client.put(
        f"/api/vault/facts/{conflicted['id']}/decision",
        headers=alpha,
        json={"action": "resolve", "alternative_id": alt_id},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["fact"]["status"] == "approved"
    assert resolved.json()["fact"]["chosen_alternative_id"] == alt_id
    resolved_hash = resolved.json()["vault_hash"]
    assert resolved_hash != after_batch_vault["vault_hash"]

    # Exclude -> restore -> resolve
    excluded = client.put(
        f"/api/vault/facts/{conflicted['id']}/decision",
        headers=alpha,
        json={"action": "exclude", "exclusion_note": "Verify exact metric"},
    )
    assert excluded.status_code == 200
    assert excluded.json()["fact"]["status"] == "excluded"
    assert excluded.json()["vault_hash"] != resolved_hash

    restored = client.put(
        f"/api/vault/facts/{conflicted['id']}/decision",
        headers=alpha,
        json={"action": "restore"},
    )
    assert restored.status_code == 200
    assert restored.json()["fact"]["status"] == "pending"

    # Manual Entry CRUD
    created_entry = client.post(
        "/api/vault/entries",
        headers=alpha,
        json={"kind": "certification", "title": "AWS SAA", "organization": "Amazon"},
    )
    assert created_entry.status_code == 200, created_entry.text
    cert_id = created_entry.json()["id"]

    patched_entry = client.patch(
        f"/api/vault/entries/{cert_id}",
        headers=alpha,
        json={"title": "AWS Solutions Architect Associate"},
    )
    assert patched_entry.status_code == 200
    assert patched_entry.json()["title"] == "AWS Solutions Architect Associate"

    deleted_entry = client.delete(f"/api/vault/entries/{cert_id}", headers=alpha)
    assert deleted_entry.status_code == 200

    # Manual Fact CRUD & dedup collision
    created_fact = client.post(
        "/api/vault/facts",
        headers=alpha,
        json={"entry_id": acme1_id, "kind": "tool", "value_text": "Terraform"},
    )
    assert created_fact.status_code == 200, created_fact.text
    tool_id = created_fact.json()["id"]

    dup_fact = client.post(
        "/api/vault/facts",
        headers=alpha,
        json={"entry_id": acme1_id, "kind": "tool", "value_text": "terraform"},
    )
    assert dup_fact.status_code == 400

    other_fact = client.post(
        "/api/vault/facts",
        headers=alpha,
        json={"entry_id": acme1_id, "kind": "tool", "value_text": "Docker"},
    )
    assert other_fact.status_code == 200
    collide_patch = client.patch(
        f"/api/vault/facts/{other_fact.json()['id']}",
        headers=alpha,
        json={"value_text": "Terraform"},
    )
    assert collide_patch.status_code == 400

    good_patch = client.patch(
        f"/api/vault/facts/{tool_id}",
        headers=alpha,
        json={"value_text": "OpenTofu"},
    )
    assert good_patch.status_code == 200
    patch_body = good_patch.json()
    chosen_alt = next(
        a for a in patch_body["alternatives"] if a["id"] == patch_body["chosen_alternative_id"]
    )
    assert chosen_alt["value_text"] == "OpenTofu"

    del_fact = client.delete(f"/api/vault/facts/{tool_id}", headers=alpha)
    assert del_fact.status_code == 200

    # Contact update
    contact_upd = client.put(
        "/api/vault/contact",
        headers=alpha,
        json={
            "full_name": "Alice Smith",
            "email": "alice@example.test",
            "work_authorization": "US Citizen",
            "portfolio_url": "https://alice.example.io",
        },
    )
    assert contact_upd.status_code == 200
    assert contact_upd.json()["work_authorization"] == "US Citizen"

    for bad_url in ("javascript:alert(1)", "file:///etc/passwd", "ftp://example.com/a", "//evil.example"):
        bad_contact = client.put(
            "/api/vault/contact",
            headers=alpha,
            json={"portfolio_url": bad_url},
        )
        assert bad_contact.status_code == 400, f"Expected 400 for contact URL {bad_url}"

        bad_entry = client.post(
            "/api/vault/entries",
            headers=alpha,
            json={"kind": "project", "title": "Bad URL Project", "project_url": bad_url},
        )
        assert bad_entry.status_code == 400, f"Expected 400 for entry URL {bad_url}"

    good_proj = client.post(
        "/api/vault/entries",
        headers=alpha,
        json={"kind": "project", "title": "Good Project", "project_url": "https://good.example.dev"},
    )
    assert good_proj.status_code == 200
    bad_patch_entry = client.patch(
        f"/api/vault/entries/{good_proj.json()['id']}",
        headers=alpha,
        json={"project_url": "file:///etc/passwd"},
    )
    assert bad_patch_entry.status_code == 400
    assert client.delete(f"/api/vault/entries/{good_proj.json()['id']}", headers=alpha).status_code == 200

    # Assistant endpoint applies grounded mutation, rejects ungrounded one, strips PII
    asst = client.post(
        "/api/vault/assistant",
        headers=alpha,
        json={"message": "Please add Go to my standalone skills.", "history": []},
    )
    assert asst.status_code == 200, asst.text
    asst_data = asst.json()
    assert len(asst_data["applied_changes"]) == 1
    assert asst_data["rejected_count"] == 1
    assert asst_data["needs_clarification"] is False
    assert "contact_profile" not in stub_ai.assistant_payloads[0]["vault"]
    assert "alice@example.test" not in str(stub_ai.assistant_payloads[0]["vault"])

    # Delete source 1 cleans up underlying object storage blob & attachment, keeps facts
    att_id = body1["source"]["attachment_id"]
    alpha_user_id = main.storage.get_user_by_email("alpha@example.test")["id"]
    att = main.storage.get_attachment(att_id, user_id=alpha_user_id)
    assert att is not None
    obj_key = att.object_key
    assert main.object_storage.get_file(obj_key) is not None

    del_src = client.delete(f"/api/vault/sources/{source1_id}", headers=alpha)
    assert del_src.status_code == 200
    assert main.object_storage.get_file(obj_key) is None
    assert main.storage.get_attachment(att_id, user_id=alpha_user_id) is None
    assert client.delete(f"/api/vault/sources/{source1_id}", headers=alpha).status_code == 404
    remaining_sources = client.get("/api/vault/sources", headers=alpha).json()
    assert [s["id"] for s in remaining_sources] == [source2_id]
    final_vault = client.get("/api/vault", headers=alpha).json()
    standalone_skill_values = [
        alt["value_text"]
        for f in final_vault["standalone_facts"]
        if f["kind"] == "skill"
        for alt in f["alternatives"]
    ]
    assert "PostgreSQL" in standalone_skill_values


def test_vault_auth_and_multi_tenant_isolation(two_users, monkeypatch):
    client, alpha, beta = two_users
    stub_ai = _StubVaultAI()
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)

    # Unauthenticated requests -> 401 across all endpoints
    unauth_calls = [
        ("GET", "/api/vault", None),
        ("GET", "/api/vault/sources", None),
        ("PUT", "/api/vault/contact", {"full_name": "Nope"}),
        ("POST", "/api/vault/approve-batch", None),
        ("PUT", "/api/vault/facts/fake/decision", {"action": "approve"}),
        ("POST", "/api/vault/entries", {"kind": "work", "title": "Eng"}),
        ("PATCH", "/api/vault/entries/fake", {"title": "Eng"}),
        ("DELETE", "/api/vault/entries/fake", None),
        ("POST", "/api/vault/entries/fake/merge", {"target_entry_id": "other"}),
        ("POST", "/api/vault/facts", {"kind": "skill", "value_text": "Python"}),
        ("PATCH", "/api/vault/facts/fake", {"value_text": "Go"}),
        ("DELETE", "/api/vault/facts/fake", None),
        ("POST", "/api/vault/sources/fake/import", None),
        ("DELETE", "/api/vault/sources/fake", None),
        ("POST", "/api/vault/assistant", {"message": "hello"}),
    ]
    for method, url, payload in unauth_calls:
        resp = client.request(method, url, json=payload)
        assert resp.status_code == 401, f"{method} {url} returned {resp.status_code}"

    unauth_upload = client.post(
        "/api/vault/sources",
        files={"file": ("a.txt", io.BytesIO(b"hello world"), "text/plain")},
    )
    assert unauth_upload.status_code == 401

    # Alpha creates data
    src_resp = client.post(
        "/api/vault/sources",
        headers=alpha,
        files={"file": ("alpha.txt", io.BytesIO(_build_resume_two_txt()), "text/plain")},
    )
    assert src_resp.status_code == 200
    alpha_source_id = src_resp.json()["source"]["id"]

    alpha_entry = client.post(
        "/api/vault/entries",
        headers=alpha,
        json={"kind": "work", "title": "Staff Eng", "organization": "Alpha Inc"},
    ).json()
    alpha_fact = client.post(
        "/api/vault/facts",
        headers=alpha,
        json={"entry_id": alpha_entry["id"], "kind": "skill", "value_text": "Rust"},
    ).json()

    beta_entry = client.post(
        "/api/vault/entries",
        headers=beta,
        json={"kind": "work", "title": "Dev", "organization": "Beta Inc"},
    ).json()

    # Beta sees none of Alpha's data
    beta_vault = client.get("/api/vault", headers=beta).json()
    assert beta_vault["sources"] == []
    assert [g["entry"]["id"] for g in beta_vault["entries"]] == [beta_entry["id"]]
    assert beta_vault["contact_profile"]["email"] == ""

    # Foreign ID operations all return 404
    assert client.post(f"/api/vault/sources/{alpha_source_id}/import", headers=beta).status_code == 404
    assert client.delete(f"/api/vault/sources/{alpha_source_id}", headers=beta).status_code == 404
    assert client.put(
        f"/api/vault/facts/{alpha_fact['id']}/decision",
        headers=beta,
        json={"action": "exclude"},
    ).status_code == 404
    assert client.patch(
        f"/api/vault/entries/{alpha_entry['id']}",
        headers=beta,
        json={"title": "Hacked"},
    ).status_code == 404
    assert client.delete(f"/api/vault/entries/{alpha_entry['id']}", headers=beta).status_code == 404
    assert client.post(
        f"/api/vault/entries/{alpha_entry['id']}/merge",
        headers=beta,
        json={"target_entry_id": beta_entry["id"]},
    ).status_code == 404
    assert client.post(
        f"/api/vault/entries/{beta_entry['id']}/merge",
        headers=beta,
        json={"target_entry_id": alpha_entry["id"]},
    ).status_code == 404
    assert client.post(
        "/api/vault/facts",
        headers=beta,
        json={"entry_id": alpha_entry["id"], "kind": "skill", "value_text": "Injected"},
    ).status_code == 404
    assert client.patch(
        f"/api/vault/facts/{alpha_fact['id']}",
        headers=beta,
        json={"value_text": "Hacked"},
    ).status_code == 404
    assert client.delete(f"/api/vault/facts/{alpha_fact['id']}", headers=beta).status_code == 404

    # Alpha's data remains untouched
    alpha_vault = client.get("/api/vault", headers=alpha).json()
    assert len(alpha_vault["sources"]) == 1
    assert alpha_vault["entries"][0]["entry"]["title"] == "Staff Eng"
    assert alpha_vault["entries"][0]["facts"][0]["alternatives"][0]["value_text"] == "Rust"


def test_vault_byok_required_guard_and_rate_limit_and_error_handling(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")

    # Upload works offline without an AI key
    up = client.post(
        "/api/vault/sources",
        headers=alpha,
        files={"file": ("offline.txt", io.BytesIO(_build_resume_two_txt()), "text/plain")},
    )
    assert up.status_code == 200
    source_id = up.json()["source"]["id"]

    # No key configured -> 409 ai_provider_required
    imp_no_key = client.post(f"/api/vault/sources/{source_id}/import", headers=alpha)
    assert imp_no_key.status_code == 409
    assert imp_no_key.json()["detail"]["error_type"] == "ai_provider_required"

    asst_no_key = client.post("/api/vault/assistant", headers=alpha, json={"message": "Add Rust"})
    assert asst_no_key.status_code == 409
    assert asst_no_key.json()["detail"]["error_type"] == "ai_provider_required"

    # Key configured but offline mode enabled -> still 409
    profile = main.storage.create_provider_profile(
        alpha_user["id"],
        ProviderProfileCreate(
            name="Test Key",
            api_base_url="https://api.openai.com/v1",
            api_key="sk-test-1234567890",
            model_name="gpt-4o-mini",
        ),
    )
    main.storage.activate_provider_profile(profile.id, user_id=alpha_user["id"])
    main.storage.update_settings(SettingsUpdate(use_offline_mode=True), user_id=alpha_user["id"])

    imp_offline = client.post(f"/api/vault/sources/{source_id}/import", headers=alpha)
    assert imp_offline.status_code == 409
    assert imp_offline.json()["detail"]["error_type"] == "ai_provider_required"

    # Simulated AI error marks source failed and returns 502
    stub_ai = _StubVaultAI()
    stub_ai._fail_next = True
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)
    fail_imp = client.post(f"/api/vault/sources/{source_id}/import", headers=alpha)
    assert fail_imp.status_code == 502
    assert fail_imp.json()["detail"]["error_type"] == "ai_api_error"
    failed_src = client.get("/api/vault/sources", headers=alpha).json()[0]
    assert failed_src["import_status"] == "failed"

    # Assistant failure -> 502
    stub_ai._fail_next = True
    fail_asst = client.post("/api/vault/assistant", headers=alpha, json={"message": "Add Rust"})
    assert fail_asst.status_code == 502
    assert fail_asst.json()["detail"]["error_type"] == "ai_api_error"

    # Rate limit exhausted -> 429 with Retry-After on both LLM endpoints
    limiter = RateLimiter(main.storage)
    for _ in range(30):
        limiter.check("user_ai_ops", alpha_user["id"], limit=30, window_seconds=60)

    rl_imp = client.post(f"/api/vault/sources/{source_id}/import", headers=alpha)
    assert rl_imp.status_code == 429
    assert "retry-after" in {k.lower() for k in rl_imp.headers.keys()}

    rl_asst = client.post("/api/vault/assistant", headers=alpha, json={"message": "Add Rust"})
    assert rl_asst.status_code == 429
    assert "retry-after" in {k.lower() for k in rl_asst.headers.keys()}


def test_vault_upload_validation_quota_and_rollback(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")

    # Unsupported extensions (.exe, .doc) -> 400
    for bad_name in ("malware.exe", "legacy.doc"):
        resp = client.post(
            "/api/vault/sources",
            headers=alpha,
            files={"file": (bad_name, io.BytesIO(b"hello world"), "application/octet-stream")},
        )
        assert resp.status_code == 400, f"Expected 400 for {bad_name}, got {resp.status_code}"

    # Oversized single file (>10 MiB, under 12 MiB multipart cap) -> 413
    oversized = b"a" * (10 * 1024 * 1024 + 10)
    resp_big = client.post(
        "/api/vault/sources",
        headers=alpha,
        files={"file": ("huge.txt", io.BytesIO(oversized), "text/plain")},
    )
    assert resp_big.status_code == 413

    # Storage quota exceeded (50 MiB total across user attachments) -> 422, no contact mutation
    main.storage.create_attachment(
        user_id=alpha_user["id"],
        storage_backend="local",
        object_key="resumes/existing/big.pdf",
        original_filename="big.pdf",
        content_type="application/pdf",
        size_bytes=50 * 1024 * 1024,
    )
    resp_quota = client.post(
        "/api/vault/sources",
        headers=alpha,
        files={"file": ("over_quota.txt", io.BytesIO(_build_resume_two_txt()), "text/plain")},
    )
    assert resp_quota.status_code == 422
    assert client.get("/api/vault", headers=alpha).json()["contact_profile"]["full_name"] == ""

    # Clean quota and simulate object storage failure on upload -> 503, quota released
    with main.storage._get_cursor() as cursor:
        cursor.execute(
            main.storage._format_sql("DELETE FROM attachments WHERE user_id = ?"),
            (alpha_user["id"],),
        )

    def _boom_upload(*args, **kwargs):
        raise RuntimeError("R2 unavailable")

    with monkeypatch.context() as m:
        m.setattr(main.object_storage, "upload_file", _boom_upload)
        resp_fail = client.post(
            "/api/vault/sources",
            headers=alpha,
            files={"file": ("fail.txt", io.BytesIO(_build_resume_two_txt()), "text/plain")},
        )
    assert resp_fail.status_code == 503
    assert main.storage.get_user_upload_bytes(alpha_user["id"]) == 0
    assert client.get("/api/vault", headers=alpha).json()["contact_profile"]["full_name"] == ""

    # Upload a source normally, and simulate object storage delete failure -> 503
    ok_up = client.post(
        "/api/vault/sources",
        headers=alpha,
        files={"file": ("keep.txt", io.BytesIO(_build_resume_two_txt()), "text/plain")},
    )
    assert ok_up.status_code == 200
    keep_id = ok_up.json()["source"]["id"]

    monkeypatch.setattr(main.object_storage, "delete_file", lambda *args, **kwargs: False)
    del_fail = client.delete(f"/api/vault/sources/{keep_id}", headers=alpha)
    assert del_fail.status_code == 503
    assert len(client.get("/api/vault/sources", headers=alpha).json()) == 1


def test_vault_run_all_multi_batch_aggregation_rate_limit_and_cap(two_users, monkeypatch):
    client, alpha, _ = two_users
    alpha_user = main.storage.get_user_by_email("alpha@example.test")

    class _MultiBatchStubAI:
        api_key = "test-byok-key"
        model_name = "stub-multibatch-model"

        def __init__(self):
            self.calls = 0

        def extract_vault_facts(self, payload):
            self.calls += 1
            blocks = payload["blocks"]
            entries = []
            claims = []
            for b in blocks:
                if b["text"].startswith("Engineer "):
                    entries.append({
                        "kind": "work",
                        "title": b["text"],
                        "organization": "MultiCo",
                        "heading_block_indices": [b["index"]],
                    })
                    ref_idx = len(entries) - 1
                    claims.append({
                        "entry_ref_index": ref_idx,
                        "kind": "bullet",
                        "value_text": f"Delivered milestone {b['index']} at MultiCo",
                        "block_index": b["index"],
                        "quote_text": b["text"],
                    })
                elif b["text"].startswith("Delivered "):
                    claims.append({
                        "entry_ref_index": None,
                        "kind": "skill",
                        "value_text": b["text"],
                        "block_index": b["index"],
                        "quote_text": b["text"],
                    })
                else:
                    # Hallucinated claim to exercise omitted_claims summation across batches
                    claims.append({
                        "entry_ref_index": None,
                        "kind": "skill",
                        "value_text": "InventedSkill",
                        "block_index": b["index"],
                        "quote_text": "Not present in block",
                    })
            return {"entries": entries, "claims": claims}

    stub_ai = _MultiBatchStubAI()
    monkeypatch.setattr(main, "get_ai_engine", lambda user_id=None: stub_ai)

    # 1. Two-batch source (10 lines -> 8 + 2 blocks) imported directly via run_all=true
    two_batch_lines = [
        "EXPERIENCE",
        "Engineer Alpha | MultiCo",
        "Delivered Python",
        "Filler line 1",
        "Filler line 2",
        "Filler line 3",
        "Filler line 4",
        "Filler line 5",
        "Engineer Beta | MultiCo",
        "Delivered Rust",
    ]
    up2 = client.post(
        "/api/vault/sources",
        headers=alpha,
        files={"file": ("two_batch.txt", io.BytesIO("\n".join(two_batch_lines).encode("utf-8")), "text/plain")},
    )
    assert up2.status_code == 200, up2.text
    src2_id = up2.json()["source"]["id"]
    assert up2.json()["source"]["total_batches"] == 2

    res2 = client.post(f"/api/vault/sources/{src2_id}/import?run_all=true", headers=alpha)
    assert res2.status_code == 200, res2.text
    body2 = res2.json()
    assert stub_ai.calls == 2
    assert body2["source"]["import_status"] == "imported"
    assert body2["source"]["completed_batches"] == 2
    # Batch 1: 1 entry, 1 valid claim, 7 omitted (6 fillers + Role Alpha's unquoted claim);
    # Batch 2: 1 entry, 1 valid claim, 1 omitted (Role Beta's unquoted claim)
    assert body2["batch_result"]["entries_created"] == 2
    assert body2["batch_result"]["claims_imported"] == 2
    assert body2["batch_result"]["omitted_claims"] == 8

    # Verify 2 rate-limit tokens were consumed (28 remaining of 30)
    limiter = RateLimiter(main.storage)
    for _ in range(28):
        allowed, _, _ = limiter.check("user_ai_ops", alpha_user["id"], limit=30, window_seconds=60)
        assert allowed is True
    allowed_31, _, _ = limiter.check("user_ai_ops", alpha_user["id"], limit=30, window_seconds=60)
    assert allowed_31 is False

    # Clear rate limits and test mid-run_all 429 propagation (not converted to 502)
    with main.storage._get_cursor() as cursor:
        cursor.execute(
            main.storage._format_sql("DELETE FROM rate_limits WHERE subject = ?"),
            (alpha_user["id"],),
        )
    for _ in range(29):
        allowed, _, _ = limiter.check("user_ai_ops", alpha_user["id"], limit=30, window_seconds=60)
        assert allowed is True

    up_rl = client.post(
        "/api/vault/sources",
        headers=alpha,
        files={"file": ("rl_two_batch.txt", io.BytesIO("\n".join(two_batch_lines).encode("utf-8")), "text/plain")},
    )
    assert up_rl.status_code == 200
    rl_src_id = up_rl.json()["source"]["id"]
    rl_res = client.post(f"/api/vault/sources/{rl_src_id}/import?run_all=true", headers=alpha)
    assert rl_res.status_code == 429
    assert "retry-after" in {k.lower() for k in rl_res.headers.keys()}
    rl_sources = {s["id"]: s for s in client.get("/api/vault/sources", headers=alpha).json()}
    assert rl_sources[rl_src_id]["import_status"] == "in_progress"
    assert rl_sources[rl_src_id]["completed_batches"] == 1

    # 2. Batch cap (MAX_RUN_ALL_BATCHES = 10) on an 11-batch source (88 lines)
    with main.storage._get_cursor() as cursor:
        cursor.execute(
            main.storage._format_sql("DELETE FROM rate_limits WHERE subject = ?"),
            (alpha_user["id"],),
        )
    big_lines = [f"Skill item {i}" for i in range(88)]
    up11 = client.post(
        "/api/vault/sources",
        headers=alpha,
        files={"file": ("eleven_batches.txt", io.BytesIO("\n".join(big_lines).encode("utf-8")), "text/plain")},
    )
    assert up11.status_code == 200
    src11_id = up11.json()["source"]["id"]
    assert up11.json()["source"]["total_batches"] == 11

    stub_ai.calls = 0
    cap_res = client.post(f"/api/vault/sources/{src11_id}/import?run_all=true", headers=alpha)
    assert cap_res.status_code == 200, cap_res.text
    assert stub_ai.calls == 10
    assert cap_res.json()["source"]["import_status"] == "in_progress"
    assert cap_res.json()["source"]["completed_batches"] == 10

    finish_res = client.post(f"/api/vault/sources/{src11_id}/import?run_all=true", headers=alpha)
    assert finish_res.status_code == 200, finish_res.text
    assert stub_ai.calls == 11
    assert finish_res.json()["source"]["import_status"] == "imported"
    assert finish_res.json()["source"]["completed_batches"] == 11
