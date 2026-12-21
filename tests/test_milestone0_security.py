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
