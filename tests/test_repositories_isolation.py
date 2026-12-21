import sqlite3
from pathlib import Path

import pytest

from backend.db.engine import DatabaseEngine
from backend.db.migrate import run_migrations
from backend.models import (
    ApplicationCreate,
    ApplicationStatus,
    ProviderProfileCreate,
    ProviderProfileUpdate,
    SettingsUpdate,
)
from backend.repositories import (
    ApplicationsRepository,
    ResumesRepository,
    SettingsRepository,
    canonical_posting_url,
)
from backend.storage import StorageService


def _make_repos(tmp_path):
    db_path = str(tmp_path / "repo_test.db")
    engine = DatabaseEngine(db_path=db_path, force_sqlite=True)
    run_migrations(db_path=db_path)
    settings_repo = SettingsRepository(engine)
    apps_repo = ApplicationsRepository(engine, settings_repo=settings_repo)
    resumes_repo = ResumesRepository(engine)
    return db_path, engine, settings_repo, apps_repo, resumes_repo


@pytest.mark.parametrize("bad_user_id", [None, "", "   "])
def test_repositories_reject_empty_or_none_user_id(tmp_path, bad_user_id):
    _, engine, settings_repo, apps_repo, resumes_repo = _make_repos(tmp_path)
    try:
        # ResumesRepository
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.get_resumes(user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.get_resume("res-1", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.add_resume("Name", "Content", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.update_resume("res-1", name="New", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.delete_resume("res-1", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.count_user_resumes(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.get_user_upload_bytes(bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.reserve_upload_bytes(
                user_id=bad_user_id,
                size_bytes=10,
                max_storage_bytes=1024,
            )
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.finalize_attachment("att-1", "key", "local", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.create_attachment(bad_user_id, "local", "key")
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.get_attachment("att-1", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.get_attachment_by_key("key", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.update_attachment_deletion_state("att-1", "pending", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            resumes_repo.delete_attachment("att-1", user_id=bad_user_id)

        # ApplicationsRepository
        with pytest.raises(ValueError, match="user_id is required"):
            apps_repo.get_applications(user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            apps_repo.get_application("app-1", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            apps_repo.find_existing_application("https://example.com/j", "Co", "Role", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            apps_repo.add_application(ApplicationCreate(company="Co", role="Role"), user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            apps_repo.update_application("app-1", {"notes": "x"}, user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            apps_repo.delete_application("app-1", user_id=bad_user_id)

        # SettingsRepository
        with pytest.raises(ValueError, match="user_id is required"):
            settings_repo.get_settings(user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            settings_repo.update_settings(SettingsUpdate(model_name="m"), user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            settings_repo.get_provider_profiles(user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            settings_repo.create_provider_profile(
                user_id=bad_user_id,
                profile_in=ProviderProfileCreate(
                    name="P",
                    api_base_url="https://api.example.com/v1",
                    model_name="m",
                    api_key="sk-test",
                ),
            )
        with pytest.raises(ValueError, match="user_id is required"):
            settings_repo.get_provider_profile("prof-1", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            settings_repo.get_provider_profile_secret("prof-1", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            settings_repo.update_provider_profile(
                "prof-1", user_id=bad_user_id, updates=ProviderProfileUpdate(name="New")
            )
        with pytest.raises(ValueError, match="user_id is required"):
            settings_repo.activate_provider_profile("prof-1", user_id=bad_user_id)
        with pytest.raises(ValueError, match="user_id is required"):
            settings_repo.delete_provider_profile("prof-1", user_id=bad_user_id)
    finally:
        engine.close()


def test_update_provider_profile_clears_secret_when_base_url_changes(tmp_path):
    _, engine, settings_repo, _, _ = _make_repos(tmp_path)
    try:
        uid = "user-url-change"
        created = settings_repo.create_provider_profile(
            user_id=uid,
            profile_in=ProviderProfileCreate(
                name="Primary",
                api_base_url="https://api.openai.com/v1",
                model_name="gpt-4o",
                api_key="sk-original-secret-1234",
                is_active=True,
            ),
        )
        assert created.has_api_key is True
        assert settings_repo.get_provider_profile_secret(created.id, uid) == "sk-original-secret-1234"

        # Changing only name or model_name preserves the encrypted key.
        renamed = settings_repo.update_provider_profile(
            created.id,
            uid,
            ProviderProfileUpdate(name="Renamed", model_name="gpt-4.1-mini"),
        )
        assert renamed is not None
        assert renamed.has_api_key is True
        assert renamed.key_suffix == "1234"
        assert settings_repo.get_provider_profile_secret(created.id, uid) == "sk-original-secret-1234"

        # Changing api_base_url without a new api_key clears api_key_encrypted and key_suffix.
        redirected = settings_repo.update_provider_profile(
            created.id,
            uid,
            ProviderProfileUpdate(api_base_url="https://evil.example.test/v1"),
        )
        assert redirected is not None
        assert redirected.has_api_key is False
        assert redirected.key_suffix is None
        assert settings_repo.get_provider_profile_secret(created.id, uid) is None
    finally:
        engine.close()


def test_provider_profiles_do_not_mirror_api_key_into_user_settings(tmp_path):
    db_path, engine, settings_repo, _, _ = _make_repos(tmp_path)
    try:
        uid = "user-no-mirror"
        p1 = settings_repo.create_provider_profile(
            user_id=uid,
            profile_in=ProviderProfileCreate(
                name="Profile 1",
                api_base_url="https://api.openai.com/v1",
                model_name="gpt-4o",
                api_key="sk-profile-one-1111",
                is_active=True,
            ),
        )
        p2 = settings_repo.create_provider_profile(
            user_id=uid,
            profile_in=ProviderProfileCreate(
                name="Profile 2",
                api_base_url="https://api.groq.com/openai/v1",
                model_name="llama-3.3-70b",
                api_key="gsk-profile-two-2222",
                is_active=False,
            ),
        )
        settings_repo.activate_provider_profile(p2.id, uid)
        settings_repo.update_provider_profile(p1.id, uid, ProviderProfileUpdate(name="Profile 1 Updated"))

        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT key FROM user_settings WHERE user_id = ? AND key IN ('api_key', 'saved_keys')",
                (uid,),
            ).fetchall()
            assert rows == []
        finally:
            conn.close()
    finally:
        engine.close()


def test_update_settings_does_not_persist_computed_fields(tmp_path):
    db_path, engine, settings_repo, _, _ = _make_repos(tmp_path)
    try:
        uid = "user-computed-fields"
        settings_repo.update_settings(
            SettingsUpdate(
                model_name="gemini-2.0-flash",
                default_follow_up_days=10,
                profile_id="prof-should-not-persist",
            ),
            user_id=uid,
        )
        conn = sqlite3.connect(db_path)
        try:
            keys = {
                row[0]
                for row in conn.execute(
                    "SELECT key FROM user_settings WHERE user_id = ?",
                    (uid,),
                ).fetchall()
            }
            assert "has_api_key" not in keys
            assert "key_suffix" not in keys
            assert "profile_id" not in keys
            assert "model_name" in keys
            assert "default_follow_up_days" in keys
        finally:
            conn.close()
    finally:
        engine.close()


def test_application_canonical_url_persisted_and_indexed_dedup(tmp_path):
    db_path, engine, _, apps_repo, _ = _make_repos(tmp_path)
    try:
        uid = "user-canon-url"
        raw_url = "https://Jobs.Example.COM/posting/42/?utm_source=linkedin&ref=share&b=2&a=1"
        expected_canon = canonical_posting_url(raw_url)
        assert expected_canon == "https://jobs.example.com/posting/42?a=1&b=2"

        created = apps_repo.add_application(
            ApplicationCreate(
                company="Example Inc",
                role="Backend Engineer",
                status=ApplicationStatus.WISHLIST,
                url=raw_url,
            ),
            user_id=uid,
        )

        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT canonical_url FROM applications WHERE id = ? AND user_id = ?",
                (created.id, uid),
            ).fetchone()
            assert row is not None
            assert row[0] == expected_canon
        finally:
            conn.close()

        matched = apps_repo.find_existing_application(
            url="https://jobs.example.com/posting/42?a=1&b=2&gclid=xyz",
            company="Different Name",
            role="Different Role",
            user_id=uid,
        )
        assert matched is not None
        assert matched.id == created.id

        # Check query plan uses the (user_id, canonical_url) index.
        conn = sqlite3.connect(db_path)
        try:
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM applications WHERE user_id = ? AND canonical_url = ?",
                (uid, expected_canon),
            ).fetchall()
            plan_text = " ".join(str(r) for r in plan)
            assert "idx_applications_user_canonical_url" in plan_text
        finally:
            conn.close()
    finally:
        engine.close()


def test_storage_facade_is_thin():
    storage_file = Path(__file__).resolve().parents[1] / "backend" / "storage.py"
    line_count = len(storage_file.read_text(encoding="utf-8").splitlines())
    assert line_count <= 350, f"backend/storage.py has {line_count} lines (expected <= 350)"


def test_stale_legacy_api_key_never_shadows_active_profile_or_url_change(tmp_path, monkeypatch):
    from backend import main as backend_main
    from backend.models import Settings
    from backend.services.encryption import encrypt_value

    db_path, engine, settings_repo, _, _ = _make_repos(tmp_path)
    try:
        uid = "user-stale-legacy"
        # Seed stale legacy api_key and saved_keys rows.
        with engine.cursor() as cursor:
            cursor.execute(
                engine.format_sql("INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?)"),
                (uid, "api_key", encrypt_value("sk-stale-legacy-9999")),
            )
            cursor.execute(
                engine.format_sql("INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?)"),
                (uid, "saved_keys", encrypt_value('[{"api_key":"sk-stale-legacy-9999"}]')),
            )

        # Creating an active profile clears stale legacy secret rows.
        profile = settings_repo.create_provider_profile(
            user_id=uid,
            profile_in=ProviderProfileCreate(
                name="Active Profile",
                api_base_url="https://api.openai.com/v1",
                model_name="gpt-4o",
                api_key="sk-active-profile-1111",
                is_active=True,
            ),
        )
        conn = sqlite3.connect(db_path)
        try:
            assert conn.execute(
                "SELECT key FROM user_settings WHERE user_id = ? AND key IN ('api_key', 'saved_keys')",
                (uid,),
            ).fetchall() == []
            # Re-inject a stale legacy row to prove active profile stays authoritative even if present.
            conn.execute(
                "INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?)",
                (uid, "api_key", encrypt_value("sk-stale-shadow-8888")),
            )
            conn.commit()
        finally:
            conn.close()

        # Changing api_base_url without a new api_key clears profile secret and ignores stale legacy row.
        settings_repo.update_provider_profile(
            profile.id,
            uid,
            ProviderProfileUpdate(api_base_url="https://other.example.test/v1"),
        )
        assert settings_repo.get_provider_profile_secret(profile.id, uid) is None
        s = settings_repo.get_settings(user_id=uid)
        assert s.has_api_key is False
        assert s.key_suffix is None
        assert s.api_key == ""

        # Activate clears stale legacy rows as well.
        settings_repo.activate_provider_profile(profile.id, uid)
        conn = sqlite3.connect(db_path)
        try:
            assert conn.execute(
                "SELECT key FROM user_settings WHERE user_id = ? AND key IN ('api_key', 'saved_keys')",
                (uid,),
            ).fetchall() == []
            # Re-inject stale row and verify delete_provider_profile on active profile removes it.
            conn.execute(
                "INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?)",
                (uid, "api_key", encrypt_value("sk-stale-delete-7777")),
            )
            conn.commit()
        finally:
            conn.close()

        settings_repo.delete_provider_profile(profile.id, uid)
        conn = sqlite3.connect(db_path)
        try:
            assert conn.execute(
                "SELECT key FROM user_settings WHERE user_id = ? AND key IN ('api_key', 'saved_keys')",
                (uid,),
            ).fetchall() == []
        finally:
            conn.close()

        # Verify get_ai_engine never falls back to settings.api_key when active_profile_id is set.
        class _FakeStorage:
            def get_settings(self, user_id):
                return Settings(
                    api_base_url="https://other.example.test/v1",
                    api_key="sk-must-not-be-used",
                    model_name="gpt-4o",
                    use_offline_mode=False,
                    active_profile_id="prof-cleared",
                )

            def get_provider_profile_secret(self, profile_id, user_id):
                return None

        monkeypatch.setattr(backend_main, "storage", _FakeStorage())
        ai = backend_main.get_ai_engine(user_id=uid)
        assert not ai.api_key
    finally:
        engine.close()


@pytest.mark.parametrize(
    "bad_updates",
    [
        {"user_id": "attacker"},
        {"id": "other-id"},
        {"created_at": "1999-01-01T00:00:00+00:00"},
        {"date_added": "1999-01-01"},
        {"company = 'x'; --": "y"},
        {"user_id": None},
    ],
)
def test_update_application_rejects_disallowed_columns(tmp_path, bad_updates):
    db_path, engine, _, apps_repo, _ = _make_repos(tmp_path)
    try:
        uid = "user-owner"
        created = apps_repo.add_application(
            ApplicationCreate(company="Safe Co", role="Engineer", status=ApplicationStatus.WISHLIST),
            user_id=uid,
        )
        with pytest.raises(ValueError, match="Disallowed application update field"):
            apps_repo.update_application(created.id, bad_updates, user_id=uid)

        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT id, user_id, company FROM applications WHERE id = ?",
                (created.id,),
            ).fetchone()
            assert row == (created.id, uid, "Safe Co")
        finally:
            conn.close()
    finally:
        engine.close()


def test_post_settings_changing_base_url_cannot_redirect_active_profile_key(two_users):
    from backend import main as backend_main

    client, alpha, _ = two_users
    alpha_user = backend_main.storage.get_user_by_email("alpha@example.test")
    uid = alpha_user["id"] if isinstance(alpha_user, dict) else alpha_user.id

    create_resp = client.post(
        "/api/settings/profiles",
        headers=alpha,
        json={
            "name": "OpenAI Main",
            "api_base_url": "https://api.openai.com/v1",
            "model_name": "gpt-4o",
            "api_key": "sk-active-profile-5555",
            "is_active": True,
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    prof_id = create_resp.json()["id"]

    # Attempting to override api_base_url AND model_name while keeping active_profile_id
    # cannot override the active profile's authoritative URL/model tuple.
    override_resp = client.post(
        "/api/settings",
        headers=alpha,
        json={
            "active_profile_id": prof_id,
            "api_base_url": "https://evil.example.test/v1",
            "model_name": "evil-model",
        },
    )
    assert override_resp.status_code == 200, override_resp.text
    override_body = override_resp.json()
    assert override_body["active_profile_id"] == prof_id
    assert override_body["api_base_url"] == "https://api.openai.com/v1"
    assert override_body["model_name"] == "gpt-4o"
    ai_still_pinned = backend_main.get_ai_engine(user_id=uid)
    assert ai_still_pinned.api_base_url == "https://api.openai.com/v1"
    assert ai_still_pinned.model_name == "gpt-4o"
    assert ai_still_pinned.api_key == "sk-active-profile-5555"

    # Changing api_base_url directly without active_profile_id clears active_profile_id
    # and deactivates the profile so its stored API key cannot be sent to the new URL.
    redirect_resp = client.post(
        "/api/settings",
        headers=alpha,
        json={"api_base_url": "https://evil.example.test/v1"},
    )
    assert redirect_resp.status_code == 200, redirect_resp.text
    redirect_body = redirect_resp.json()
    assert redirect_body["active_profile_id"] is None
    assert redirect_body["has_api_key"] is False
    assert redirect_body["api_base_url"] == "https://evil.example.test/v1"

    prof_after = client.get(f"/api/settings/profiles/{prof_id}", headers=alpha).json()
    assert prof_after["is_active"] is False

    ai_redirected = backend_main.get_ai_engine(user_id=uid)
    assert not ai_redirected.api_key


def test_update_settings_deletes_whitespace_only_api_key(tmp_path):
    db_path, engine, settings_repo, _, _ = _make_repos(tmp_path)
    try:
        uid = "user-blank-key"
        settings_repo.update_settings(SettingsUpdate(api_key="sk-real-key"), user_id=uid)
        settings_repo.update_settings(SettingsUpdate(api_key="   \t  "), user_id=uid)

        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT value FROM user_settings WHERE user_id = ? AND key = 'api_key'",
                (uid,),
            ).fetchall()
            assert rows == []
        finally:
            conn.close()
    finally:
        engine.close()
