import json
from types import SimpleNamespace

import pytest

from backend.models_vault import (
    VaultContactProfile,
    VaultEntryCreate,
    VaultFactCreate,
)
from backend.repositories.vault import compute_dedup_key
from backend.services.ai_engine import AIEngine
from backend.services.vault_assistant import (
    AssistantMessage,
    VaultAssistantRequest,
    VaultAssistantService,
)
from backend.storage import StorageService


def _create_user_and_repo(tmp_path):
    storage = StorageService(db_path=str(tmp_path / "vault_assistant.db"), force_sqlite=True)
    user = storage.create_user(
        email="alice@example.test",
        hashed_password="not-used-in-assistant-test",
        name="Alice Smith",
        email_verified=True,
    )
    return storage, storage.vault, user.id


def test_assistant_applies_verified_add_and_replace_mutations(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        entry = repo.create_entry(
            user_id,
            VaultEntryCreate(
                kind="work",
                title="Software Engineer",
                organization="Acme Corp",
                start_date="2023",
                end_date="2025",
            ),
        )
        old_fact = repo.create_manual_fact(
            user_id,
            VaultFactCreate(
                entry_id=entry.id,
                kind="skill",
                value_text="PostgreSQL",
                quote_text="PostgreSQL",
            ),
        )
        old_dedup_key = old_fact.dedup_key
        initial_hash = repo.get_vault_view(user_id).vault_hash

        class StubAI:
            def run_vault_assistant(self, payload):
                return {
                    "reply": "Added your Rust project, added a Redis bullet, and updated PostgreSQL to CockroachDB.",
                    "needs_clarification": False,
                    "mutations": [
                        {
                            "action": "add_entry",
                            "kind": "project",
                            "title": "StreamRouter",
                            "organization": "Open Source",
                            "start_date": "2024",
                            "end_date": "2025",
                            "user_quote": "add my open source project StreamRouter from 2024 to 2025",
                        },
                        {
                            "action": "add_fact",
                            "entry_id": entry.id,
                            "kind": "bullet",
                            "value_text": "Cut API latency by 45% with Redis",
                            "user_quote": "cut   api latency by 45% with redis",
                        },
                        {
                            "action": "replace_fact",
                            "fact_id": old_fact.id,
                            "value_text": "CockroachDB",
                            "user_quote": "replace postgresql with cockroachdb",
                        },
                    ],
                }

        service = VaultAssistantService(repo)
        req = VaultAssistantRequest(
            message=(
                "Please add my open source project StreamRouter from 2024 to 2025, "
                "note that I cut API latency by 45% with Redis at Acme, "
                "and replace PostgreSQL with CockroachDB."
            )
        )
        resp = service.handle_message(user_id, req, StubAI())

        assert resp.needs_clarification is False
        assert resp.rejected_count == 0
        assert len(resp.applied_changes) == 3
        assert [c.action for c in resp.applied_changes] == [
            "add_entry",
            "add_fact",
            "replace_fact",
        ]
        assert resp.vault_hash != initial_hash

        view = repo.get_vault_view(user_id)
        entries_by_title = {group.entry.title: group for group in view.entries}
        assert "StreamRouter" in entries_by_title
        added_entry = entries_by_title["StreamRouter"].entry
        assert added_entry.kind == "project"
        assert added_entry.organization == "Open Source"
        assert added_entry.start_date == "2024"
        assert added_entry.end_date == "2025"

        acme_facts = entries_by_title["Software Engineer"].facts
        assert len(acme_facts) == 2

        bullet_fact = next(f for f in acme_facts if f.kind == "bullet")
        assert bullet_fact.status == "approved"
        assert bullet_fact.alternatives[0].value_text == "Cut API latency by 45% with Redis"
        assert bullet_fact.alternatives[0].sources[0].source_kind == "manual"
        assert (
            bullet_fact.alternatives[0].sources[0].quote_text
            == "cut   api latency by 45% with redis"
        )

        replaced = repo.get_fact(user_id, old_fact.id)
        assert replaced is not None
        assert replaced.status == "approved"
        chosen_alt = next(
            alt for alt in replaced.alternatives if alt.id == replaced.chosen_alternative_id
        )
        assert chosen_alt.value_text == "CockroachDB"
        assert replaced.dedup_key != old_dedup_key
        assert replaced.dedup_key == compute_dedup_key("skill", entry.id, "CockroachDB")
    finally:
        storage.close()


def test_assistant_rejects_ungrounded_mutation_not_in_user_message(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        other_user = storage.create_user(
            email="bob@example.test",
            hashed_password="not-used-in-assistant-test",
            name="Bob Jones",
            email_verified=True,
        )
        foreign_entry = repo.create_entry(
            other_user.id,
            VaultEntryCreate(kind="work", title="Staff Engineer", organization="OtherCo"),
        )
        foreign_fact = repo.create_manual_fact(
            other_user.id,
            VaultFactCreate(entry_id=foreign_entry.id, kind="skill", value_text="Go"),
        )
        entry = repo.create_entry(
            user_id,
            VaultEntryCreate(kind="work", title="Developer", organization="Acme"),
        )
        existing_fact = repo.create_manual_fact(
            user_id,
            VaultFactCreate(entry_id=entry.id, kind="skill", value_text="Python"),
        )
        initial_hash = repo.get_vault_view(user_id).vault_hash

        class PoisonedAI:
            def run_vault_assistant(self, payload):
                return {
                    "reply": "Tried to apply updates.",
                    "needs_clarification": False,
                    "mutations": [
                        # Quote absent from all user utterances
                        {
                            "action": "add_fact",
                            "entry_id": entry.id,
                            "kind": "skill",
                            "value_text": "Kubernetes",
                            "user_quote": "I deployed clusters on Kubernetes",
                        },
                        # Quote appears ONLY in assistant history message, not user message
                        {
                            "action": "add_fact",
                            "entry_id": entry.id,
                            "kind": "skill",
                            "value_text": "Terraform",
                            "user_quote": "Should I add Terraform?",
                        },
                        # Empty user_quote
                        {
                            "action": "add_entry",
                            "kind": "project",
                            "title": "GhostProject",
                            "user_quote": "   ",
                        },
                        # Foreign user's entry_id even with grounded quote
                        {
                            "action": "rename_entry",
                            "entry_id": foreign_entry.id,
                            "title": "Hacked Title",
                            "user_quote": "add python experience",
                        },
                        # Foreign user's fact_id even with grounded quote
                        {
                            "action": "exclude_fact",
                            "fact_id": foreign_fact.id,
                            "user_quote": "add python experience",
                        },
                        # Invalid entry kind even with grounded quote
                        {
                            "action": "add_entry",
                            "kind": "hobby",
                            "title": "Chess",
                            "user_quote": "add python experience",
                        },
                        # Duplicate fact value (ValueError in repo) even with grounded quote
                        {
                            "action": "add_fact",
                            "entry_id": entry.id,
                            "kind": "skill",
                            "value_text": "Python",
                            "user_quote": "add python experience",
                        },
                    ],
                }

        service = VaultAssistantService(repo)
        req = VaultAssistantRequest(
            message="Please add Python experience to my Acme role.",
            history=[
                AssistantMessage(role="assistant", content="Should I add Terraform?"),
            ],
        )
        resp = service.handle_message(user_id, req, PoisonedAI())

        assert resp.applied_changes == []
        assert resp.rejected_count == 7
        assert resp.needs_clarification is False
        assert resp.vault_hash == initial_hash

        view = repo.get_vault_view(user_id)
        assert len(view.entries) == 1
        assert len(view.entries[0].facts) == 1
        assert view.entries[0].facts[0].id == existing_fact.id
        assert repo.get_entry(other_user.id, foreign_entry.id).title == "Staff Engineer"
        assert repo.get_fact(other_user.id, foreign_fact.id).status == "approved"
    finally:
        storage.close()


def test_assistant_returns_clarifying_question_without_mutating_vault(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        entry_a = repo.create_entry(
            user_id,
            VaultEntryCreate(kind="work", title="Engineer", organization="Acme"),
        )
        entry_b = repo.create_entry(
            user_id,
            VaultEntryCreate(kind="work", title="Senior Engineer", organization="Beta"),
        )
        initial_hash = repo.get_vault_view(user_id).vault_hash

        class ClarifyAI:
            def run_vault_assistant(self, payload):
                return {
                    "reply": "Which role should I add GraphQL to: Acme or Beta?",
                    "needs_clarification": True,
                    # Even if the model mistakenly emits a mutation, it must NOT be applied.
                    "mutations": [
                        {
                            "action": "add_fact",
                            "entry_id": entry_a.id,
                            "kind": "skill",
                            "value_text": "GraphQL",
                            "user_quote": "add GraphQL",
                        }
                    ],
                }

        service = VaultAssistantService(repo)
        resp = service.handle_message(
            user_id,
            VaultAssistantRequest(message="Can you add GraphQL to my job?"),
            ClarifyAI(),
        )

        assert resp.needs_clarification is True
        assert "Acme or Beta" in resp.reply
        assert resp.applied_changes == []
        assert resp.rejected_count == 0
        assert resp.vault_hash == initial_hash

        view = repo.get_vault_view(user_id)
        for group in view.entries:
            assert group.facts == []
        assert {g.entry.id for g in view.entries} == {entry_a.id, entry_b.id}
    finally:
        storage.close()


def test_assistant_omits_contact_pii_from_llm_payload(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        repo.upsert_contact_profile(
            user_id,
            VaultContactProfile(
                full_name="Alice Secretname",
                phone="415-555-0199",
                email="alice.private@example.org",
                location="Austin, TX",
                work_authorization="US Citizen",
                linkedin_url="https://linkedin.com/in/alice-private",
                github_url="https://github.com/alice-private",
                portfolio_url="https://alice-private.dev",
            ),
        )
        repo.create_source(
            user_id,
            name="resume.pdf",
            raw_text="Alice Secretname | alice.private@example.org | 415-555-0199",
        )
        entry = repo.create_entry(
            user_id,
            VaultEntryCreate(kind="work", title="Backend Engineer", organization="Acme"),
        )
        repo.create_manual_fact(
            user_id,
            VaultFactCreate(entry_id=entry.id, kind="skill", value_text="FastAPI"),
        )

        captured_payloads = []

        class CaptureAI:
            def run_vault_assistant(self, payload):
                captured_payloads.append(payload)
                return {
                    "reply": "Your vault currently lists FastAPI under Backend Engineer at Acme.",
                    "needs_clarification": False,
                    "mutations": [],
                }

        service = VaultAssistantService(repo)
        service.handle_message(
            user_id,
            VaultAssistantRequest(message="What skills are in my vault?"),
            CaptureAI(),
        )

        assert len(captured_payloads) == 1
        payload = captured_payloads[0]
        serialized = json.dumps(payload).lower()

        forbidden_tokens = [
            "contact_profile",
            "sources",
            "raw_text",
            "alice secretname",
            "415-555-0199",
            "alice.private@example.org",
            "austin, tx",
            "us citizen",
            "linkedin.com/in/alice-private",
            "github.com/alice-private",
            "alice-private.dev",
        ]
        for token in forbidden_tokens:
            assert token not in serialized, f"Leaked {token!r} in payload: {serialized}"

        assert entry.id in json.dumps(payload)
        assert "FastAPI" in json.dumps(payload)
    finally:
        storage.close()


def test_assistant_applies_rename_entry_and_exclude_fact_and_multi_turn_quote(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        entry = repo.create_entry(
            user_id,
            VaultEntryCreate(kind="work", title="SWE Intern", organization="Acme"),
        )
        fact = repo.create_manual_fact(
            user_id,
            VaultFactCreate(entry_id=entry.id, kind="skill", value_text="jQuery"),
        )

        class StubAI:
            def run_vault_assistant(self, payload):
                assert len(payload["history"]) == 2
                return {
                    "reply": "Renamed your role and excluded jQuery.",
                    "needs_clarification": False,
                    "mutations": [
                        {
                            "action": "rename_entry",
                            "entry_id": entry.id,
                            "title": "Software Engineer Intern",
                            "user_quote": "rename SWE Intern to Software Engineer Intern",
                        },
                        {
                            "action": "exclude_fact",
                            "fact_id": fact.id,
                            "exclusion_note": "Outdated frontend skill",
                            "user_quote": "exclude jQuery from Acme",
                        },
                    ],
                }

        service = VaultAssistantService(repo)
        req = VaultAssistantRequest(
            message="Yes, go ahead and apply both changes.",
            history=[
                AssistantMessage(
                    role="user",
                    content="Please rename SWE Intern to Software Engineer Intern and exclude jQuery from Acme.",
                ),
                AssistantMessage(
                    role="assistant",
                    content="I can rename that entry and exclude jQuery. Shall I proceed?",
                ),
            ],
        )
        resp = service.handle_message(user_id, req, StubAI())

        assert resp.rejected_count == 0
        assert [c.action for c in resp.applied_changes] == ["rename_entry", "exclude_fact"]
        assert repo.get_entry(user_id, entry.id).title == "Software Engineer Intern"
        excluded = repo.get_fact(user_id, fact.id)
        assert excluded.status == "excluded"
        assert excluded.exclusion_note == "Outdated frontend skill"
    finally:
        storage.close()


def test_ai_engine_run_vault_assistant_contract(monkeypatch):
    offline_engine = AIEngine(api_key=None)
    with pytest.raises(RuntimeError, match="AI provider API key is required"):
        offline_engine.run_vault_assistant({"message": "hello"})

    online_engine = AIEngine(
        api_base_url="https://api.openai.com/v1",
        api_key="sk-test-assistant",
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
                content=(
                    '{"reply": "Done \u2014 updated.", "needs_clarification": false, '
                    '"mutations": []}'
                ),
                reasoning_content=None,
                model_extra={},
            )
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    class FakeClient:
        chat = SimpleNamespace(completions=FakeCompletions())

        def close(self):
            closed["called"] = True

    monkeypatch.setattr(online_engine, "_get_client", lambda: FakeClient())
    result = online_engine.run_vault_assistant({"vault": {"entries": []}, "message": "hi"})

    assert result == {
        "reply": "Done - updated.",
        "needs_clarification": False,
        "mutations": [],
    }
    assert closed["called"] is True
    assert recorded_kwargs[0]["temperature"] == 0.0
    assert recorded_kwargs[0]["max_tokens"] == 1500
    assert recorded_kwargs[0]["response_format"] == {"type": "json_object"}
    assert "response_format" not in recorded_kwargs[1]
    system_prompt = recorded_kwargs[0]["messages"][0]["content"]
    assert "user_quote" in system_prompt
    assert "needs_clarification" in system_prompt


def test_assistant_rejects_trivial_quotes_fabricated_metrics_and_ungrounded_urls(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        work_entry = repo.create_entry(
            user_id,
            VaultEntryCreate(kind="work", title="Backend Engineer", organization="Acme"),
        )
        existing_fact = repo.create_manual_fact(
            user_id,
            VaultFactCreate(
                entry_id=work_entry.id,
                kind="bullet",
                value_text="Reduced latency by 20% in Python",
            ),
        )
        initial_hash = repo.get_vault_view(user_id).vault_hash

        class PoisonedAI:
            def run_vault_assistant(self, payload):
                return {
                    "reply": "Attempted updates.",
                    "needs_clarification": False,
                    "mutations": [
                        # Trivial 1-char quote "a"
                        {
                            "action": "add_fact",
                            "entry_id": work_entry.id,
                            "kind": "skill",
                            "value_text": "Rust",
                            "user_quote": "a",
                        },
                        # Mid-word "go" matching inside "Google"
                        {
                            "action": "add_fact",
                            "entry_id": work_entry.id,
                            "kind": "skill",
                            "value_text": "Go",
                            "user_quote": "go",
                        },
                        # Fabricated metric attached to valid quote in add_fact
                        {
                            "action": "add_fact",
                            "entry_id": work_entry.id,
                            "kind": "bullet",
                            "value_text": "Managed 50 engineers on Google Cloud",
                            "user_quote": "worked with Google Cloud",
                        },
                        # Fabricated metric in replace_fact (not in existing fact or user msg)
                        {
                            "action": "replace_fact",
                            "fact_id": existing_fact.id,
                            "value_text": "Reduced latency by 20% leading 50 engineers",
                            "user_quote": "worked with Google Cloud",
                        },
                        # Ungrounded project_url injected by LLM
                        {
                            "action": "add_entry",
                            "kind": "project",
                            "title": "Tracker",
                            "project_url": "https://evil.example/injected",
                            "user_quote": "add project Tracker",
                        },
                        # project_url on non-project entry
                        {
                            "action": "add_entry",
                            "kind": "work",
                            "title": "Cloud Intern",
                            "project_url": "https://github.com/alice/cloud",
                            "user_quote": "worked with Google Cloud",
                        },
                        # Hallucinated entry title not in user utterances
                        {
                            "action": "add_entry",
                            "kind": "project",
                            "title": "SecretPlatform",
                            "user_quote": "add project Tracker",
                        },
                        # Hallucinated organization not in user utterances
                        {
                            "action": "add_entry",
                            "kind": "project",
                            "title": "Tracker",
                            "organization": "MetaLabs",
                            "user_quote": "add project Tracker",
                        },
                    ],
                }

        service = VaultAssistantService(repo)
        req = VaultAssistantRequest(
            message=(
                "I worked with Google Cloud https://github.com/alice/cloud and "
                "want to add project Tracker."
            )
        )
        resp = service.handle_message(user_id, req, PoisonedAI())
        assert resp.applied_changes == []
        assert resp.rejected_count == 8
        assert resp.vault_hash == initial_hash

        # Standalone short skill quote "Go" on word boundary IS accepted
        class ValidShortSkillAI:
            def run_vault_assistant(self, payload):
                return {
                    "reply": "Added Go and C#.",
                    "needs_clarification": False,
                    "mutations": [
                        {
                            "action": "add_fact",
                            "entry_id": work_entry.id,
                            "kind": "skill",
                            "value_text": "Go",
                            "user_quote": "Go",
                        },
                        {
                            "action": "add_fact",
                            "entry_id": work_entry.id,
                            "kind": "skill",
                            "value_text": "C#",
                            "user_quote": "C#",
                        },
                    ],
                }

        ok_resp = service.handle_message(
            user_id,
            VaultAssistantRequest(message="I also used Go and C# at Acme."),
            ValidShortSkillAI(),
        )
        assert ok_resp.rejected_count == 0
        assert [c.action for c in ok_resp.applied_changes] == ["add_fact", "add_fact"]
    finally:
        storage.close()


def test_rename_entry_preserves_existing_metadata_and_add_entry_allows_null_is_current(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        entry = repo.create_entry(
            user_id,
            VaultEntryCreate(
                kind="work",
                title="SWE",
                organization="Acme Corp",
                location="Austin, TX",
                start_date="2023",
                end_date="2025",
            ),
        )

        class StubAI:
            def run_vault_assistant(self, payload):
                return {
                    "reply": "Updated title and added project.",
                    "needs_clarification": False,
                    "mutations": [
                        {
                            "action": "rename_entry",
                            "entry_id": entry.id,
                            "title": "Senior SWE",
                            "organization": "",
                            "location": "",
                            "start_date": "",
                            "end_date": "",
                            "user_quote": "rename SWE to Senior SWE",
                        },
                        {
                            "action": "add_entry",
                            "kind": "project",
                            "title": "PulseAPI",
                            "is_current": None,
                            "project_url": "https://github.com/alice/pulse-api",
                            "user_quote": "add project PulseAPI at https://github.com/alice/pulse-api",
                        },
                    ],
                }

        service = VaultAssistantService(repo)
        resp = service.handle_message(
            user_id,
            VaultAssistantRequest(
                message=(
                    "Please rename SWE to Senior SWE and add project PulseAPI "
                    "at https://github.com/alice/pulse-api."
                )
            ),
            StubAI(),
        )
        assert resp.rejected_count == 0
        assert [c.action for c in resp.applied_changes] == ["rename_entry", "add_entry"]

        updated = repo.get_entry(user_id, entry.id)
        assert updated.title == "Senior SWE"
        assert updated.organization == "Acme Corp"
        assert updated.location == "Austin, TX"
        assert updated.start_date == "2023"
        assert updated.end_date == "2025"

        added = next(e for e in repo.list_entries(user_id) if e.title == "PulseAPI")
        assert added.is_current is False
        assert added.project_url == "https://github.com/alice/pulse-api"
    finally:
        storage.close()


def test_vault_assistant_request_validation_caps():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        VaultAssistantRequest(message="   \t\n  ")

    with pytest.raises(ValidationError):
        VaultAssistantRequest(
            message="hi",
            history=[AssistantMessage(role="user", content="msg") for _ in range(21)],
        )

    with pytest.raises(ValidationError):
        AssistantMessage(role="user", content="x" * 4001)


def test_assistant_grounds_dates_and_location_and_rejects_raw_urls_and_blank_entry_id(tmp_path):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        entry = repo.create_entry(
            user_id,
            VaultEntryCreate(kind="work", title="SWE", organization="Acme"),
        )
        fact = repo.create_manual_fact(
            user_id,
            VaultFactCreate(entry_id=entry.id, kind="bullet", value_text="Built API service"),
        )
        initial_hash = repo.get_vault_view(user_id).vault_hash

        class FabricatingAI:
            def run_vault_assistant(self, payload):
                return {
                    "reply": "Tried updates.",
                    "needs_clarification": False,
                    "mutations": [
                        # Fabricated start_date on add_entry
                        {
                            "action": "add_entry",
                            "kind": "project",
                            "title": "DashApp",
                            "start_date": "2021",
                            "user_quote": "add project DashApp",
                        },
                        # Fabricated location on add_entry
                        {
                            "action": "add_entry",
                            "kind": "project",
                            "title": "DashApp",
                            "location": "London, UK",
                            "user_quote": "add project DashApp",
                        },
                        # Fabricated location on rename_entry
                        {
                            "action": "rename_entry",
                            "entry_id": entry.id,
                            "location": "Tokyo, Japan",
                            "user_quote": "add project DashApp",
                        },
                        # Fabricated end_date on rename_entry
                        {
                            "action": "rename_entry",
                            "entry_id": entry.id,
                            "end_date": "2029",
                            "user_quote": "add project DashApp",
                        },
                        # Raw URL schemes in add_fact and replace_fact
                        {
                            "action": "add_fact",
                            "entry_id": entry.id,
                            "kind": "bullet",
                            "value_text": "Visit https://evil.example/x",
                            "user_quote": "add project DashApp",
                        },
                        {
                            "action": "add_fact",
                            "entry_id": entry.id,
                            "kind": "bullet",
                            "value_text": "Run javascript:alert(1)",
                            "user_quote": "add project DashApp",
                        },
                        {
                            "action": "replace_fact",
                            "fact_id": fact.id,
                            "value_text": "Open data:text/html,hi",
                            "user_quote": "add project DashApp",
                        },
                        {
                            "action": "replace_fact",
                            "fact_id": fact.id,
                            "value_text": "Read file:///etc/passwd",
                            "user_quote": "add project DashApp",
                        },
                        # Empty-string entry_id in add_fact must NOT turn into standalone None
                        {
                            "action": "add_fact",
                            "entry_id": "",
                            "kind": "skill",
                            "value_text": "GraphQL",
                            "user_quote": "add project DashApp",
                        },
                    ],
                }

        service = VaultAssistantService(repo)
        bad_resp = service.handle_message(
            user_id,
            VaultAssistantRequest(message="Please add project DashApp."),
            FabricatingAI(),
        )
        assert bad_resp.applied_changes == []
        assert bad_resp.rejected_count == 9
        assert bad_resp.vault_hash == initial_hash

        # User-stated dates/location, standalone entry_id=None, and non-URL "metadata:" succeed
        class ValidGroundedAI:
            def run_vault_assistant(self, payload):
                return {
                    "reply": "Applied grounded updates.",
                    "needs_clarification": False,
                    "mutations": [
                        {
                            "action": "add_entry",
                            "kind": "project",
                            "title": "DashApp",
                            "location": "Seattle, WA",
                            "start_date": "2023",
                            "end_date": "2024",
                            "user_quote": "add project DashApp in Seattle, WA from 2023 to 2024",
                        },
                        {
                            "action": "add_fact",
                            "entry_id": None,
                            "kind": "bullet",
                            "value_text": "Updated metadata: v2",
                            "user_quote": "Updated metadata: v2",
                        },
                    ],
                }

        ok_resp = service.handle_message(
            user_id,
            VaultAssistantRequest(
                message="Please add project DashApp in Seattle, WA from 2023 to 2024. Updated metadata: v2."
            ),
            ValidGroundedAI(),
        )
        assert ok_resp.rejected_count == 0
        assert [c.action for c in ok_resp.applied_changes] == ["add_entry", "add_fact"]
        added = next(e for e in repo.list_entries(user_id) if e.title == "DashApp")
        assert added.location == "Seattle, WA"
        assert added.start_date == "2023"
        assert added.end_date == "2024"
    finally:
        storage.close()


@pytest.mark.parametrize("raw_flag", [1, "yes", "true", "maybe"])
def test_assistant_needs_clarification_fails_closed_for_truthy_non_bools(tmp_path, raw_flag):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        initial_hash = repo.get_vault_view(user_id).vault_hash

        class TruthyClarifyAI:
            def run_vault_assistant(self, payload):
                return {
                    "reply": "Could you clarify which entry?",
                    "needs_clarification": raw_flag,
                    "mutations": [
                        {
                            "action": "add_fact",
                            "entry_id": None,
                            "kind": "skill",
                            "value_text": "Go",
                            "user_quote": "add Go",
                        }
                    ],
                }

        service = VaultAssistantService(repo)
        resp = service.handle_message(
            user_id,
            VaultAssistantRequest(message="Please add Go."),
            TruthyClarifyAI(),
        )
        assert resp.needs_clarification is True
        assert resp.applied_changes == []
        assert resp.vault_hash == initial_hash
    finally:
        storage.close()


@pytest.mark.parametrize("raw_flag", [0, "", "  ", "false", "0", "no", "NO", False])
def test_assistant_needs_clarification_accepts_falsy_values(tmp_path, raw_flag):
    storage, repo, user_id = _create_user_and_repo(tmp_path)
    try:
        class FalsyClarifyAI:
            def run_vault_assistant(self, payload):
                return {
                    "reply": "Added Go.",
                    "needs_clarification": raw_flag,
                    "mutations": [
                        {
                            "action": "add_fact",
                            "entry_id": None,
                            "kind": "skill",
                            "value_text": "Go",
                            "user_quote": "add Go",
                        }
                    ],
                }

        service = VaultAssistantService(repo)
        resp = service.handle_message(
            user_id,
            VaultAssistantRequest(message="Please add Go."),
            FalsyClarifyAI(),
        )
        assert resp.needs_clarification is False
        assert len(resp.applied_changes) == 1
    finally:
        storage.close()
