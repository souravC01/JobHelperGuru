import pytest
from fastapi.testclient import TestClient

from backend.config import InsecureSecretError, load_config
from backend.main import app
from backend.services import auth_service, encryption


def test_auth_service_fails_closed_in_production_without_jwt_secret(monkeypatch):
    monkeypatch.setenv("APP_MODE", "production")
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", "x" * 40)

    with pytest.raises(InsecureSecretError):
        auth_service._get_jwt_secret()


def test_auth_service_fails_closed_in_production_with_weak_jwt_secret(monkeypatch):
    monkeypatch.setenv("APP_MODE", "production")
    monkeypatch.setenv("JWT_SECRET_KEY", "short")
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", "x" * 40)

    with pytest.raises(InsecureSecretError):
        auth_service._get_jwt_secret()


def test_encryption_fails_closed_in_production_without_key(monkeypatch):
    monkeypatch.setenv("APP_MODE", "production")
    monkeypatch.setenv("JWT_SECRET_KEY", "y" * 40)
    monkeypatch.delenv("SETTINGS_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)

    with pytest.raises(InsecureSecretError):
        encryption._get_raw_key()


def test_encryption_fails_closed_in_production_with_weak_key(monkeypatch):
    monkeypatch.setenv("APP_MODE", "production")
    monkeypatch.setenv("JWT_SECRET_KEY", "y" * 40)
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", "short")
    monkeypatch.delenv("SECRET_KEY", raising=False)

    with pytest.raises(InsecureSecretError):
        encryption._get_raw_key()


def test_logout_revokes_existing_jwt(client):
    reg = client.post(
        "/api/auth/register",
        json={
            "email": "logout-test@example.test",
            "name": "Logout Tester",
            "password": "TestPassword123!",
        },
    )
    assert reg.status_code == 200, reg.text
    token = reg.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    me_before = client.get("/api/auth/me", headers=headers)
    assert me_before.status_code == 200

    logout_res = client.post("/api/auth/logout", headers=headers)
    assert logout_res.status_code == 200
    assert logout_res.json() == {"success": True}

    me_after = client.get("/api/auth/me", headers=headers)
    assert me_after.status_code == 401


def test_demo_ai_config_defaults(monkeypatch):
    for var in (
        "DEMO_AI_BASE_URL",
        "DEMO_AI_MODEL",
        "DEMO_AI_API_KEY",
        "DEMO_AI_BACKUP_BASE_URL",
        "DEMO_AI_BACKUP_MODEL",
        "DEMO_AI_BACKUP_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("APP_MODE", "test")
    cfg = load_config()
    assert cfg.demo_ai_base_url == "https://api.experientiallabs.ai/v1"
    assert cfg.demo_ai_model == "gpt-6-luna"
    assert cfg.demo_ai_api_key == ""
    assert cfg.demo_ai_backup_base_url == "https://api.tokenrouter.com/v1"
    assert cfg.demo_ai_backup_model == "deepseek/deepseek-v4.1-flash-1214-free"
    assert cfg.demo_ai_backup_api_key == ""

    monkeypatch.setenv("DEMO_AI_BASE_URL", "https://primary.example.test/v1")
    monkeypatch.setenv("DEMO_AI_MODEL", "primary-model")
    monkeypatch.setenv("DEMO_AI_API_KEY", "primary-key")
    monkeypatch.setenv("DEMO_AI_BACKUP_BASE_URL", "https://backup.example.test/v1")
    monkeypatch.setenv("DEMO_AI_BACKUP_MODEL", "backup-model")
    monkeypatch.setenv("DEMO_AI_BACKUP_API_KEY", "backup-key")

    cfg_override = load_config()
    assert cfg_override.demo_ai_base_url == "https://primary.example.test/v1"
    assert cfg_override.demo_ai_model == "primary-model"
    assert cfg_override.demo_ai_api_key == "primary-key"
    assert cfg_override.demo_ai_backup_base_url == "https://backup.example.test/v1"
    assert cfg_override.demo_ai_backup_model == "backup-model"
    assert cfg_override.demo_ai_backup_api_key == "backup-key"


def test_startup_lifespan_fails_closed_in_production(monkeypatch):
    monkeypatch.setenv("APP_MODE", "production")
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    monkeypatch.delenv("SETTINGS_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)

    with pytest.raises(InsecureSecretError):
        with TestClient(app):
            pass


def _register_and_save_profile(client, email, api_base_url="https://api.openai.com/v1", api_key="sk-secret-do-not-leak"):
    reg = client.post(
        "/api/auth/register",
        json={
            "email": email,
            "name": "Test AI Security User",
            "password": "TestPassword123!",
        },
    )
    assert reg.status_code == 200, reg.text
    token = reg.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    prof_res = client.post(
        "/api/settings/profiles",
        headers=headers,
        json={
            "name": "Primary OpenAI",
            "api_base_url": api_base_url,
            "model_name": "gpt-4o-mini",
            "api_key": api_key,
            "is_active": True,
        },
    )
    assert prof_res.status_code == 200, prof_res.text
    return headers, prof_res.json()["id"]


def test_test_ai_never_sends_active_key_to_different_base_url(client, monkeypatch):
    headers, _prof_id = _register_and_save_profile(client, "test-ai-no-leak-1@example.test")
    calls = []

    def fail_if_called(self):
        calls.append((self.api_base_url, self.api_key, self.model_name))
        raise AssertionError(f"Outbound AI client must not be initialized: {self.api_base_url}")

    monkeypatch.setattr("backend.services.ai_engine.AIEngine._get_client", fail_if_called)

    res = client.post(
        "/api/settings/test-ai",
        headers=headers,
        json={
            "api_base_url": "https://api.groq.com/openai/v1",
            "model_name": "llama-3.3-70b-versatile",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["success"] is False
    assert "api key" in body["message"].lower()
    assert calls == []


def test_test_ai_rejects_saved_profile_key_when_base_url_changed(client, monkeypatch):
    headers, prof_id = _register_and_save_profile(client, "test-ai-no-leak-2@example.test")
    calls = []

    def fail_if_called(self):
        calls.append((self.api_base_url, self.api_key, self.model_name))
        raise AssertionError(f"Outbound AI client must not be initialized: {self.api_base_url}")

    monkeypatch.setattr("backend.services.ai_engine.AIEngine._get_client", fail_if_called)

    res = client.post(
        "/api/settings/test-ai",
        headers=headers,
        json={
            "profile_id": prof_id,
            "api_base_url": "https://api.groq.com/openai/v1",
            "model_name": "llama-3.3-70b-versatile",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["success"] is False
    assert "api key" in body["message"].lower()
    assert calls == []


def test_test_ai_allows_saved_profile_key_when_base_url_matches(client, monkeypatch):
    from unittest.mock import MagicMock

    headers, prof_id = _register_and_save_profile(
        client,
        "test-ai-same-url@example.test",
        api_base_url="https://api.openai.com/v1",
        api_key="sk-secret-match-ok",
    )
    seen = {}
    mock_msg = MagicMock(content="pong", reasoning_content=None, model_extra={})
    mock_resp = MagicMock(choices=[MagicMock(message=mock_msg)])

    class MockCompletions:
        def create(self, **kwargs):
            return mock_resp

    class MockClient:
        chat = type("Chat", (), {"completions": MockCompletions()})()

    def capture_client(self):
        seen["base_url"] = self.api_base_url
        seen["api_key"] = self.api_key
        return MockClient()

    monkeypatch.setattr("backend.services.ai_engine.AIEngine._get_client", capture_client)

    res = client.post(
        "/api/settings/test-ai",
        headers=headers,
        json={
            "profile_id": prof_id,
            "api_base_url": " HTTPS://api.openai.com/v1/ ",
            "model_name": "gpt-4o-mini",
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["success"] is True
    assert seen["api_key"] == "sk-secret-match-ok"


def test_get_client_ip_ignores_spoofed_leftmost_xff():
    from starlette.requests import Request
    from backend.services.rate_limiter import get_client_ip

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/health",
        "headers": [(b"x-forwarded-for", b"1.2.3.4, 203.0.113.50")],
        "client": ("10.0.0.1", 12345),
    }
    req = Request(scope)
    assert get_client_ip(req, trust_proxy_headers=True) == "203.0.113.50"
    assert get_client_ip(req, trust_proxy_headers=False) == "10.0.0.1"


def test_rate_limiter_postgres_does_not_hold_python_lock():
    from contextlib import contextmanager
    from backend.services.rate_limiter import RateLimiter

    lock_was_held_during_query = []

    class FakeCursor:
        def execute(self, sql, params=None):
            lock_was_held_during_query.append(limiter._lock.locked())

        def fetchone(self):
            return {"count": 0, "reset_at": 9999999999.0}

    class FakeStorage:
        is_postgres = True

        @contextmanager
        def _get_cursor(self):
            yield FakeCursor()

    limiter = RateLimiter(FakeStorage())
    allowed, remaining, retry_after = limiter.check(
        bucket="pg_test",
        subject="user_1",
        limit=5,
        window_seconds=60,
        now_epoch=1000.0,
    )
    assert allowed is True
    assert remaining == 4
    assert retry_after == 0.0
    assert lock_was_held_during_query
    assert not any(lock_was_held_during_query)


def test_analyze_job_rejects_http_error_text_without_calling_ai(client, monkeypatch):
    from backend import main as backend_main
    from backend.models import ScrapedJob
    from backend.services.ai_engine import AIEngine

    def fake_scrape_url(url, timeout=15):
        return ScrapedJob(
            title="",
            raw_text="Server returned HTTP 403. Please paste the job description text directly.",
            source_url=url,
        )

    def fail_ai(self, text, source_url=""):
        raise AssertionError("AI must not be called on scraper HTTP errors")

    monkeypatch.setattr(backend_main.scraper, "scrape_url", fake_scrape_url)
    monkeypatch.setattr(AIEngine, "analyze_job", fail_ai)

    res = client.post("/api/jobs/analyze", json={"url": "https://example.com/job"})
    assert res.status_code == 400, res.text


def test_add_application_applied_returns_auto_computed_dates(client):
    import re
    from backend import main as backend_main

    reg = client.post(
        "/api/auth/register",
        json={
            "email": "app-dates-test@example.test",
            "name": "Dates Tester",
            "password": "TestPassword123!",
        },
    )
    assert reg.status_code == 200, reg.text
    token = reg.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    res = client.post(
        "/api/applications",
        headers=headers,
        json={"company": "Acme", "role": "SWE", "status": "Applied"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", body["application_date"] or "")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", body["follow_up_date"] or "")

    stored = backend_main.storage.get_application(body["id"], user_id=reg.json()["user"]["id"])
    assert stored is not None
    assert body["application_date"] == stored.application_date
    assert body["follow_up_date"] == stored.follow_up_date


def test_patch_resume_enforces_max_extracted_chars(client):
    from backend.services.document_parser import MAX_EXTRACTED_CHARS

    reg = client.post(
        "/api/auth/register",
        json={
            "email": "patch-limit-test@example.test",
            "name": "Patch Limit Tester",
            "password": "TestPassword123!",
        },
    )
    assert reg.status_code == 200, reg.text
    headers = {"Authorization": f"Bearer {reg.json()['token']}"}

    create_res = client.post(
        "/api/resumes",
        headers=headers,
        json={"name": "Small Resume", "content": "Python developer"},
    )
    assert create_res.status_code == 200, create_res.text
    resume_id = create_res.json()["id"]

    patch_res = client.patch(
        f"/api/resumes/{resume_id}",
        headers=headers,
        json={"content": "a" * (MAX_EXTRACTED_CHARS + 1)},
    )
    assert patch_res.status_code == 400, patch_res.text


def test_extract_raw_content_handles_empty_string_with_reasoning():
    from unittest.mock import MagicMock
    from backend.services.ai_engine import extract_raw_content_from_response

    msg = MagicMock(content="", reasoning_content='{"ok": true}', model_extra={})
    resp = MagicMock(choices=[MagicMock(message=msg)])
    assert extract_raw_content_from_response(resp) == '{"ok": true}'


def test_scraper_passes_browser_headers_and_extracts_once(monkeypatch):
    import socket
    from backend.services.scraper import ScraperService

    scraper = ScraperService()
    captured_headers = {}
    json_ld_calls = 0

    class FakeResponse:
        status_code = 200
        text = (
            "<html><head><title>Backend Engineer</title></head>"
            "<body><h1>Backend Engineer</h1>"
            "<p>Build reliable backend services with Python, FastAPI, PostgreSQL, and Docker in a collaborative engineering environment.</p>"
            "</body></html>"
        )

    def fake_get(url, *args, **kwargs):
        captured_headers.update(kwargs.get("headers") or {})
        return FakeResponse()

    orig_json_ld = scraper._try_extract_json_ld

    def spy_json_ld(html, source_url=""):
        nonlocal json_ld_calls
        json_ld_calls += 1
        return orig_json_ld(html, source_url=source_url)

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    monkeypatch.setattr(scraper.safe_client, "get", fake_get)
    monkeypatch.setattr(scraper, "_try_extract_json_ld", spy_json_ld)

    job = scraper.scrape_url("https://example.com/job")
    assert "Backend Engineer" in job.title
    assert json_ld_calls == 1
    assert "Mozilla/5.0" in captured_headers.get("User-Agent", "")


def test_rate_limiter_postgres_retries_when_row_deleted_by_cleanup():
    from contextlib import contextmanager
    from backend.services.rate_limiter import RateLimiter

    fetch_results = [None, {"count": 0, "reset_at": 1060.0}]
    executed_sql = []
    lock_was_held = []

    class FakeCursor:
        def execute(self, sql, params=None):
            executed_sql.append(" ".join(sql.split()))
            lock_was_held.append(limiter._lock.locked())

        def fetchone(self):
            return fetch_results.pop(0)

    class FakeStorage:
        is_postgres = True

        @contextmanager
        def _get_cursor(self):
            yield FakeCursor()

    limiter = RateLimiter(FakeStorage())
    allowed, remaining, retry_after = limiter.check(
        bucket="pg_race",
        subject="user_1",
        limit=5,
        window_seconds=60,
        now_epoch=1000.0,
    )
    assert allowed is True
    assert remaining == 4
    assert retry_after == 0.0
    assert fetch_results == []
    assert not any(lock_was_held)
    assert sum("INSERT INTO rate_limits" in s for s in executed_sql) == 2
    assert sum("FOR UPDATE" in s for s in executed_sql) == 2
    assert sum("UPDATE rate_limits SET count = 1" in s for s in executed_sql) == 1


def test_decode_access_token_propagates_insecure_secret_error(monkeypatch):
    monkeypatch.setenv("APP_MODE", "production")
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", "x" * 40)

    with pytest.raises(InsecureSecretError):
        auth_service.decode_access_token("any.jwt.token")


def test_decrypt_value_propagates_insecure_secret_error(monkeypatch):
    monkeypatch.setenv("APP_MODE", "production")
    monkeypatch.setenv("JWT_SECRET_KEY", "y" * 40)
    monkeypatch.delenv("SETTINGS_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)

    with pytest.raises(InsecureSecretError):
        encryption.decrypt_value("v1:fake")


def test_config_strips_whitespace_secrets_and_ignores_render_env(monkeypatch, tmp_path):
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("JWT_SECRET_KEY", "   ")
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", "   ")
    monkeypatch.delenv("SECRET_KEY", raising=False)

    monkeypatch.setenv("APP_MODE", "test")
    test_cfg = load_config()
    assert test_cfg.jwt_secret_key == "test-jwt-secret-key-for-automated-tests-32chars"
    assert test_cfg.encryption_secret == "test-enc-secret-key-for-automated-tests-32chars"
    assert test_cfg.trust_proxy_headers is False

    monkeypatch.setenv("APP_MODE", "local")
    monkeypatch.setenv("LOCAL_SECRETS_DIR", str(tmp_path))
    local_cfg = load_config()
    assert len(local_cfg.jwt_secret_key) >= 32
    assert len(local_cfg.encryption_secret) >= 32
    assert local_cfg.trust_proxy_headers is False

