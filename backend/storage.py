from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

load_dotenv(override=False)

from backend.db.engine import DatabaseEngine  # noqa: E402
from backend.db.migrate import run_migrations  # noqa: E402
from backend.models import (  # noqa: E402
    Application,
    ApplicationCreate,
    ApplicationUpdate,
    ProviderProfileCreate,
    ProviderProfileMetadata,
    ProviderProfileUpdate,
    Resume,
    ResumeAttachment,
    Settings,
    SettingsUpdate,
    User,
)
from backend.repositories import (  # noqa: E402
    TRACKING_QUERY_PARAMS,
    ApplicationsRepository,
    JobsRepository,
    ResumesRepository,
    SettingsRepository,
    TailorRepository,
    UsersRepository,
    VaultRepository,
    canonical_posting_url,
)

__all__ = ["TRACKING_QUERY_PARAMS", "canonical_posting_url", "StorageService"]


class StorageService:
    """Thin facade coordinating DatabaseEngine, Alembic migrations, and repositories."""

    def __init__(
        self,
        db_path: str = "data/tracker.db",
        force_sqlite: bool = False,
        database_url: Optional[str] = None,
    ):
        self.engine = DatabaseEngine(
            db_path=db_path, force_sqlite=force_sqlite, database_url=database_url
        )
        try:
            if self.engine.is_postgres:
                run_migrations(database_url=self.engine.database_url)
            else:
                run_migrations(db_path=self.engine.db_path)
        except Exception:
            self.engine.close()
            raise

        self.users = UsersRepository(self.engine)
        self.settings_repo = SettingsRepository(self.engine)
        self.applications = ApplicationsRepository(self.engine, settings_repo=self.settings_repo)
        self.resumes_repo = ResumesRepository(self.engine)
        self.vault = VaultRepository(self.engine)
        self.jobs = JobsRepository(self.engine)
        self.tailor = TailorRepository(self.engine)

    @property
    def is_postgres(self) -> bool:
        return self.engine.is_postgres

    @property
    def db_path(self) -> Optional[str]:
        return self.engine.db_path

    @property
    def database_url(self) -> Optional[str]:
        return self.engine.database_url

    @property
    def pool(self) -> Any:
        return self.engine.pool

    def _get_cursor(self):
        return self.engine.cursor()

    def _get_immediate_cursor(self):
        return self.engine.immediate_cursor()

    def _format_sql(self, sql: str) -> str:
        return self.engine.format_sql(sql)

    def close(self) -> None:
        self.engine.close()

    # --- Users & Auth Tokens ---
    def create_user(
        self, email: str, hashed_password: Optional[str], name: str,
        avatar_url: Optional[str] = None, provider: str = "email",
        email_verified: bool = False, session_version: int = 1,
        google_sub: Optional[str] = None,
    ) -> User:
        return self.users.create_user(
            email=email, hashed_password=hashed_password, name=name,
            avatar_url=avatar_url, provider=provider, email_verified=email_verified,
            session_version=session_version, google_sub=google_sub,
        )

    def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        return self.users.get_user_by_email(email)

    def get_user_by_id(self, user_id: str) -> Optional[User]:
        return self.users.get_user_by_id(user_id)

    def get_user_by_google_sub(self, google_sub: str) -> Optional[Dict[str, Any]]:
        return self.users.get_user_by_google_sub(google_sub)

    def update_user_verification(self, user_id: str, verified: bool = True) -> None:
        self.users.update_user_verification(user_id, verified=verified)

    def update_user_password(
        self, user_id: str, hashed_password: Optional[str], increment_session: bool = True
    ) -> None:
        self.users.update_user_password(user_id, hashed_password, increment_session=increment_session)

    def link_google_identity(
        self, user_id: str, google_sub: str, clear_password: bool = False, verify_email: bool = True
    ) -> None:
        self.users.link_google_identity(
            user_id, google_sub, clear_password=clear_password, verify_email=verify_email
        )

    def increment_user_session_version(self, user_id: str) -> int:
        return self.users.increment_user_session_version(user_id)

    def create_auth_token(
        self, user_id: str, token_hash: str, token_type: str, expires_at: str
    ) -> str:
        return self.users.create_auth_token(user_id, token_hash, token_type, expires_at)

    def get_auth_token(self, token_hash: str, token_type: str) -> Optional[Dict[str, Any]]:
        return self.users.get_auth_token(token_hash, token_type)

    def consume_auth_token(self, token_id: str) -> bool:
        return self.users.consume_auth_token(token_id)

    def consume_reset_token_and_update_password(
        self, token_hash: str, new_hashed_password: str
    ) -> Optional[str]:
        return self.users.consume_reset_token_and_update_password(token_hash, new_hashed_password)

    def consume_verify_token_and_verify_user(self, token_hash: str) -> Optional[str]:
        return self.users.consume_verify_token_and_verify_user(token_hash)

    def invalidate_prior_auth_tokens(self, user_id: str, token_type: str) -> None:
        self.users.invalidate_prior_auth_tokens(user_id, token_type)

    # --- Resumes & Attachments ---
    def add_resume(
        self, name: str, content: str, file_key: Optional[str] = None,
        user_id: Optional[str] = None, attachment_id: Optional[str] = None,
        max_resumes: Optional[int] = None,
    ) -> Resume:
        if user_id is None:
            return self.resumes_repo.add_resume_unscoped(
                name, content, file_key=file_key, attachment_id=attachment_id
            )
        return self.resumes_repo.add_resume(
            name, content, file_key=file_key, user_id=user_id,
            attachment_id=attachment_id, max_resumes=max_resumes,
        )

    def get_resumes(self, user_id: Optional[str] = None) -> List[Resume]:
        if user_id is None:
            return self.resumes_repo.list_resumes_unscoped()
        return self.resumes_repo.get_resumes(user_id=user_id)

    def get_resume(self, resume_id: str, user_id: Optional[str] = None) -> Optional[Resume]:
        if user_id is None:
            return self.resumes_repo.get_resume_unscoped(resume_id)
        return self.resumes_repo.get_resume(resume_id, user_id=user_id)

    def update_resume(
        self, resume_id: str, name: Optional[str] = None,
        content: Optional[str] = None, user_id: Optional[str] = None,
    ) -> Optional[Resume]:
        if user_id is None:
            return self.resumes_repo.update_resume_unscoped(resume_id, name=name, content=content)
        return self.resumes_repo.update_resume(resume_id, name=name, content=content, user_id=user_id)

    def delete_resume(self, resume_id: str, user_id: Optional[str] = None) -> bool:
        if user_id is None:
            return self.resumes_repo.delete_resume_unscoped(resume_id)
        return self.resumes_repo.delete_resume(resume_id, user_id=user_id)

    def count_user_resumes(self, user_id: str) -> int:
        return self.resumes_repo.count_user_resumes(user_id)

    def get_user_upload_bytes(self, user_id: str) -> int:
        return self.resumes_repo.get_user_upload_bytes(user_id)

    def reserve_upload_bytes(
        self, user_id: str, size_bytes: int, max_storage_bytes: int,
        max_resumes: Optional[int] = None, original_filename: Optional[str] = None,
        content_type: Optional[str] = None, storage_backend: str = "local",
    ) -> ResumeAttachment:
        return self.resumes_repo.reserve_upload_bytes(
            user_id=user_id, size_bytes=size_bytes, max_storage_bytes=max_storage_bytes,
            max_resumes=max_resumes, original_filename=original_filename,
            content_type=content_type, storage_backend=storage_backend,
        )

    def finalize_attachment(
        self, attachment_id: str, object_key: str, storage_backend: str, user_id: Optional[str] = None
    ) -> None:
        self.resumes_repo.finalize_attachment(attachment_id, object_key, storage_backend, user_id=user_id)

    def create_attachment(
        self, user_id: str, storage_backend: str, object_key: str,
        original_filename: Optional[str] = None, content_type: Optional[str] = None, size_bytes: int = 0,
    ) -> ResumeAttachment:
        return self.resumes_repo.create_attachment(
            user_id=user_id, storage_backend=storage_backend, object_key=object_key,
            original_filename=original_filename, content_type=content_type, size_bytes=size_bytes,
        )

    def get_attachment(self, attachment_id: str, user_id: Optional[str] = None) -> Optional[ResumeAttachment]:
        return self.resumes_repo.get_attachment(attachment_id, user_id=user_id)

    def get_attachment_by_key(self, object_key: str, user_id: Optional[str] = None) -> Optional[ResumeAttachment]:
        return self.resumes_repo.get_attachment_by_key(object_key, user_id=user_id)

    def update_attachment_deletion_state(
        self, attachment_id: str, deletion_state: str, user_id: Optional[str] = None
    ) -> bool:
        return self.resumes_repo.update_attachment_deletion_state(attachment_id, deletion_state, user_id=user_id)

    def delete_attachment(self, attachment_id: str, user_id: Optional[str] = None) -> bool:
        return self.resumes_repo.delete_attachment(attachment_id, user_id=user_id)

    # --- Applications ---
    def find_existing_application(
        self, url: Optional[str], company: str, role: str, user_id: Optional[str] = None
    ) -> Optional[Application]:
        if user_id is None:
            return self.applications.find_existing_application_unscoped(url, company, role)
        return self.applications.find_existing_application(url, company, role, user_id=user_id)

    def add_application(self, app_data: ApplicationCreate, user_id: Optional[str] = None) -> Application:
        if user_id is None:
            return self.applications.add_application_unscoped(app_data)
        return self.applications.add_application(app_data, user_id=user_id)

    def get_applications(self, user_id: Optional[str] = None) -> List[Application]:
        if user_id is None:
            return self.applications.list_applications_unscoped()
        return self.applications.get_applications(user_id=user_id)

    def get_application(self, app_id: str, user_id: Optional[str] = None) -> Optional[Application]:
        if user_id is None:
            return self.applications.get_application_unscoped(app_id)
        return self.applications.get_application(app_id, user_id=user_id)

    def update_application(
        self, app_id: str, updates: Dict[str, Any] | ApplicationUpdate, *, user_id: Optional[str] = None
    ) -> Optional[Application]:
        if user_id is None:
            return self.applications.update_application_unscoped(app_id, updates)
        return self.applications.update_application(app_id, updates, user_id=user_id)

    def delete_application(self, app_id: str, user_id: Optional[str] = None) -> bool:
        if user_id is None:
            return self.applications.delete_application_unscoped(app_id)
        return self.applications.delete_application(app_id, user_id=user_id)

    # --- Settings & Provider Profiles ---
    def get_settings(self, user_id: Optional[str] = None) -> Settings:
        if user_id is None:
            return self.settings_repo.get_global_settings_unscoped()
        return self.settings_repo.get_settings(user_id=user_id)

    def update_settings(self, updates: SettingsUpdate, user_id: Optional[str] = None) -> Settings:
        if user_id is None:
            return self.settings_repo.update_global_settings_unscoped(updates)
        return self.settings_repo.update_settings(updates, user_id=user_id)

    def create_provider_profile(self, user_id: str, profile_in: ProviderProfileCreate) -> ProviderProfileMetadata:
        return self.settings_repo.create_provider_profile(user_id, profile_in)

    def get_provider_profiles(self, user_id: str) -> List[ProviderProfileMetadata]:
        return self.settings_repo.get_provider_profiles(user_id)

    def get_provider_profile(self, profile_id: str, user_id: str) -> Optional[ProviderProfileMetadata]:
        return self.settings_repo.get_provider_profile(profile_id, user_id)

    def get_provider_profile_secret(self, profile_id: str, user_id: str) -> Optional[str]:
        return self.settings_repo.get_provider_profile_secret(profile_id, user_id)

    def update_provider_profile(
        self, profile_id: str, user_id: str, updates: ProviderProfileUpdate
    ) -> Optional[ProviderProfileMetadata]:
        return self.settings_repo.update_provider_profile(profile_id, user_id, updates)

    def activate_provider_profile(self, profile_id: str, user_id: str) -> Optional[ProviderProfileMetadata]:
        return self.settings_repo.activate_provider_profile(profile_id, user_id)

    def delete_provider_profile(self, profile_id: str, user_id: str) -> bool:
        return self.settings_repo.delete_provider_profile(profile_id, user_id)
