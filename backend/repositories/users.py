import uuid
from typing import Any, Dict, Optional

from backend.db.engine import DatabaseEngine
from backend.models import User
from backend.repositories.base import row_get, row_val, utc_now_iso


class UsersRepository:
    """Repository managing users, identity linking, and auth tokens."""

    def __init__(self, engine: DatabaseEngine):
        self.engine = engine

    def create_user(
        self,
        email: str,
        hashed_password: Optional[str],
        name: str,
        avatar_url: Optional[str] = None,
        provider: str = "email",
        email_verified: bool = False,
        session_version: int = 1,
        google_sub: Optional[str] = None,
    ) -> User:
        now = utc_now_iso()
        user_id = str(uuid.uuid4())
        clean_email = email.strip().lower()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO users (id, email, hashed_password, name, avatar_url, provider, "
                    "email_verified, session_version, google_sub, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    user_id,
                    clean_email,
                    hashed_password,
                    name,
                    avatar_url,
                    provider,
                    email_verified,
                    session_version,
                    google_sub,
                    now,
                    now,
                ),
            )
        return User(
            id=user_id,
            email=clean_email,
            name=name,
            avatar_url=avatar_url,
            provider=provider,
            email_verified=email_verified,
            session_version=session_version,
            google_sub=google_sub,
            created_at=now,
            updated_at=now,
        )

    def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        clean_email = email.strip().lower()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql("SELECT * FROM users WHERE email = ?"),
                (clean_email,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_user_by_id(self, user_id: str) -> Optional[User]:
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql("SELECT * FROM users WHERE id = ?"),
                (user_id,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            return User(
                id=row["id"],
                email=row["email"],
                name=row["name"],
                avatar_url=row_get(row, "avatar_url"),
                provider=row_get(row, "provider", "email") or "email",
                email_verified=bool(row_get(row, "email_verified", False)),
                session_version=int(row_get(row, "session_version", 1) or 1),
                google_sub=row_get(row, "google_sub"),
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )

    def get_user_by_google_sub(self, google_sub: str) -> Optional[Dict[str, Any]]:
        clean_sub = google_sub.strip()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql("SELECT * FROM users WHERE google_sub = ?"),
                (clean_sub,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def update_user_verification(self, user_id: str, verified: bool = True) -> None:
        now = utc_now_iso()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE users SET email_verified = ?, updated_at = ? WHERE id = ?"
                ),
                (verified, now, user_id),
            )

    def update_user_password(
        self,
        user_id: str,
        hashed_password: Optional[str],
        increment_session: bool = True,
    ) -> None:
        now = utc_now_iso()
        with self.engine.cursor() as cursor:
            if increment_session:
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE users SET hashed_password = ?, "
                        "session_version = session_version + 1, updated_at = ? WHERE id = ?"
                    ),
                    (hashed_password, now, user_id),
                )
            else:
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE users SET hashed_password = ?, updated_at = ? WHERE id = ?"
                    ),
                    (hashed_password, now, user_id),
                )

    def link_google_identity(
        self,
        user_id: str,
        google_sub: str,
        clear_password: bool = False,
        verify_email: bool = True,
    ) -> None:
        now = utc_now_iso()
        clean_sub = google_sub.strip()
        with self.engine.cursor() as cursor:
            if clear_password:
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE auth_tokens SET used_at = ? WHERE user_id = ? AND used_at IS NULL"
                    ),
                    (now, user_id),
                )
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE users SET google_sub = ?, "
                        "hashed_password = CASE WHEN email_verified = FALSE THEN NULL ELSE hashed_password END, "
                        "email_verified = ?, session_version = session_version + 1, updated_at = ? "
                        "WHERE id = ? AND (google_sub IS NULL OR google_sub = ?)"
                    ),
                    (clean_sub, verify_email, now, user_id, clean_sub),
                )
            else:
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE users SET google_sub = ?, email_verified = ?, updated_at = ? "
                        "WHERE id = ? AND (google_sub IS NULL OR google_sub = ?)"
                    ),
                    (clean_sub, verify_email, now, user_id, clean_sub),
                )
            if cursor.rowcount != 1:
                raise ValueError("Google identity changed during sign-in. Please try again.")

    def increment_user_session_version(self, user_id: str) -> int:
        now = utc_now_iso()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE users SET session_version = session_version + 1, updated_at = ? WHERE id = ?"
                ),
                (now, user_id),
            )
            cursor.execute(
                self.engine.format_sql("SELECT session_version FROM users WHERE id = ?"),
                (user_id,),
            )
            row = cursor.fetchone()
            return int(row_val(row, "session_version", 0)) if row else 1

    # --- Auth Tokens (Verification & Password Recovery) ---
    def create_auth_token(
        self,
        user_id: str,
        token_hash: str,
        token_type: str,
        expires_at: str,
    ) -> str:
        token_id = str(uuid.uuid4())
        now = utc_now_iso()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO auth_tokens (id, user_id, token_hash, token_type, expires_at, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)"
                ),
                (token_id, user_id, token_hash, token_type, expires_at, now),
            )
        return token_id

    def get_auth_token(self, token_hash: str, token_type: str) -> Optional[Dict[str, Any]]:
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM auth_tokens WHERE token_hash = ? AND token_type = ? AND used_at IS NULL"
                ),
                (token_hash, token_type),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def consume_auth_token(self, token_id: str) -> bool:
        now = utc_now_iso()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE auth_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL"
                ),
                (now, token_id),
            )
            return cursor.rowcount > 0

    def _consume_token_row(
        self,
        cursor: Any,
        token_hash: str,
        token_type: str,
        now: str,
    ) -> Optional[str]:
        if self.engine.is_postgres:
            cursor.execute(
                "SELECT id, user_id, expires_at, used_at FROM auth_tokens "
                "WHERE token_hash = %s AND token_type = %s FOR UPDATE",
                (token_hash, token_type),
            )
        else:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT id, user_id, expires_at, used_at FROM auth_tokens "
                    "WHERE token_hash = ? AND token_type = ?"
                ),
                (token_hash, token_type),
            )
        row = cursor.fetchone()
        if not row:
            return None
        token_id = row_val(row, "id", 0)
        user_id = row_val(row, "user_id", 1)
        expires_at = row_val(row, "expires_at", 2)
        used_at = row_val(row, "used_at", 3)

        if used_at is not None or expires_at < now:
            return None

        cursor.execute(
            self.engine.format_sql(
                "UPDATE auth_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL"
            ),
            (now, token_id),
        )
        if cursor.rowcount != 1:
            return None

        cursor.execute(
            self.engine.format_sql(
                "UPDATE auth_tokens SET used_at = ? "
                "WHERE user_id = ? AND token_type = ? AND used_at IS NULL"
            ),
            (now, user_id, token_type),
        )
        return user_id

    def consume_reset_token_and_update_password(
        self,
        token_hash: str,
        new_hashed_password: str,
    ) -> Optional[str]:
        now = utc_now_iso()
        with self.engine.immediate_cursor() as cursor:
            user_id = self._consume_token_row(cursor, token_hash, "reset_password", now)
            if not user_id:
                return None
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE users SET hashed_password = ?, "
                    "session_version = session_version + 1, updated_at = ? WHERE id = ?"
                ),
                (new_hashed_password, now, user_id),
            )
            return user_id

    def consume_verify_token_and_verify_user(self, token_hash: str) -> Optional[str]:
        now = utc_now_iso()
        with self.engine.immediate_cursor() as cursor:
            user_id = self._consume_token_row(cursor, token_hash, "verify_email", now)
            if not user_id:
                return None
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE users SET email_verified = TRUE, "
                    "session_version = session_version + 1, updated_at = ? WHERE id = ?"
                ),
                (now, user_id),
            )
            return user_id

    def invalidate_prior_auth_tokens(self, user_id: str, token_type: str) -> None:
        now = utc_now_iso()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE auth_tokens SET used_at = ? "
                    "WHERE user_id = ? AND token_type = ? AND used_at IS NULL"
                ),
                (now, user_id, token_type),
            )
