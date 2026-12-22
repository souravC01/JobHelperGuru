import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from backend.db.engine import DatabaseEngine
from backend.models import (
    Application,
    ApplicationCreate,
    ApplicationStatus,
    ApplicationUpdate,
)
from backend.repositories.base import (
    canonical_posting_url,
    require_user_id,
    row_get,
    utc_now_iso,
)
from backend.repositories.settings import SettingsRepository

UPDATABLE_APPLICATION_COLUMNS = frozenset({
    "company",
    "role",
    "status",
    "location",
    "salary",
    "url",
    "canonical_url",
    "required_skills",
    "ats_keywords",
    "application_date",
    "follow_up_date",
    "notes",
    "best_resume_id",
    "tailored_export_id",
})


def _parse_json_list(raw: Any) -> List[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return parsed
    except Exception:
        pass
    return []


def _row_to_application(row: Any) -> Application:
    return Application(
        id=row["id"],
        company=row["company"],
        role=row["role"],
        status=ApplicationStatus(row["status"]),
        location=row["location"] or "Unknown",
        salary=row["salary"] or "Not specified",
        url=row["url"] or "",
        required_skills=_parse_json_list(row["required_skills"]),
        ats_keywords=_parse_json_list(row["ats_keywords"]),
        date_added=row["date_added"],
        application_date=row["application_date"] or "",
        follow_up_date=row["follow_up_date"] or "",
        notes=row["notes"] or "",
        best_resume_id=row["best_resume_id"],
        tailored_export_id=row_get(row, "tailored_export_id"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class ApplicationsRepository:
    """Repository for job applications with indexed canonical URL deduplication.

    All tenant methods fail closed when user_id is missing or blank.
    """

    def __init__(
        self,
        engine: DatabaseEngine,
        settings_repo: Optional[SettingsRepository] = None,
    ):
        self.engine = engine
        self.settings_repo = settings_repo or SettingsRepository(engine)

    def _get_default_follow_up_days(self, user_id: Optional[str]) -> int:
        if user_id is not None:
            user_settings = self.settings_repo.get_settings(user_id=user_id)
        else:
            user_settings = self.settings_repo.get_global_settings_unscoped()
        return user_settings.default_follow_up_days if user_settings else 7

    def _tailored_export_exists(
        self, cursor: Any, user_id: str, export_id: str
    ) -> bool:
        cursor.execute(
            self.engine.format_sql(
                "SELECT 1 FROM tailored_exports WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (export_id, user_id),
        )
        return cursor.fetchone() is not None

    def _find_existing(
        self,
        url: Optional[str],
        company: str,
        role: str,
        user_id: Optional[str],
    ) -> Optional[Application]:
        canon_url = canonical_posting_url(url)
        with self.engine.cursor() as cursor:
            if canon_url:
                if user_id is not None:
                    cursor.execute(
                        self.engine.format_sql(
                            "SELECT * FROM applications "
                            "WHERE user_id = ? AND canonical_url = ? LIMIT 1"
                        ),
                        (user_id, canon_url),
                    )
                else:
                    cursor.execute(
                        self.engine.format_sql(
                            "SELECT * FROM applications WHERE canonical_url = ? LIMIT 1"
                        ),
                        (canon_url,),
                    )
                row = cursor.fetchone()
                if row:
                    return _row_to_application(row)

                # Fallback for legacy pre-backfill rows where canonical_url is still NULL.
                if user_id is not None:
                    cursor.execute(
                        self.engine.format_sql(
                            "SELECT * FROM applications "
                            "WHERE user_id = ? AND canonical_url IS NULL "
                            "AND url IS NOT NULL AND url != '' AND url != 'manual_paste'"
                        ),
                        (user_id,),
                    )
                else:
                    cursor.execute(
                        "SELECT * FROM applications "
                        "WHERE canonical_url IS NULL "
                        "AND url IS NOT NULL AND url != '' AND url != 'manual_paste'"
                    )
                for legacy_row in cursor.fetchall():
                    if canonical_posting_url(legacy_row["url"]) == canon_url:
                        return _row_to_application(legacy_row)
                return None

            clean_comp = (company or "").strip().lower()
            clean_role = (role or "").strip().lower()
            if clean_comp and clean_role:
                if user_id is not None:
                    cursor.execute(
                        self.engine.format_sql(
                            "SELECT * FROM applications "
                            "WHERE LOWER(TRIM(company)) = ? AND LOWER(TRIM(role)) = ? "
                            "AND (url IS NULL OR url = '' OR url = 'manual_paste') "
                            "AND user_id = ?"
                        ),
                        (clean_comp, clean_role, user_id),
                    )
                else:
                    cursor.execute(
                        self.engine.format_sql(
                            "SELECT * FROM applications "
                            "WHERE LOWER(TRIM(company)) = ? AND LOWER(TRIM(role)) = ? "
                            "AND (url IS NULL OR url = '' OR url = 'manual_paste')"
                        ),
                        (clean_comp, clean_role),
                    )
                row = cursor.fetchone()
                if row:
                    return _row_to_application(row)
        return None

    def _add(
        self,
        app_data: ApplicationCreate,
        user_id: Optional[str],
    ) -> Application:
        tailored_export_id = app_data.tailored_export_id
        if isinstance(tailored_export_id, str):
            tailored_export_id = tailored_export_id.strip() or None

        existing = self._find_existing(
            app_data.url, app_data.company, app_data.role, user_id=user_id
        )
        if existing:
            status_val = (
                app_data.status.value
                if isinstance(app_data.status, ApplicationStatus)
                else str(app_data.status)
            )
            final_status = existing.status
            if (
                status_val != ApplicationStatus.WISHLIST.value
                or existing.status == ApplicationStatus.WISHLIST
            ):
                final_status = ApplicationStatus(status_val)

            merged_skills = list(
                dict.fromkeys(
                    (existing.required_skills or []) + (app_data.required_skills or [])
                )
            )
            merged_keywords = list(
                dict.fromkeys(
                    (existing.ats_keywords or []) + (app_data.ats_keywords or [])
                )
            )

            updates = {
                "location": (
                    app_data.location
                    if app_data.location and app_data.location != "Unknown"
                    else existing.location
                ),
                "salary": (
                    app_data.salary
                    if app_data.salary and app_data.salary != "Not specified"
                    else existing.salary
                ),
                "url": (
                    app_data.url
                    if app_data.url and app_data.url != "manual_paste"
                    else existing.url
                ),
                "required_skills": merged_skills,
                "ats_keywords": merged_keywords,
                "status": final_status,
                "notes": app_data.notes if app_data.notes else existing.notes,
                "best_resume_id": app_data.best_resume_id or existing.best_resume_id,
            }
            if tailored_export_id:
                updates["tailored_export_id"] = tailored_export_id
            updated = self._update(existing.id, updates, user_id=user_id)
            return updated if updated else existing

        now = utc_now_iso()
        date_added = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        app_id = str(uuid.uuid4())
        status_val = (
            app_data.status.value
            if isinstance(app_data.status, ApplicationStatus)
            else str(app_data.status)
        )
        req_skills_json = json.dumps(app_data.required_skills or [])
        ats_keywords_json = json.dumps(app_data.ats_keywords or [])
        raw_url = app_data.url or ""
        canon_url = canonical_posting_url(raw_url)

        app_date = app_data.application_date or ""
        follow_up_date = app_data.follow_up_date or ""
        if status_val == ApplicationStatus.APPLIED.value:
            if not app_date:
                app_date = date_added
            if not follow_up_date:
                default_days = self._get_default_follow_up_days(user_id)
                try:
                    dt = datetime.strptime(app_date, "%Y-%m-%d")
                    follow_up_date = (dt + timedelta(days=default_days)).strftime(
                        "%Y-%m-%d"
                    )
                except ValueError:
                    pass

        with self.engine.cursor() as cursor:
            if tailored_export_id and user_id is not None:
                if not self._tailored_export_exists(cursor, user_id, tailored_export_id):
                    raise ValueError("Tailored export not found for user.")
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO applications ("
                    "id, user_id, company, role, status, location, salary, url, canonical_url, "
                    "required_skills, ats_keywords, date_added, application_date, "
                    "follow_up_date, notes, best_resume_id, tailored_export_id, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    app_id,
                    user_id,
                    app_data.company,
                    app_data.role,
                    status_val,
                    app_data.location or "Unknown",
                    app_data.salary or "Not specified",
                    raw_url,
                    canon_url,
                    req_skills_json,
                    ats_keywords_json,
                    date_added,
                    app_date,
                    follow_up_date,
                    app_data.notes or "",
                    app_data.best_resume_id,
                    tailored_export_id,
                    now,
                    now,
                ),
            )

        return Application(
            id=app_id,
            company=app_data.company,
            role=app_data.role,
            status=ApplicationStatus(status_val),
            location=app_data.location or "Unknown",
            salary=app_data.salary or "Not specified",
            url=raw_url,
            required_skills=app_data.required_skills or [],
            ats_keywords=app_data.ats_keywords or [],
            date_added=date_added,
            application_date=app_date,
            follow_up_date=follow_up_date,
            notes=app_data.notes or "",
            best_resume_id=app_data.best_resume_id,
            tailored_export_id=tailored_export_id,
            created_at=now,
            updated_at=now,
        )

    def _list(self, user_id: Optional[str]) -> List[Application]:
        with self.engine.cursor() as cursor:
            if user_id is not None:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT * FROM applications WHERE user_id = ? "
                        "ORDER BY date_added DESC, created_at DESC"
                    ),
                    (user_id,),
                )
            else:
                cursor.execute(
                    "SELECT * FROM applications ORDER BY date_added DESC, created_at DESC"
                )
            return [_row_to_application(row) for row in cursor.fetchall()]

    def _get(self, app_id: str, user_id: Optional[str]) -> Optional[Application]:
        with self.engine.cursor() as cursor:
            if user_id is not None:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT * FROM applications WHERE id = ? AND user_id = ?"
                    ),
                    (app_id, user_id),
                )
            else:
                cursor.execute(
                    self.engine.format_sql("SELECT * FROM applications WHERE id = ?"),
                    (app_id,),
                )
            row = cursor.fetchone()
            return _row_to_application(row) if row else None

    def _update(
        self,
        app_id: str,
        updates: Dict[str, Any] | ApplicationUpdate,
        user_id: Optional[str],
    ) -> Optional[Application]:
        existing = self._get(app_id, user_id=user_id)
        if not existing:
            return None

        if isinstance(updates, ApplicationUpdate):
            update_dict = updates.model_dump(exclude_unset=True)
        else:
            invalid_keys = sorted(set(updates.keys()) - UPDATABLE_APPLICATION_COLUMNS)
            if invalid_keys:
                raise ValueError(
                    f"Disallowed application update field(s): {', '.join(invalid_keys)}"
                )
            update_dict = {k: v for k, v in updates.items() if v is not None}

        if "url" in update_dict:
            update_dict["canonical_url"] = canonical_posting_url(update_dict["url"])

        if "tailored_export_id" in update_dict and isinstance(
            update_dict["tailored_export_id"], str
        ):
            update_dict["tailored_export_id"] = (
                update_dict["tailored_export_id"].strip() or None
            )

        new_status = update_dict.get("status")
        if new_status in (ApplicationStatus.APPLIED, ApplicationStatus.APPLIED.value):
            effective_app_date = existing.application_date
            if not effective_app_date:
                client_date = update_dict.get("application_date")
                valid_date = None
                if client_date and isinstance(client_date, str):
                    try:
                        datetime.strptime(client_date.strip(), "%Y-%m-%d")
                        valid_date = client_date.strip()
                    except ValueError:
                        valid_date = None
                if not valid_date:
                    valid_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                update_dict["application_date"] = valid_date
                effective_app_date = valid_date

            if (
                not existing.follow_up_date
                and "follow_up_date" not in update_dict
                and effective_app_date
            ):
                default_days = self._get_default_follow_up_days(user_id)
                try:
                    dt = datetime.strptime(effective_app_date, "%Y-%m-%d")
                    update_dict["follow_up_date"] = (
                        dt + timedelta(days=default_days)
                    ).strftime("%Y-%m-%d")
                except ValueError:
                    pass

        update_dict["updated_at"] = utc_now_iso()

        fields: List[str] = []
        values: List[Any] = []
        for k, v in update_dict.items():
            if k in ("required_skills", "ats_keywords"):
                v = json.dumps(v if v is not None else [])
            elif isinstance(v, ApplicationStatus):
                v = v.value
            fields.append(f"{k} = ?")
            values.append(v)

        values.append(app_id)
        if user_id is not None:
            values.append(user_id)
            query = f"UPDATE applications SET {', '.join(fields)} WHERE id = ? AND user_id = ?"
        else:
            query = f"UPDATE applications SET {', '.join(fields)} WHERE id = ?"

        export_id_to_check = update_dict.get("tailored_export_id")
        with self.engine.cursor() as cursor:
            if export_id_to_check and user_id is not None:
                if not self._tailored_export_exists(cursor, user_id, export_id_to_check):
                    raise ValueError("Tailored export not found for user.")
            cursor.execute(self.engine.format_sql(query), tuple(values))

        return self._get(app_id, user_id=user_id)

    def _delete(self, app_id: str, user_id: Optional[str]) -> bool:
        with self.engine.cursor() as cursor:
            if user_id is not None:
                cursor.execute(
                    self.engine.format_sql(
                        "DELETE FROM applications WHERE id = ? AND user_id = ?"
                    ),
                    (app_id, user_id),
                )
            else:
                cursor.execute(
                    self.engine.format_sql("DELETE FROM applications WHERE id = ?"),
                    (app_id,),
                )
            return cursor.rowcount > 0

    # --- Fail-Closed Tenant Methods ---
    def find_existing_application(
        self,
        url: Optional[str],
        company: str,
        role: str,
        user_id: Optional[str] = None,
    ) -> Optional[Application]:
        return self._find_existing(url, company, role, require_user_id(user_id))

    def add_application(
        self,
        app_data: ApplicationCreate,
        user_id: Optional[str] = None,
    ) -> Application:
        return self._add(app_data, require_user_id(user_id))

    def get_applications(self, user_id: Optional[str] = None) -> List[Application]:
        return self._list(require_user_id(user_id))

    def get_application(
        self,
        app_id: str,
        user_id: Optional[str] = None,
    ) -> Optional[Application]:
        return self._get(app_id, require_user_id(user_id))

    def update_application(
        self,
        app_id: str,
        updates: Dict[str, Any] | ApplicationUpdate,
        *,
        user_id: Optional[str] = None,
    ) -> Optional[Application]:
        return self._update(app_id, updates, require_user_id(user_id))

    def delete_application(
        self,
        app_id: str,
        user_id: Optional[str] = None,
    ) -> bool:
        return self._delete(app_id, require_user_id(user_id))

    def clear_tailored_export_references(
        self,
        user_id: str,
        export_ids: Sequence[str],
    ) -> int:
        uid = require_user_id(user_id)
        clean_ids = list(
            dict.fromkeys(
                eid.strip()
                for eid in export_ids
                if isinstance(eid, str) and eid.strip()
            )
        )
        if not clean_ids:
            return 0
        placeholders = ", ".join("?" for _ in clean_ids)
        now = utc_now_iso()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    f"UPDATE applications SET tailored_export_id = NULL, updated_at = ? "
                    f"WHERE user_id = ? AND tailored_export_id IN ({placeholders})"
                ),
                (now, uid, *clean_ids),
            )
            return int(cursor.rowcount or 0)

    # --- Explicit Unscoped Legacy/Admin Methods ---
    def find_existing_application_unscoped(
        self,
        url: Optional[str],
        company: str,
        role: str,
    ) -> Optional[Application]:
        return self._find_existing(url, company, role, None)

    def add_application_unscoped(self, app_data: ApplicationCreate) -> Application:
        return self._add(app_data, None)

    def list_applications_unscoped(self) -> List[Application]:
        return self._list(None)

    def get_application_unscoped(self, app_id: str) -> Optional[Application]:
        return self._get(app_id, None)

    def update_application_unscoped(
        self,
        app_id: str,
        updates: Dict[str, Any] | ApplicationUpdate,
    ) -> Optional[Application]:
        return self._update(app_id, updates, None)

    def delete_application_unscoped(self, app_id: str) -> bool:
        return self._delete(app_id, None)
