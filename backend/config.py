import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Set


class InsecureSecretError(ValueError):
    """Raised when application secrets do not meet production security standards."""
    pass


INSECURE_DEFAULT_SECRETS: Set[str] = {
    "jobhelperguru-super-secret-dev-jwt-key-2026",
    "jobhelperguru-default-secret-salt-2026",
    "secret",
    "changeme",
    "default",
    "password",
}

DEFAULT_ALLOWED_AI_HOSTS: List[str] = [
    "generativelanguage.googleapis.com",
    "api.openai.com",
    "api.anthropic.com",
    "openrouter.ai",
    "api.deepseek.com",
    "api.groq.com",
    "api.together.xyz",
    "api.tokenrouter.com",
    "integrate.api.nvidia.com",
    "api.experientiallabs.ai",
]

DEFAULT_LOCAL_AI_HOSTS: List[str] = [
    "localhost",
    "127.0.0.1",
]


@dataclass
class AppConfig:
    app_mode: str = "production"  # production, local, test
    app_url: str = "http://localhost:5173"
    jwt_secret_key: str = ""
    encryption_secret: str = ""
    google_client_id: Optional[str] = None
    allowed_provider_hosts: List[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_AI_HOSTS))
    local_ai_hosts: List[str] = field(default_factory=lambda: list(DEFAULT_LOCAL_AI_HOSTS))
    max_request_body_bytes: int = 10 * 1024 * 1024  # 10 MB
    require_email_verification: bool = False
    trust_proxy_headers: bool = False
    smtp_host: Optional[str] = None
    smtp_port: int = 587
    smtp_user: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_from: Optional[str] = None
    brevo_api_key: Optional[str] = None
    brevo_sender_email: Optional[str] = None
    brevo_sender_name: Optional[str] = "JobHelperGuru"
    demo_ai_base_url: str = "https://api.experientiallabs.ai/v1"
    demo_ai_model: str = "gpt-6-luna"
    demo_ai_api_key: str = ""
    demo_ai_backup_base_url: str = "https://api.tokenrouter.com/v1"
    demo_ai_backup_model: str = "deepseek/deepseek-v4.1-flash-1214-free"
    demo_ai_backup_api_key: str = ""



def _get_or_create_local_secrets(secrets_dir: Optional[str] = None) -> dict:
    target_dir = Path(secrets_dir or "data").resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    secrets_file = target_dir / ".local_secrets.json"

    if secrets_file.exists():
        try:
            data = json.loads(secrets_file.read_text(encoding="utf-8"))
            if data.get("jwt_secret_key") and data.get("encryption_secret"):
                return data
        except Exception:
            pass

    # Generate persistent random 32-byte secrets for local developer machine
    generated = {
        "jwt_secret_key": secrets.token_urlsafe(32),
        "encryption_secret": secrets.token_urlsafe(32),
    }
    secrets_file.write_text(json.dumps(generated, indent=2), encoding="utf-8")
    return generated


def load_config() -> AppConfig:
    """
    Loads application configuration based on APP_MODE.
    Defaults to production if APP_MODE is unset or invalid.
    Fails closed on missing or insecure secrets in production.
    """
    raw_mode = (os.getenv("APP_MODE") or os.getenv("ENVIRONMENT") or "production").strip().lower()
    if raw_mode not in ("production", "local", "test"):
        raw_mode = "production"

    app_url = os.getenv("APP_URL") or os.getenv("PUBLIC_APP_URL") or "http://localhost:5173"
    google_client_id = os.getenv("GOOGLE_CLIENT_ID")

    custom_ai_hosts_raw = os.getenv("ALLOWED_AI_HOSTS")
    if custom_ai_hosts_raw:
        custom_hosts = [h.strip() for h in custom_ai_hosts_raw.split(",") if h.strip()]
        allowed_hosts = sorted(list(set(DEFAULT_ALLOWED_AI_HOSTS + custom_hosts)))
    else:
        allowed_hosts = list(DEFAULT_ALLOWED_AI_HOSTS)

    req_email = os.getenv("REQUIRE_EMAIL_VERIFICATION", "false").lower() in ("true", "1", "yes")

    # Proxy headers configuration
    trust_proxies_env = os.getenv("TRUST_PROXY_HEADERS")
    if trust_proxies_env is not None:
        trust_proxies = trust_proxies_env.strip().lower() in ("true", "1", "yes")
    else:
        # Auto-enable in production or when running on Render/cloud platforms
        trust_proxies = (raw_mode == "production") or bool(os.getenv("RENDER"))

    # SMTP configuration
    smtp_host = os.getenv("SMTP_HOST")
    smtp_port = int(os.getenv("SMTP_PORT", "587")) if os.getenv("SMTP_PORT") else 587
    smtp_user = os.getenv("SMTP_USER")
    smtp_password = os.getenv("SMTP_PASSWORD")
    smtp_from = os.getenv("SMTP_FROM") or os.getenv("SMTP_USER")

    # Brevo configuration
    brevo_api_key = os.getenv("BREVO_API_KEY")
    brevo_sender_email = os.getenv("BREVO_SENDER_EMAIL")
    brevo_sender_name = os.getenv("BREVO_SENDER_NAME") or "JobHelperGuru"

    # Server-side Demo AI provider chain
    demo_ai_base_url = (os.getenv("DEMO_AI_BASE_URL") or "").strip() or "https://api.experientiallabs.ai/v1"
    demo_ai_model = (os.getenv("DEMO_AI_MODEL") or "").strip() or "gpt-6-luna"
    demo_ai_api_key = (os.getenv("DEMO_AI_API_KEY") or "").strip()
    demo_ai_backup_base_url = (os.getenv("DEMO_AI_BACKUP_BASE_URL") or "").strip() or "https://api.tokenrouter.com/v1"
    demo_ai_backup_model = (os.getenv("DEMO_AI_BACKUP_MODEL") or "").strip() or "deepseek/deepseek-v4.1-flash-1214-free"
    demo_ai_backup_api_key = (os.getenv("DEMO_AI_BACKUP_API_KEY") or "").strip()

    if raw_mode == "production":
        jwt_key = (os.getenv("JWT_SECRET_KEY") or "").strip()
        if not jwt_key:
            raise InsecureSecretError("Production configuration error: JWT_SECRET_KEY must be set in environment.")
        if jwt_key in INSECURE_DEFAULT_SECRETS:
            raise InsecureSecretError("Production configuration error: JWT_SECRET_KEY is set to an insecure default secret.")
        if len(jwt_key) < 32:
            raise InsecureSecretError(f"Production configuration error: JWT_SECRET_KEY must be at least 32 characters (got {len(jwt_key)}).")

        enc_key = (os.getenv("SETTINGS_ENCRYPTION_KEY") or os.getenv("SECRET_KEY") or "").strip()
        if not enc_key:
            raise InsecureSecretError("Production configuration error: SETTINGS_ENCRYPTION_KEY must be set in environment.")
        if enc_key in INSECURE_DEFAULT_SECRETS:
            raise InsecureSecretError("Production configuration error: SETTINGS_ENCRYPTION_KEY is set to an insecure default secret.")
        if len(enc_key) < 32:
            raise InsecureSecretError(f"Production configuration error: SETTINGS_ENCRYPTION_KEY must be at least 32 characters (got {len(enc_key)}).")

        return AppConfig(
            app_mode="production",
            app_url=app_url,
            jwt_secret_key=jwt_key,
            encryption_secret=enc_key,
            google_client_id=google_client_id,
            allowed_provider_hosts=allowed_hosts,
            local_ai_hosts=[],  # Local AI loopback hosts disabled in production
            require_email_verification=req_email,
            trust_proxy_headers=trust_proxies,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            smtp_from=smtp_from,
            brevo_api_key=brevo_api_key,
            brevo_sender_email=brevo_sender_email,
            brevo_sender_name=brevo_sender_name,
            demo_ai_base_url=demo_ai_base_url,
            demo_ai_model=demo_ai_model,
            demo_ai_api_key=demo_ai_api_key,
            demo_ai_backup_base_url=demo_ai_backup_base_url,
            demo_ai_backup_model=demo_ai_backup_model,
            demo_ai_backup_api_key=demo_ai_backup_api_key,
        )

    elif raw_mode == "local":
        local_secrets = _get_or_create_local_secrets(os.getenv("LOCAL_SECRETS_DIR"))
        jwt_key = os.getenv("JWT_SECRET_KEY") or local_secrets["jwt_secret_key"]
        enc_key = os.getenv("SETTINGS_ENCRYPTION_KEY") or os.getenv("SECRET_KEY") or local_secrets["encryption_secret"]

        return AppConfig(
            app_mode="local",
            app_url=app_url,
            jwt_secret_key=jwt_key,
            encryption_secret=enc_key,
            google_client_id=google_client_id,
            allowed_provider_hosts=allowed_hosts,
            local_ai_hosts=list(DEFAULT_LOCAL_AI_HOSTS),
            require_email_verification=req_email,
            trust_proxy_headers=trust_proxies,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            smtp_from=smtp_from,
            brevo_api_key=brevo_api_key,
            brevo_sender_email=brevo_sender_email,
            brevo_sender_name=brevo_sender_name,
            demo_ai_base_url=demo_ai_base_url,
            demo_ai_model=demo_ai_model,
            demo_ai_api_key=demo_ai_api_key,
            demo_ai_backup_base_url=demo_ai_backup_base_url,
            demo_ai_backup_model=demo_ai_backup_model,
            demo_ai_backup_api_key=demo_ai_backup_api_key,
        )

    else:  # test mode
        jwt_key = os.getenv("JWT_SECRET_KEY") or "test-jwt-secret-key-for-automated-tests-32chars"
        enc_key = os.getenv("SETTINGS_ENCRYPTION_KEY") or "test-enc-secret-key-for-automated-tests-32chars"

        return AppConfig(
            app_mode="test",
            app_url="http://testserver",
            jwt_secret_key=jwt_key,
            encryption_secret=enc_key,
            google_client_id=google_client_id or "test-google-client-id",
            allowed_provider_hosts=allowed_hosts,
            local_ai_hosts=list(DEFAULT_LOCAL_AI_HOSTS),
            require_email_verification=req_email,
            trust_proxy_headers=trust_proxies,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            smtp_from=smtp_from,
            brevo_api_key=brevo_api_key,
            brevo_sender_email=brevo_sender_email,
            brevo_sender_name=brevo_sender_name,
            demo_ai_base_url=demo_ai_base_url,
            demo_ai_model=demo_ai_model,
            demo_ai_api_key=demo_ai_api_key,
            demo_ai_backup_base_url=demo_ai_backup_base_url,
            demo_ai_backup_model=demo_ai_backup_model,
            demo_ai_backup_api_key=demo_ai_backup_api_key,
        )


