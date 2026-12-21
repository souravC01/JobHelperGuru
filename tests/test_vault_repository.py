import pytest

from backend.models_vault import (
    VaultContactProfile,
    VaultDecisionRequest,
    VaultEntryCreate,
    VaultEntryUpdate,
    VaultFactCreate,
    VaultFactUpdate,
)
from backend.repositories.vault import (
    VaultRepository,
    compute_dedup_key,
    normalize_text,
)
from backend.storage import StorageService


def _make_storage_and_users(tmp_path):
    db_path = str(tmp_path / "vault_test.db")
    storage = StorageService(db_path=db_path, force_sqlite=True)
    user_a = storage.create_user(
        email="alice@example.com",
        hashed_password="hashed-password-a",
        name="Alice",
        email_verified=True,
    )
    user_b = storage.create_user(
        email="bob@example.com",
        hashed_password="hashed-password-b",
        name="Bob",
        email_verified=True,
    )
    return storage, user_a.id, user_b.id


def test_dedup_key_normalization_and_number_masking():
    assert normalize_text("  Built   REST\tAPIs\n") == "built rest apis"

    key_a = compute_dedup_key("bullet", "entry-1", "Automated 25 API tests in Java")
    key_b = compute_dedup_key("bullet", "entry-1", "  automated 40   API tests in Java ")
    assert key_a == key_b == "bullet:entry-1:automated # api tests in java"

    metric_a = compute_dedup_key("metric", "entry-1", "Cut latency by 35.5% in v2")
    metric_b = compute_dedup_key("metric", "entry-1", "Cut latency by 42% in v2")
    assert metric_a == metric_b == "metric:entry-1:cut latency by # in v2"

    # Alphanumeric identifiers containing digits are not masked.
    assert compute_dedup_key("metric", None, "Migrated to v2") != compute_dedup_key(
        "metric", None, "Migrated to v3"
    )

    # Skills, tools, and coursework use exact normalized text (no number masking).
    assert compute_dedup_key("skill", None, "  Python  3  ") == "skill:standalone:python 3"
    assert compute_dedup_key("skill", None, "Python 3") != compute_dedup_key(
        "skill", None, "Python 2"
    )
    assert compute_dedup_key("tool", "e1", "AWS EC2") == "tool:e1:aws ec2"
    assert compute_dedup_key("coursework", "e1", "CS 101") != compute_dedup_key(
        "coursework", "e1", "CS 202"
    )


@pytest.mark.parametrize("bad_user_id", [None, "", "   "])
def test_vault_repository_rejects_missing_user_id(tmp_path, bad_user_id):
    storage, _, _ = _make_storage_and_users(tmp_path)
    try:
        repo: VaultRepository = storage.vault
        with pytest.raises(ValueError, match="user_id is required"):
            repo.create_source(bad_user_id, "Resume 1")
        with pytest.raises(ValueError, match="user_id is required"):
            repo.get_source(bad_user_id, "s1")
        with pytest.raises(ValueError, match="user_id is required"):
            repo.list_sources(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            repo.update_source_progress(bad_user_id, "s1", import_status="imported")
        with pytest.raises(ValueError, match="user_id is required"):
            repo.delete_source(bad_user_id, "s1")
        with pytest.raises(ValueError, match="user_id is required"):
            repo.get_contact_profile(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            repo.upsert_contact_profile(bad_user_id, VaultContactProfile(full_name="A"))
        with pytest.raises(ValueError, match="user_id is required"):
            repo.create_entry(bad_user_id, VaultEntryCreate(kind="work", title="SWE"))
        with pytest.raises(ValueError, match="user_id is required"):
            repo.get_entry(bad_user_id, "e1")
        with pytest.raises(ValueError, match="user_id is required"):
            repo.list_entries(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            repo.update_entry(bad_user_id, "e1", VaultEntryUpdate(title="Senior SWE"))
        with pytest.raises(ValueError, match="user_id is required"):
            repo.delete_entry(bad_user_id, "e1")
        with pytest.raises(ValueError, match="user_id is required"):
            repo.find_merge_suggestions(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            repo.merge_entries(bad_user_id, "e1", "e2")
        with pytest.raises(ValueError, match="user_id is required"):
            repo.merge_imported_claim(
                bad_user_id, None, "skill", "Python", None, "Python", None
            )
        with pytest.raises(ValueError, match="user_id is required"):
            repo.create_manual_fact(
                bad_user_id, VaultFactCreate(kind="skill", value_text="Python")
            )
        with pytest.raises(ValueError, match="user_id is required"):
            repo.update_manual_fact(
                bad_user_id, "f1", VaultFactUpdate(value_text="Go")
            )
        with pytest.raises(ValueError, match="user_id is required"):
            repo.get_fact(bad_user_id, "f1")
        with pytest.raises(ValueError, match="user_id is required"):
            repo.delete_fact(bad_user_id, "f1")
        with pytest.raises(ValueError, match="user_id is required"):
            repo.approve_batch(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            repo.apply_decision(
                bad_user_id, "f1", VaultDecisionRequest(action="approve")
            )
        with pytest.raises(ValueError, match="user_id is required"):
            repo.get_vault_view(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            repo.get_approved_snapshot(bad_user_id)
    finally:
        storage.close()


def test_metric_conflict_flips_approved_fact_to_conflicted_and_excludes_from_snapshot(tmp_path):
    storage, user_a, _ = _make_storage_and_users(tmp_path)
    try:
        repo = storage.vault
        src1 = repo.create_source(user_a, "Resume A")
        src2 = repo.create_source(user_a, "Resume B")
        entry = repo.create_entry(
            user_a, VaultEntryCreate(kind="work", title="QA Engineer", organization="Acme Corp")
        )

        fact1 = repo.merge_imported_claim(
            user_a,
            entry_id=entry.id,
            kind="bullet",
            value_text="Automated 25 API tests in Java",
            vault_source_id=src1.id,
            quote_text="Automated 25 API tests in Java",
            block_index=2,
        )
        assert fact1.status == "pending"
        assert len(fact1.alternatives) == 1
        alt_25 = fact1.alternatives[0]
        assert fact1.chosen_alternative_id == alt_25.id

        # Re-importing exact same claim appends provenance deduped without changing status.
        approved = repo.apply_decision(
            user_a, fact1.id, VaultDecisionRequest(action="approve")
        )
        assert approved is not None and approved.status == "approved"

        dup = repo.merge_imported_claim(
            user_a,
            entry_id=entry.id,
            kind="bullet",
            value_text="automated 25 api tests in java",
            vault_source_id=src2.id,
            quote_text="automated 25 api tests in java",
            block_index=4,
        )
        assert dup.id == fact1.id
        assert dup.status == "approved"
        assert len(dup.alternatives) == 1
        assert len(dup.alternatives[0].sources) == 2

        # Duplicate identical provenance source is not inserted twice.
        dup_again = repo.merge_imported_claim(
            user_a,
            entry_id=entry.id,
            kind="bullet",
            value_text="automated 25 api tests in java",
            vault_source_id=src2.id,
            quote_text="automated 25 api tests in java",
            block_index=4,
        )
        assert len(dup_again.alternatives[0].sources) == 2

        # Conflicting metric on same masked dedup_key flips approved -> conflicted.
        conflicted = repo.merge_imported_claim(
            user_a,
            entry_id=entry.id,
            kind="bullet",
            value_text="Automated 40 API tests in Java",
            vault_source_id=src2.id,
            quote_text="Automated 40 API tests in Java",
            block_index=5,
        )
        assert conflicted.id == fact1.id
        assert conflicted.dedup_key == fact1.dedup_key
        assert conflicted.status == "conflicted"
        assert conflicted.chosen_alternative_id is None
        assert len(conflicted.alternatives) == 2

        # Conflicted fact is excluded from approved snapshot.
        snapshot = repo.get_approved_snapshot(user_a)
        assert snapshot.facts == []
        assert snapshot.entries == []

        # approve_batch and plain approve cannot bypass conflict resolution.
        assert repo.approve_batch(user_a) == 0
        with pytest.raises(ValueError):
            repo.apply_decision(user_a, fact1.id, VaultDecisionRequest(action="approve"))

        alt_40 = next(a for a in conflicted.alternatives if "40" in a.value_text)
        resolved = repo.apply_decision(
            user_a,
            fact1.id,
            VaultDecisionRequest(action="resolve", alternative_id=alt_40.id),
        )
        assert resolved is not None
        assert resolved.status == "approved"
        assert resolved.chosen_alternative_id == alt_40.id

        resolved_snapshot = repo.get_approved_snapshot(user_a)
        assert len(resolved_snapshot.facts) == 1
        assert resolved_snapshot.facts[0].value_text == "Automated 40 API tests in Java"
        assert len(resolved_snapshot.entries) == 1
        assert resolved_snapshot.entries[0].id == entry.id
    finally:
        storage.close()


def test_manual_fact_edit_recomputes_dedup_key(tmp_path):
    storage, user_a, _ = _make_storage_and_users(tmp_path)
    try:
        repo = storage.vault
        src = repo.create_source(user_a, "Resume A")
        entry = repo.create_entry(
            user_a, VaultEntryCreate(kind="work", title="Backend Engineer", organization="Acme")
        )

        fact = repo.merge_imported_claim(
            user_a,
            entry_id=entry.id,
            kind="bullet",
            value_text="Built REST APIs in Java",
            vault_source_id=src.id,
            quote_text="Built REST APIs in Java",
            block_index=1,
        )
        other = repo.create_manual_fact(
            user_a,
            VaultFactCreate(
                entry_id=entry.id,
                kind="bullet",
                value_text="Managed CI pipelines in GitHub Actions",
            ),
        )
        assert other.status == "approved"

        # Editing onto another fact's dedup_key raises ValueError.
        with pytest.raises(ValueError, match="A matching fact already exists in this entry."):
            repo.update_manual_fact(
                user_a,
                fact.id,
                VaultFactUpdate(value_text="Managed CI pipelines in GitHub Actions"),
            )

        updated = repo.update_manual_fact(
            user_a,
            fact.id,
            VaultFactUpdate(value_text="Built gRPC APIs in Go", quote_text="User edited"),
        )
        assert updated is not None
        expected_key = compute_dedup_key("bullet", entry.id, "Built gRPC APIs in Go")
        assert updated.dedup_key == expected_key
        assert updated.status == "approved"
        assert updated.exclusion_note is None

        # Re-importing the updated text merges cleanly onto the SAME fact (no stale key bug).
        reimported = repo.merge_imported_claim(
            user_a,
            entry_id=entry.id,
            kind="bullet",
            value_text="Built gRPC APIs in Go",
            vault_source_id=src.id,
            quote_text="Built gRPC APIs in Go",
            block_index=9,
        )
        assert reimported.id == fact.id
        assert reimported.status == "approved"
        assert len(reimported.alternatives) == 2

        # Old dedup_key is now free for a brand new claim.
        new_java = repo.merge_imported_claim(
            user_a,
            entry_id=entry.id,
            kind="bullet",
            value_text="Built REST APIs in Java",
            vault_source_id=src.id,
            quote_text="Built REST APIs in Java",
            block_index=10,
        )
        assert new_java.id != fact.id
    finally:
        storage.close()


def test_fuzzy_entity_merge_suggestions_and_merge_entries(tmp_path):
    storage, user_a, _ = _make_storage_and_users(tmp_path)
    try:
        repo = storage.vault
        src1 = repo.create_source(user_a, "Resume 1")
        src2 = repo.create_source(user_a, "Resume 2")

        target = repo.create_entry(
            user_a,
            VaultEntryCreate(kind="work", title="Software Engineer", organization="Acme Corp"),
        )
        source = repo.create_entry(
            user_a,
            VaultEntryCreate(kind="internship", title="Full Stack Developer", organization="Acme"),
        )
        proj_a = repo.create_entry(
            user_a,
            VaultEntryCreate(kind="project", title="Resume Builder Assistant"),
        )
        proj_b = repo.create_entry(
            user_a,
            VaultEntryCreate(kind="project", title="Resume Builder App"),
        )
        unrelated = repo.create_entry(
            user_a,
            VaultEntryCreate(kind="work", title="Analyst", organization="Globex"),
        )

        suggestions = repo.find_merge_suggestions(user_a)
        pairs = {(s.source_entry_id, s.target_entry_id) for s in suggestions}
        normalized_pairs = {frozenset(p) for p in pairs}
        assert frozenset({target.id, source.id}) in normalized_pairs
        assert frozenset({proj_a.id, proj_b.id}) in normalized_pairs
        assert all(unrelated.id not in p for p in normalized_pairs)

        # Facts on target and source: one conflicting bullet, one identical skill, one unique bullet.
        target_bullet = repo.merge_imported_claim(
            user_a,
            entry_id=target.id,
            kind="bullet",
            value_text="Reduced API latency by 20%",
            vault_source_id=src1.id,
            quote_text="Reduced API latency by 20%",
        )
        repo.apply_decision(user_a, target_bullet.id, VaultDecisionRequest(action="approve"))
        target_skill = repo.create_manual_fact(
            user_a, VaultFactCreate(entry_id=target.id, kind="skill", value_text="Python")
        )

        repo.merge_imported_claim(
            user_a,
            entry_id=source.id,
            kind="bullet",
            value_text="Reduced API latency by 35%",
            vault_source_id=src2.id,
            quote_text="Reduced API latency by 35%",
        )
        repo.merge_imported_claim(
            user_a,
            entry_id=source.id,
            kind="skill",
            value_text="python",
            vault_source_id=src2.id,
            quote_text="python",
        )
        unique_bullet = repo.merge_imported_claim(
            user_a,
            entry_id=source.id,
            kind="bullet",
            value_text="Built React dashboard for ops team",
            vault_source_id=src2.id,
            quote_text="Built React dashboard for ops team",
        )

        merged = repo.merge_entries(user_a, source.id, target.id)
        assert merged.id == target.id
        assert repo.get_entry(user_a, source.id) is None

        view = repo.get_vault_view(user_a)
        target_group = next(ewf for ewf in view.entries if ewf.entry.id == target.id)
        assert len(target_group.facts) == 3

        merged_bullet = next(f for f in target_group.facts if f.id == target_bullet.id)
        assert merged_bullet.status == "conflicted"
        assert merged_bullet.chosen_alternative_id is None
        assert len(merged_bullet.alternatives) == 2

        merged_skill = next(f for f in target_group.facts if f.id == target_skill.id)
        assert merged_skill.status == "approved"
        assert len(merged_skill.alternatives) == 1
        assert len(merged_skill.alternatives[0].sources) == 2

        moved_unique = next(f for f in target_group.facts if f.id == unique_bullet.id)
        assert moved_unique.entry_id == target.id
        assert moved_unique.dedup_key == compute_dedup_key(
            "bullet", target.id, "Built React dashboard for ops team"
        )
    finally:
        storage.close()


def test_vault_strict_multi_tenant_isolation(tmp_path):
    storage, user_a, user_b = _make_storage_and_users(tmp_path)
    try:
        repo = storage.vault
        repo.upsert_contact_profile(
            user_a,
            VaultContactProfile(full_name="Alice Example", email="alice@example.com"),
        )
        src_a = repo.create_source(user_a, "Alice Resume")
        entry_a = repo.create_entry(
            user_a, VaultEntryCreate(kind="work", title="SWE", organization="AliceCorp")
        )
        entry_b = repo.create_entry(
            user_b, VaultEntryCreate(kind="work", title="SWE", organization="BobCorp")
        )
        fact_a = repo.merge_imported_claim(
            user_a,
            entry_id=entry_a.id,
            kind="bullet",
            value_text="Shipped distributed cache",
            vault_source_id=src_a.id,
            quote_text="Shipped distributed cache",
        )

        # User B cannot read or mutate User A's records.
        assert repo.get_contact_profile(user_b).full_name == ""
        assert repo.get_source(user_b, src_a.id) is None
        assert repo.list_sources(user_b) == []
        assert repo.update_source_progress(user_b, src_a.id, import_status="imported") is None
        assert repo.delete_source(user_b, src_a.id) is False
        assert repo.get_entry(user_b, entry_a.id) is None
        assert repo.update_entry(user_b, entry_a.id, VaultEntryUpdate(title="Hacked")) is None
        assert repo.delete_entry(user_b, entry_a.id) is False
        assert repo.get_fact(user_b, fact_a.id) is None
        assert repo.apply_decision(user_b, fact_a.id, VaultDecisionRequest(action="approve")) is None
        assert repo.update_manual_fact(user_b, fact_a.id, VaultFactUpdate(value_text="Tampered")) is None
        assert repo.delete_fact(user_b, fact_a.id) is False
        assert repo.approve_batch(user_b, [fact_a.id]) == 0

        with pytest.raises(ValueError):
            repo.merge_entries(user_b, entry_a.id, entry_b.id)
        with pytest.raises(ValueError):
            repo.merge_entries(user_b, entry_b.id, entry_a.id)
        with pytest.raises(ValueError):
            repo.create_manual_fact(
                user_b, VaultFactCreate(entry_id=entry_a.id, kind="skill", value_text="Go")
            )
        with pytest.raises(ValueError):
            repo.merge_imported_claim(
                user_b,
                entry_id=entry_b.id,
                kind="skill",
                value_text="Go",
                vault_source_id=src_a.id,
                quote_text="Go",
            )

        # User A's data remains untouched.
        refreshed = repo.get_fact(user_a, fact_a.id)
        assert refreshed is not None and refreshed.status == "pending"
        assert repo.get_source(user_a, src_a.id) is not None
        assert repo.get_entry(user_a, entry_a.id) is not None
    finally:
        storage.close()


def test_vault_hash_changes_only_when_approved_facts_change(tmp_path):
    storage, user_a, _ = _make_storage_and_users(tmp_path)
    try:
        repo = storage.vault
        base_view = repo.get_vault_view(user_a)
        base_snap = repo.get_approved_snapshot(user_a)
        assert base_view.vault_hash == base_snap.vault_hash

        entry = repo.create_entry(
            user_a, VaultEntryCreate(kind="work", title="Engineer", organization="Acme")
        )
        pending_fact = repo.merge_imported_claim(
            user_a,
            entry_id=entry.id,
            kind="skill",
            value_text="FastAPI",
            vault_source_id=None,
            quote_text="FastAPI",
        )
        view_with_pending = repo.get_vault_view(user_a)
        assert view_with_pending.pending_count == 1
        assert view_with_pending.vault_hash == base_view.vault_hash

        repo.apply_decision(
            user_a,
            pending_fact.id,
            VaultDecisionRequest(action="exclude", exclusion_note="Outdated"),
        )
        view_with_excluded = repo.get_vault_view(user_a)
        assert view_with_excluded.vault_hash == base_view.vault_hash

        repo.apply_decision(user_a, pending_fact.id, VaultDecisionRequest(action="restore"))
        repo.apply_decision(user_a, pending_fact.id, VaultDecisionRequest(action="approve"))
        view_approved = repo.get_vault_view(user_a)
        snap_approved = repo.get_approved_snapshot(user_a)
        assert view_approved.approved_count == 1
        assert view_approved.vault_hash == snap_approved.vault_hash
        assert view_approved.vault_hash != base_view.vault_hash

        # Updating metadata of an approved entry DOES change vault_hash.
        repo.update_entry(user_a, entry.id, VaultEntryUpdate(title="Senior Engineer"))
        view_renamed = repo.get_vault_view(user_a)
        assert view_renamed.vault_hash != view_approved.vault_hash
    finally:
        storage.close()


def test_delete_source_updates_provenance_without_crashing(tmp_path):
    storage, user_a, _ = _make_storage_and_users(tmp_path)
    try:
        repo = storage.vault
        src = repo.create_source(user_a, "Old Resume", raw_text="Built microservices")
        entry = repo.create_entry(
            user_a, VaultEntryCreate(kind="work", title="SWE", organization="Acme")
        )
        resume_fact = repo.merge_imported_claim(
            user_a,
            entry_id=entry.id,
            kind="bullet",
            value_text="Built microservices in Python",
            vault_source_id=src.id,
            quote_text="Built microservices in Python",
            block_index=3,
        )
        repo.apply_decision(user_a, resume_fact.id, VaultDecisionRequest(action="approve"))
        manual_fact = repo.create_manual_fact(
            user_a,
            VaultFactCreate(entry_id=entry.id, kind="skill", value_text="PostgreSQL"),
        )

        assert repo.delete_source(user_a, src.id) is True
        assert repo.get_source(user_a, src.id) is None

        view = repo.get_vault_view(user_a)
        snap = repo.get_approved_snapshot(user_a)
        assert view.sources == []
        assert len(snap.facts) == 2

        loaded_resume_fact = repo.get_fact(user_a, resume_fact.id)
        assert loaded_resume_fact is not None
        assert loaded_resume_fact.alternatives[0].sources[0].vault_source_id is None

        loaded_manual_fact = repo.get_fact(user_a, manual_fact.id)
        assert loaded_manual_fact is not None
        assert loaded_manual_fact.status == "approved"
        assert loaded_manual_fact.alternatives[0].sources[0].source_kind == "manual"
    finally:
        storage.close()


def test_apply_decision_and_approve_batch_rules(tmp_path):
    storage, user_a, _ = _make_storage_and_users(tmp_path)
    try:
        repo = storage.vault
        pending_a = repo.merge_imported_claim(
            user_a, None, "skill", "Docker", None, "Docker", None
        )
        pending_b = repo.merge_imported_claim(
            user_a, None, "skill", "Kubernetes", None, "Kubernetes", None
        )
        other_fact = repo.merge_imported_claim(
            user_a, None, "skill", "Terraform", None, "Terraform", None
        )
        conflicted = repo.merge_imported_claim(
            user_a, None, "metric", "Saved 10 hours weekly", None, "Saved 10 hours weekly", None
        )
        conflicted = repo.merge_imported_claim(
            user_a, None, "metric", "Saved 15 hours weekly", None, "Saved 15 hours weekly", None
        )
        assert conflicted.status == "conflicted"

        # Resolving with another fact's alternative_id fails closed.
        foreign_alt_id = other_fact.alternatives[0].id
        with pytest.raises(ValueError):
            repo.apply_decision(
                user_a,
                conflicted.id,
                VaultDecisionRequest(action="resolve", alternative_id=foreign_alt_id),
            )

        # Exclude and restore a conflicted fact preserves conflicted status.
        excluded = repo.apply_decision(
            user_a,
            conflicted.id,
            VaultDecisionRequest(action="exclude", exclusion_note="Verify number"),
        )
        assert excluded is not None and excluded.status == "excluded"
        assert excluded.exclusion_note == "Verify number"
        restored = repo.apply_decision(
            user_a, conflicted.id, VaultDecisionRequest(action="restore")
        )
        assert restored is not None and restored.status == "conflicted"
        assert restored.exclusion_note is None

        # Selective approve_batch approves only specified pending facts.
        count = repo.approve_batch(user_a, [pending_a.id, conflicted.id])
        assert count == 1
        assert repo.get_fact(user_a, pending_a.id).status == "approved"
        assert repo.get_fact(user_a, pending_b.id).status == "pending"
        assert repo.get_fact(user_a, conflicted.id).status == "conflicted"

        # Unscoped approve_batch approves remaining pending facts only.
        assert repo.approve_batch(user_a) == 2
        assert repo.get_fact(user_a, pending_b.id).status == "approved"
        assert repo.get_fact(user_a, other_fact.id).status == "approved"
        assert repo.get_fact(user_a, conflicted.id).status == "conflicted"
    finally:
        storage.close()


def test_create_source_rejects_foreign_or_missing_attachment_id(tmp_path):
    storage, user_a, user_b = _make_storage_and_users(tmp_path)
    try:
        repo = storage.vault
        att_a = storage.create_attachment(
            user_id=user_a,
            storage_backend="local",
            object_key="resumes/alice.pdf",
            original_filename="alice.pdf",
            content_type="application/pdf",
            size_bytes=123,
        )

        # User A can attach their own attachment.
        own_source = repo.create_source(user_a, "Alice PDF", attachment_id=att_a.id)
        assert own_source.attachment_id == att_a.id

        # User B cannot reference User A's attachment.
        with pytest.raises(ValueError, match="Attachment not found for user."):
            repo.create_source(user_b, "Hijacked PDF", attachment_id=att_a.id)

        # Non-existent attachment IDs are rejected.
        with pytest.raises(ValueError, match="Attachment not found for user."):
            repo.create_source(user_a, "Missing PDF", attachment_id="att-does-not-exist")
    finally:
        storage.close()


def test_merge_entries_skips_superseded_pre_edit_alternatives(tmp_path):
    storage, user_a, _ = _make_storage_and_users(tmp_path)
    try:
        repo = storage.vault
        src = repo.create_source(user_a, "Resume 1")
        target = repo.create_entry(
            user_a, VaultEntryCreate(kind="work", title="SWE", organization="Acme Corp")
        )
        source = repo.create_entry(
            user_a, VaultEntryCreate(kind="internship", title="Intern", organization="Acme")
        )

        target_fact = repo.create_manual_fact(
            user_a,
            VaultFactCreate(
                entry_id=target.id,
                kind="bullet",
                value_text="Built gRPC APIs in Go",
                quote_text="Target quote",
            ),
        )
        assert target_fact.status == "approved"

        # Import an older claim in source, then edit it to match target's fact.
        src_fact = repo.merge_imported_claim(
            user_a,
            entry_id=source.id,
            kind="bullet",
            value_text="Built REST APIs in Java",
            vault_source_id=src.id,
            quote_text="Old resume quote",
        )
        edited_src_fact = repo.update_manual_fact(
            user_a,
            src_fact.id,
            VaultFactUpdate(value_text="Built gRPC APIs in Go", quote_text="Edited source quote"),
        )
        assert edited_src_fact is not None
        assert len(edited_src_fact.alternatives) == 2

        merged_entry = repo.merge_entries(user_a, source.id, target.id)
        assert merged_entry.id == target.id
        assert repo.get_entry(user_a, source.id) is None

        refreshed = repo.get_fact(user_a, target_fact.id)
        assert refreshed is not None
        assert refreshed.status == "approved"
        assert refreshed.chosen_alternative_id == target_fact.chosen_alternative_id
        assert len(refreshed.alternatives) == 1
        assert refreshed.alternatives[0].value_text == "Built gRPC APIs in Go"
        quotes = {s.quote_text for s in refreshed.alternatives[0].sources}
        assert quotes == {"Target quote", "Edited source quote"}
    finally:
        storage.close()


def test_postgres_mutations_lock_user_row_for_update(monkeypatch):
    from contextlib import contextmanager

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

    repo = VaultRepository(FakeEngine())
    lock_sql = "SELECT id FROM users WHERE id = %s FOR UPDATE"

    # merge_imported_claim
    executed.clear()
    with pytest.raises(RuntimeError):
        repo.merge_imported_claim("user-1", None, "skill", "Python")
    assert executed[0] == (lock_sql, ("user-1",))

    # create_manual_fact
    executed.clear()
    with pytest.raises(RuntimeError):
        repo.create_manual_fact("user-1", VaultFactCreate(kind="skill", value_text="Go"))
    assert executed[0] == (lock_sql, ("user-1",))

    # update_manual_fact
    executed.clear()
    assert repo.update_manual_fact("user-1", "fact-1", VaultFactUpdate(value_text="Rust")) is None
    assert executed[0] == (lock_sql, ("user-1",))

    # merge_entries
    executed.clear()
    with pytest.raises(ValueError, match="Source or target entry not found."):
        repo.merge_entries("user-1", "e1", "e2")
    assert executed[0] == (lock_sql, ("user-1",))

    # apply_decision
    executed.clear()
    assert repo.apply_decision("user-1", "fact-1", VaultDecisionRequest(action="approve")) is None
    assert executed[0] == (lock_sql, ("user-1",))


def test_merge_entries_preserves_edited_conflicted_dedup_key_and_alternatives(tmp_path):
    storage, user_a, _ = _make_storage_and_users(tmp_path)
    try:
        repo = storage.vault
        src1 = repo.create_source(user_a, "Resume 1")
        src2 = repo.create_source(user_a, "Resume 2")

        target = repo.create_entry(
            user_a, VaultEntryCreate(kind="work", title="SWE", organization="Acme Corp")
        )
        source = repo.create_entry(
            user_a, VaultEntryCreate(kind="internship", title="Intern", organization="Acme")
        )

        # Import initial claim on source, edit it, then trigger a conflict on the edited key.
        src_fact = repo.merge_imported_claim(
            user_a,
            entry_id=source.id,
            kind="bullet",
            value_text="Reduced latency by 20%",
            vault_source_id=src1.id,
            quote_text="Reduced latency by 20%",
        )
        edited = repo.update_manual_fact(
            user_a,
            src_fact.id,
            VaultFactUpdate(value_text="Cut API latency by 25%", quote_text="User edited"),
        )
        assert edited is not None
        expected_source_key = compute_dedup_key("bullet", source.id, "Cut API latency by 25%")
        assert edited.dedup_key == expected_source_key

        conflicted = repo.merge_imported_claim(
            user_a,
            entry_id=source.id,
            kind="bullet",
            value_text="Cut API latency by 40%",
            vault_source_id=src2.id,
            quote_text="Cut API latency by 40%",
        )
        assert conflicted.status == "conflicted"
        assert conflicted.chosen_alternative_id is None
        assert conflicted.dedup_key == expected_source_key

        merged = repo.merge_entries(user_a, source.id, target.id)
        assert merged.id == target.id

        moved = repo.get_fact(user_a, src_fact.id)
        assert moved is not None
        assert moved.entry_id == target.id
        expected_target_key = compute_dedup_key("bullet", target.id, "Cut API latency by 25%")
        assert moved.dedup_key == expected_target_key
        assert moved.status == "conflicted"
        assert moved.chosen_alternative_id is None
        alt_values = {alt.value_text for alt in moved.alternatives}
        assert "Cut API latency by 25%" in alt_values
        assert "Cut API latency by 40%" in alt_values
        assert moved.dedup_key != compute_dedup_key("bullet", target.id, "Reduced latency by 20%")
    finally:
        storage.close()

