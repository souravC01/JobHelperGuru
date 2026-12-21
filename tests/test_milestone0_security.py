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
