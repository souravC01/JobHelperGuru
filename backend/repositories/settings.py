import json
import uuid
from typing import Any, Dict, List, Optional

from backend.db.engine import DatabaseEngine
from backend.models import (
    ProviderProfileCreate,
    ProviderProfileMetadata,
    ProviderProfileUpdate,
    Settings,
    SettingsUpdate,
)
from backend.repositories.base import require_user_id, row_get, utc_now_iso
from backend.services.encryption import DecryptionError, decrypt_value, encrypt_value

COMPUTED_SETTING_KEYS = frozenset({"has_api_key", "key_suffix", "profile_id"})
SECRET_SETTING_KEYS = frozenset({"api_key", "saved_keys"})
DEFAULT_PROVIDER_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_PROVIDER_MODEL = "gemini-2.0-flash"


def _normalize_base_url(url: Optional[str]) -> str:
    return (url or "").strip().rstrip("/").lower()


def _row_to_profile(row: Any) -> ProviderProfileMetadata:
    raw_enc = row_get(row, "api_key_encrypted")
    has_api_key = False
    needs_reentry = False
    if raw_enc:
        try:
            has_api_key = bool(decrypt_value(raw_enc))
        except Exception:
            has_api_key = False
            needs_reentry = True

    return ProviderProfileMetadata(
        id=row_get(row, "id"),
        name=row_get(row, "name"),
        api_base_url=row_get(row, "api_base_url"),
        model_name=row_get(row, "model_name"),
        is_active=bool(row_get(row, "is_active")),
        has_api_key=has_api_key,
        needs_reentry=needs_reentry,
        key_suffix=row_get(row, "key_suffix"),
        created_at=row_get(row, "created_at"),
        updated_at=row_get(row, "updated_at"),
    )


class SettingsRepository:
    """Repository for per-user preferences and encrypted provider profiles.

    Provider profiles are the single source of truth for BYOK API keys.
    All tenant methods fail closed when user_id is missing or blank.
    """

    def __init__(self, engine: DatabaseEngine):
        self.engine = engine

    def _build_settings_from_map(
        self,
        settings_map: Dict[str, str],
        user_id: Optional[str] = None,
    ) -> Settings:
        defaults = Settings()
        use_offline_raw = str(
            settings_map.get("use_offline_mode", str(defaults.use_offline_mode))
        )
        use_offline_mode = use_offline_raw.lower() in {"true", "1", "yes"}

        raw_key = settings_map.get("api_key", defaults.api_key)
        try:
            api_key = decrypt_value(raw_key) or ""
        except DecryptionError:
            api_key = ""

        raw_saved = settings_map.get("saved_keys", defaults.saved_keys)
        try:
            saved_keys = decrypt_value(raw_saved) or "[]"
        except DecryptionError:
            saved_keys = "[]"

        raw_profile_id = settings_map.get("active_profile_id")
        active_profile_id = (
            raw_profile_id.strip()
            if raw_profile_id and raw_profile_id.strip() not in ("", "None", "null")
            else None
        )

        api_base_url = settings_map.get("api_base_url", defaults.api_base_url)
        model_name = settings_map.get("model_name", defaults.model_name)

        if user_id and active_profile_id:
            active_profile = self.get_provider_profile(active_profile_id, user_id)
            api_key = ""
            if active_profile:
                api_base_url = active_profile.api_base_url
                model_name = active_profile.model_name
                has_api_key = active_profile.has_api_key
                key_suffix = active_profile.key_suffix
            else:
                has_api_key = False
                key_suffix = None
        else:
            has_api_key = bool(api_key)
            key_suffix = (
                api_key[-4:]
                if (api_key and len(api_key) >= 4)
                else (api_key if api_key else None)
            )

        return Settings(
            api_base_url=api_base_url,
            api_key=api_key,
            model_name=model_name,
            default_follow_up_days=int(
                settings_map.get("default_follow_up_days", defaults.default_follow_up_days)
            ),
            saved_keys=saved_keys,
            use_offline_mode=use_offline_mode,
            active_profile_id=active_profile_id,
            has_api_key=has_api_key,
            key_suffix=key_suffix,
        )

    def _write_settings_updates(
        self,
        updates: SettingsUpdate,
        user_id: Optional[str] = None,
    ) -> None:
        update_data = updates.model_dump(exclude_unset=True)
        with self.engine.cursor() as cursor:
            if (
                user_id is not None
                and "api_base_url" in update_data
                and update_data["api_base_url"] is not None
                and "active_profile_id" not in update_data
            ):
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT value FROM user_settings "
                        "WHERE user_id = ? AND key = 'active_profile_id' LIMIT 1"
                    ),
                    (user_id,),
                )
                active_id_row = cursor.fetchone()
                raw_active_id = row_get(active_id_row, "value") if active_id_row else None
                active_id = (
                    raw_active_id.strip()
                    if raw_active_id and raw_active_id.strip() not in ("", "None", "null")
                    else None
                )
                if active_id:
                    cursor.execute(
                        self.engine.format_sql(
                            "SELECT api_base_url FROM provider_profiles "
                            "WHERE id = ? AND user_id = ? LIMIT 1"
                        ),
                        (active_id, user_id),
                    )
                    prof_row = cursor.fetchone()
                    active_url = row_get(prof_row, "api_base_url") if prof_row else None
                    if not prof_row or (
                        _normalize_base_url(update_data["api_base_url"])
                        != _normalize_base_url(active_url)
                    ):
                        self._delete_setting_key(cursor, "active_profile_id", user_id)
                        self._deactivate_user_profiles(cursor, user_id)

            for key, val in update_data.items():
                if key in COMPUTED_SETTING_KEYS:
                    continue

                if key in SECRET_SETTING_KEYS:
                    if val is None or not str(val).strip():
                        self._delete_setting_key(cursor, key, user_id)
                        continue
                    stored_val = encrypt_value(str(val))
                elif key == "active_profile_id":
                    if val is None or str(val).strip() in ("", "None", "null"):
                        self._delete_setting_key(cursor, key, user_id)
                        continue
                    stored_val = str(val).strip()
                else:
                    if val is None:
                        continue
                    stored_val = str(val)

                if user_id is not None:
                    cursor.execute(
                        self.engine.format_sql(
                            "INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?) "
                            "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value"
                        ),
                        (user_id, key, stored_val),
                    )
                else:
                    cursor.execute(
                        self.engine.format_sql(
                            "INSERT INTO settings (key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                        ),
                        (key, stored_val),
                    )

    def _delete_setting_key(self, cursor: Any, key: str, user_id: Optional[str]) -> None:
        if user_id is not None:
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM user_settings WHERE user_id = ? AND key = ?"
                ),
                (user_id, key),
            )
        else:
            cursor.execute(
                self.engine.format_sql("DELETE FROM settings WHERE key = ?"),
                (key,),
            )

    def _delete_legacy_secret_rows(self, cursor: Any, user_id: str) -> None:
        cursor.execute(
            self.engine.format_sql(
                "DELETE FROM user_settings "
                "WHERE user_id = ? AND key IN ('api_key', 'saved_keys')"
            ),
            (user_id,),
        )

    def _deactivate_user_profiles(self, cursor: Any, user_id: str) -> None:
        if self.engine.is_postgres:
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE provider_profiles SET is_active = FALSE WHERE user_id = ?"
                ),
                (user_id,),
            )
        else:
            cursor.execute(
                "UPDATE provider_profiles SET is_active = 0 WHERE user_id = ?",
                (user_id,),
            )

    # --- Tenant Settings ---
    def get_settings(self, user_id: Optional[str] = None) -> Settings:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT key, value FROM user_settings WHERE user_id = ?"
                ),
                (uid,),
            )
            settings_map = {row["key"]: row["value"] for row in cursor.fetchall()}
        return self._build_settings_from_map(settings_map, user_id=uid)

    def update_settings(
        self,
        updates: SettingsUpdate,
        user_id: Optional[str] = None,
    ) -> Settings:
        uid = require_user_id(user_id)
        self._write_settings_updates(updates, user_id=uid)
        return self.get_settings(user_id=uid)

    # --- Explicit Global Legacy Access (admin / single-user compatibility) ---
    def get_global_settings_unscoped(self) -> Settings:
        with self.engine.cursor() as cursor:
            cursor.execute("SELECT key, value FROM settings")
            settings_map = {row["key"]: row["value"] for row in cursor.fetchall()}
        return self._build_settings_from_map(settings_map, user_id=None)

    def update_global_settings_unscoped(self, updates: SettingsUpdate) -> Settings:
        self._write_settings_updates(updates, user_id=None)
        return self.get_global_settings_unscoped()

    # --- Provider Profiles CRUD (single source of truth for BYOK keys) ---
    def create_provider_profile(
        self,
        user_id: Optional[str],
        profile_in: ProviderProfileCreate,
    ) -> ProviderProfileMetadata:
        uid = require_user_id(user_id)
        profile_id = str(uuid.uuid4())
        now = utc_now_iso()
        api_key = (profile_in.api_key or "").strip()
        api_key_encrypted = encrypt_value(api_key) if api_key else None
        key_suffix = (
            api_key[-4:] if len(api_key) >= 4 else (api_key if api_key else None)
        )
        has_api_key = bool(api_key)
        is_active = bool(profile_in.is_active)

        with self.engine.cursor() as cursor:
            if is_active:
                self._deactivate_user_profiles(cursor, uid)
                self._delete_legacy_secret_rows(cursor, uid)
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO provider_profiles "
                    "(id, user_id, name, api_base_url, model_name, api_key_encrypted, "
                    "key_suffix, is_active, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    profile_id,
                    uid,
                    profile_in.name,
                    profile_in.api_base_url,
                    profile_in.model_name,
                    api_key_encrypted,
                    key_suffix,
                    is_active if self.engine.is_postgres else (1 if is_active else 0),
                    now,
                    now,
                ),
            )

        if is_active:
            self.update_settings(
                SettingsUpdate(
                    active_profile_id=profile_id,
                    api_base_url=profile_in.api_base_url,
                    model_name=profile_in.model_name,
                    use_offline_mode=False,
                ),
                user_id=uid,
            )

        return ProviderProfileMetadata(
            id=profile_id,
            name=profile_in.name,
            api_base_url=profile_in.api_base_url,
            model_name=profile_in.model_name,
            is_active=is_active,
            has_api_key=has_api_key,
            key_suffix=key_suffix,
            created_at=now,
            updated_at=now,
        )

    def get_provider_profiles(
        self,
        user_id: Optional[str],
    ) -> List[ProviderProfileMetadata]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT id, user_id, name, api_base_url, model_name, api_key_encrypted, "
                    "key_suffix, is_active, created_at, updated_at "
                    "FROM provider_profiles WHERE user_id = ? ORDER BY created_at DESC"
                ),
                (uid,),
            )
            results = [_row_to_profile(r) for r in cursor.fetchall()]

        if not results:
            results = self._migrate_legacy_keys_to_provider_profiles(uid)

        return results

    def _migrate_legacy_keys_to_provider_profiles(
        self,
        user_id: str,
    ) -> List[ProviderProfileMetadata]:
        """One-time lazy migration from legacy user_settings keys into provider_profiles."""
        try:
            with self.engine.cursor() as cursor:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT key, value FROM user_settings WHERE user_id = ?"
                    ),
                    (user_id,),
                )
                rows = cursor.fetchall()
                if not rows:
                    return []
                settings_map = {row["key"]: row["value"] for row in rows}

            raw_saved = settings_map.get("saved_keys")
            saved_list = []
            if raw_saved:
                try:
                    decrypted = decrypt_value(raw_saved)
                    if decrypted:
                        parsed = json.loads(decrypted)
                        if isinstance(parsed, list):
                            saved_list = parsed
                except Exception:
                    pass

            migrated: List[ProviderProfileMetadata] = []
            if saved_list:
                for idx, item in enumerate(saved_list):
                    if not isinstance(item, dict):
                        continue
                    key_val = (item.get("api_key") or "").strip()
                    url_val = (item.get("api_base_url") or "").strip()
                    model_val = (item.get("model_name") or "").strip()
                    name_val = (
                        item.get("name") or model_val or f"Saved AI Key {idx + 1}"
                    ).strip()
                    if not url_val and not model_val and not key_val:
                        continue
                    migrated.append(
                        self.create_provider_profile(
                            user_id=user_id,
                            profile_in=ProviderProfileCreate(
                                name=name_val,
                                api_base_url=url_val or DEFAULT_PROVIDER_BASE_URL,
                                model_name=model_val or DEFAULT_PROVIDER_MODEL,
                                api_key=key_val or None,
                                is_active=(idx == 0),
                            ),
                        )
                    )

            if not migrated:
                raw_key = settings_map.get("api_key")
                decrypted_key = ""
                if raw_key:
                    try:
                        decrypted_key = (decrypt_value(raw_key) or "").strip()
                    except Exception:
                        decrypted_key = ""
                url_val = (settings_map.get("api_base_url") or "").strip()
                model_val = (settings_map.get("model_name") or "").strip()

                if decrypted_key:
                    migrated.append(
                        self.create_provider_profile(
                            user_id=user_id,
                            profile_in=ProviderProfileCreate(
                                name=model_val or "Active AI Key",
                                api_base_url=url_val or DEFAULT_PROVIDER_BASE_URL,
                                model_name=model_val or DEFAULT_PROVIDER_MODEL,
                                api_key=decrypted_key,
                                is_active=True,
                            ),
                        )
                    )

            if migrated:
                with self.engine.cursor() as cursor:
                    self._delete_legacy_secret_rows(cursor, user_id)

            return migrated
        except Exception:
            return []

    def get_provider_profile(
        self,
        profile_id: str,
        user_id: Optional[str],
    ) -> Optional[ProviderProfileMetadata]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT id, user_id, name, api_base_url, model_name, api_key_encrypted, "
                    "key_suffix, is_active, created_at, updated_at "
                    "FROM provider_profiles WHERE id = ? AND user_id = ?"
                ),
                (profile_id, uid),
            )
            row = cursor.fetchone()
            return _row_to_profile(row) if row else None

    def get_provider_profile_secret(
        self,
        profile_id: str,
        user_id: Optional[str],
    ) -> Optional[str]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT api_key_encrypted FROM provider_profiles "
                    "WHERE id = ? AND user_id = ?"
                ),
                (profile_id, uid),
            )
            row = cursor.fetchone()
            if not row:
                return None
            encrypted = row_get(row, "api_key_encrypted")
            if not encrypted:
                return None
            try:
                return decrypt_value(encrypted)
            except DecryptionError:
                return None

    def update_provider_profile(
        self,
        profile_id: str,
        user_id: Optional[str],
        updates: ProviderProfileUpdate,
    ) -> Optional[ProviderProfileMetadata]:
        uid = require_user_id(user_id)
        existing = self.get_provider_profile(profile_id, uid)
        if not existing:
            return None

        update_dict = updates.model_dump(exclude_unset=True)
        now = utc_now_iso()
        name = update_dict.get("name", existing.name)
        api_base_url = update_dict.get("api_base_url", existing.api_base_url)
        model_name = update_dict.get("model_name", existing.model_name)
        is_active = update_dict.get("is_active", existing.is_active)

        url_changed = (
            "api_base_url" in update_dict
            and update_dict["api_base_url"] is not None
            and _normalize_base_url(update_dict["api_base_url"])
            != _normalize_base_url(existing.api_base_url)
        )

        update_key_sql = ""
        key_params: List[Any] = []
        if "api_key" in update_dict and update_dict["api_key"] is not None:
            raw_key = update_dict["api_key"].strip()
            if raw_key:
                api_key_encrypted = encrypt_value(raw_key)
                key_suffix = raw_key[-4:] if len(raw_key) >= 4 else raw_key
            else:
                api_key_encrypted = None
                key_suffix = None
            update_key_sql = ", api_key_encrypted = ?, key_suffix = ?"
            key_params = [api_key_encrypted, key_suffix]
        elif url_changed:
            # Never redirect a stored API key to a different endpoint URL.
            update_key_sql = ", api_key_encrypted = ?, key_suffix = ?"
            key_params = [None, None]

        with self.engine.cursor() as cursor:
            if is_active and not existing.is_active:
                self._deactivate_user_profiles(cursor, uid)
                self._delete_legacy_secret_rows(cursor, uid)

            sql = (
                "UPDATE provider_profiles SET name = ?, api_base_url = ?, model_name = ?, "
                f"is_active = ?, updated_at = ?{update_key_sql} WHERE id = ? AND user_id = ?"
            )
            params: List[Any] = [
                name,
                api_base_url,
                model_name,
                is_active if self.engine.is_postgres else (1 if is_active else 0),
                now,
            ]
            params.extend(key_params)
            params.extend([profile_id, uid])
            cursor.execute(self.engine.format_sql(sql), tuple(params))

        if is_active:
            self.update_settings(
                SettingsUpdate(
                    active_profile_id=profile_id,
                    api_base_url=api_base_url,
                    model_name=model_name,
                    use_offline_mode=False,
                ),
                user_id=uid,
            )

        return self.get_provider_profile(profile_id, uid)

    def activate_provider_profile(
        self,
        profile_id: str,
        user_id: Optional[str],
    ) -> Optional[ProviderProfileMetadata]:
        uid = require_user_id(user_id)
        existing = self.get_provider_profile(profile_id, uid)
        if not existing:
            return None

        with self.engine.cursor() as cursor:
            self._deactivate_user_profiles(cursor, uid)
            self._delete_legacy_secret_rows(cursor, uid)
            if self.engine.is_postgres:
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE provider_profiles SET is_active = TRUE "
                        "WHERE id = ? AND user_id = ?"
                    ),
                    (profile_id, uid),
                )
            else:
                cursor.execute(
                    "UPDATE provider_profiles SET is_active = 1 WHERE id = ? AND user_id = ?",
                    (profile_id, uid),
                )

        self.update_settings(
            SettingsUpdate(
                active_profile_id=profile_id,
                api_base_url=existing.api_base_url,
                model_name=existing.model_name,
                use_offline_mode=False,
            ),
            user_id=uid,
        )
        return self.get_provider_profile(profile_id, uid)

    def delete_provider_profile(
        self,
        profile_id: str,
        user_id: Optional[str],
    ) -> bool:
        uid = require_user_id(user_id)
        existing = self.get_provider_profile(profile_id, uid)
        if not existing:
            return False

        settings = self.get_settings(user_id=uid)
        was_active = existing.is_active or (settings.active_profile_id == profile_id)

        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM provider_profiles WHERE id = ? AND user_id = ?"
                ),
                (profile_id, uid),
            )
            if was_active:
                self._delete_legacy_secret_rows(cursor, uid)

        if was_active:
            self.update_settings(
                SettingsUpdate(
                    active_profile_id=None,
                    use_offline_mode=True,
                ),
                user_id=uid,
            )

        return True
