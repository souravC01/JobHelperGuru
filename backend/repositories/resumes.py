import threading
import uuid
from typing import Any, List, Optional

from backend.db.engine import DatabaseEngine
from backend.models import Resume, ResumeAttachment
from backend.repositories.base import require_user_id, row_get, row_val, utc_now_iso


def _row_to_resume(row: Any) -> Resume:
    return Resume(
        id=row["id"],
        name=row["name"],
        content=row["content"],
        file_key=row_get(row, "file_key"),
        attachment_id=row_get(row, "attachment_id"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_attachment(row: Any) -> ResumeAttachment:
    return ResumeAttachment(
        id=row["id"],
        user_id=row["user_id"],
        storage_backend=row["storage_backend"],
        object_key=row["object_key"],
        original_filename=row_get(row, "original_filename"),
        content_type=row_get(row, "content_type"),
        size_bytes=row_get(row, "size_bytes", 0),
        deletion_state=row_get(row, "deletion_state", "active"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class ResumesRepository:
    """Repository for legacy resumes and attachments with atomic quota enforcement.

    All tenant methods fail closed when user_id is missing or blank.
    """

    _resume_quota_lock = threading.Lock()

    def __init__(self, engine: DatabaseEngine):
        self.engine = engine

    def _add_resume(
        self,
        name: str,
        content: str,
        file_key: Optional[str],
        user_id: Optional[str],
        attachment_id: Optional[str],
        max_resumes: Optional[int],
    ) -> Resume:
        now = utc_now_iso()
        resume_id = str(uuid.uuid4())
        with self._resume_quota_lock:
            with self.engine.immediate_cursor() as cursor:
                if user_id is not None and max_resumes is not None:
                    if self.engine.is_postgres:
                        cursor.execute(
                            "SELECT id FROM users WHERE id = %s FOR UPDATE",
                            (user_id,),
                        )
                    cursor.execute(
                        self.engine.format_sql(
                            "SELECT COUNT(*) as cnt FROM resumes WHERE user_id = ?"
                        ),
                        (user_id,),
                    )
                    row = cursor.fetchone()
                    count = int(row_val(row, "cnt", 0)) if row else 0
                    if count >= max_resumes:
                        raise ValueError(
                            f"Maximum limit of {max_resumes} resumes reached per account."
                        )

                cursor.execute(
                    self.engine.format_sql(
                        "INSERT INTO resumes "
                        "(id, user_id, name, content, file_key, attachment_id, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                    ),
                    (resume_id, user_id, name, content, file_key, attachment_id, now, now),
                )
        return Resume(
            id=resume_id,
            name=name,
            content=content,
            file_key=file_key,
            attachment_id=attachment_id,
            created_at=now,
            updated_at=now,
        )

    def _list_resumes(self, user_id: Optional[str]) -> List[Resume]:
        with self.engine.cursor() as cursor:
            if user_id is not None:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT * FROM resumes WHERE user_id = ? ORDER BY created_at DESC"
                    ),
                    (user_id,),
                )
            else:
                cursor.execute("SELECT * FROM resumes ORDER BY created_at DESC")
            return [_row_to_resume(row) for row in cursor.fetchall()]

    def _get_resume(self, resume_id: str, user_id: Optional[str]) -> Optional[Resume]:
        with self.engine.cursor() as cursor:
            if user_id is not None:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT * FROM resumes WHERE id = ? AND user_id = ?"
                    ),
                    (resume_id, user_id),
                )
            else:
                cursor.execute(
                    self.engine.format_sql("SELECT * FROM resumes WHERE id = ?"),
                    (resume_id,),
                )
            row = cursor.fetchone()
            return _row_to_resume(row) if row else None

    def _update_resume(
        self,
        resume_id: str,
        name: Optional[str],
        content: Optional[str],
        user_id: Optional[str],
    ) -> Optional[Resume]:
        existing = self._get_resume(resume_id, user_id=user_id)
        if not existing:
            return None

        new_name = name.strip() if (name and name.strip()) else existing.name
        new_content = content if content is not None else existing.content
        now = utc_now_iso()

        with self.engine.cursor() as cursor:
            if user_id is not None:
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE resumes SET name = ?, content = ?, updated_at = ? "
                        "WHERE id = ? AND user_id = ?"
                    ),
                    (new_name, new_content, now, resume_id, user_id),
                )
            else:
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE resumes SET name = ?, content = ?, updated_at = ? WHERE id = ?"
                    ),
                    (new_name, new_content, now, resume_id),
                )

        return self._get_resume(resume_id, user_id=user_id)

    def _delete_resume(self, resume_id: str, user_id: Optional[str]) -> bool:
        with self.engine.cursor() as cursor:
            if user_id is not None:
                cursor.execute(
                    self.engine.format_sql(
                        "DELETE FROM resumes WHERE id = ? AND user_id = ?"
                    ),
                    (resume_id, user_id),
                )
            else:
                cursor.execute(
                    self.engine.format_sql("DELETE FROM resumes WHERE id = ?"),
                    (resume_id,),
                )
            return cursor.rowcount > 0

    # --- Fail-Closed Tenant Resumes CRUD ---
    def add_resume(
        self,
        name: str,
        content: str,
        file_key: Optional[str] = None,
        user_id: Optional[str] = None,
        attachment_id: Optional[str] = None,
        max_resumes: Optional[int] = None,
    ) -> Resume:
        uid = require_user_id(user_id)
        return self._add_resume(name, content, file_key, uid, attachment_id, max_resumes)

    def get_resumes(self, user_id: Optional[str] = None) -> List[Resume]:
        return self._list_resumes(require_user_id(user_id))

    def get_resume(
        self,
        resume_id: str,
        user_id: Optional[str] = None,
    ) -> Optional[Resume]:
        return self._get_resume(resume_id, require_user_id(user_id))

    def update_resume(
        self,
        resume_id: str,
        name: Optional[str] = None,
        content: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> Optional[Resume]:
        return self._update_resume(resume_id, name, content, require_user_id(user_id))

    def delete_resume(
        self,
        resume_id: str,
        user_id: Optional[str] = None,
    ) -> bool:
        return self._delete_resume(resume_id, require_user_id(user_id))

    def count_user_resumes(self, user_id: Optional[str]) -> int:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT COUNT(*) as cnt FROM resumes WHERE user_id = ?"
                ),
                (uid,),
            )
            row = cursor.fetchone()
            return int(row_val(row, "cnt", 0)) if row else 0

    def get_user_upload_bytes(self, user_id: Optional[str]) -> int:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT COALESCE(SUM(size_bytes), 0) as total_bytes FROM attachments "
                    "WHERE user_id = ? AND deletion_state IN ('active', 'reserved')"
                ),
                (uid,),
            )
            row = cursor.fetchone()
            return int(row_val(row, "total_bytes", 0)) if row else 0

    # --- Fail-Closed Tenant Attachments CRUD & Atomic Quota ---
    def reserve_upload_bytes(
        self,
        user_id: Optional[str],
        size_bytes: int,
        max_storage_bytes: int,
        max_resumes: Optional[int] = None,
        original_filename: Optional[str] = None,
        content_type: Optional[str] = None,
        storage_backend: str = "local",
    ) -> ResumeAttachment:
        uid = require_user_id(user_id)
        now = utc_now_iso()
        att_id = str(uuid.uuid4())
        placeholder_key = f"reserved_{att_id}"

        with self._resume_quota_lock:
            with self.engine.immediate_cursor() as cursor:
                if self.engine.is_postgres:
                    cursor.execute(
                        "SELECT id FROM users WHERE id = %s FOR UPDATE",
                        (uid,),
                    )

                if max_resumes is not None:
                    cursor.execute(
                        self.engine.format_sql(
                            "SELECT COUNT(*) as cnt FROM resumes WHERE user_id = ?"
                        ),
                        (uid,),
                    )
                    row = cursor.fetchone()
                    count = int(row_val(row, "cnt", 0)) if row else 0
                    if count >= max_resumes:
                        raise ValueError(
                            f"Maximum limit of {max_resumes} resumes reached per account."
                        )

                cursor.execute(
                    self.engine.format_sql(
                        "SELECT COALESCE(SUM(size_bytes), 0) as total_bytes FROM attachments "
                        "WHERE user_id = ? AND deletion_state IN ('active', 'reserved')"
                    ),
                    (uid,),
                )
                row = cursor.fetchone()
                current_bytes = int(row_val(row, "total_bytes", 0)) if row else 0

                if current_bytes + size_bytes > max_storage_bytes:
                    limit_mb = max_storage_bytes // (1024 * 1024)
                    limit_label = (
                        f"{limit_mb}MB" if limit_mb > 0 else f"{max_storage_bytes} bytes"
                    )
                    raise ValueError(
                        f"Maximum total storage limit of {limit_label} reached for resumes."
                    )

                cursor.execute(
                    self.engine.format_sql(
                        "INSERT INTO attachments "
                        "(id, user_id, storage_backend, object_key, original_filename, "
                        "content_type, size_bytes, deletion_state, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    ),
                    (
                        att_id,
                        uid,
                        storage_backend,
                        placeholder_key,
                        original_filename,
                        content_type,
                        size_bytes,
                        "reserved",
                        now,
                        now,
                    ),
                )

        return ResumeAttachment(
            id=att_id,
            user_id=uid,
            storage_backend=storage_backend,
            object_key=placeholder_key,
            original_filename=original_filename,
            content_type=content_type,
            size_bytes=size_bytes,
            deletion_state="reserved",
            created_at=now,
            updated_at=now,
        )

    def finalize_attachment(
        self,
        attachment_id: str,
        object_key: str,
        storage_backend: str,
        user_id: Optional[str] = None,
    ) -> None:
        uid = require_user_id(user_id)
        now = utc_now_iso()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE attachments SET object_key = ?, storage_backend = ?, "
                    "deletion_state = 'active', updated_at = ? "
                    "WHERE id = ? AND user_id = ?"
                ),
                (object_key, storage_backend, now, attachment_id, uid),
            )

    def create_attachment(
        self,
        user_id: Optional[str],
        storage_backend: str,
        object_key: str,
        original_filename: Optional[str] = None,
        content_type: Optional[str] = None,
        size_bytes: int = 0,
    ) -> ResumeAttachment:
        uid = require_user_id(user_id)
        now = utc_now_iso()
        att_id = str(uuid.uuid4())
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO attachments "
                    "(id, user_id, storage_backend, object_key, original_filename, "
                    "content_type, size_bytes, deletion_state, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    att_id,
                    uid,
                    storage_backend,
                    object_key,
                    original_filename,
                    content_type,
                    size_bytes,
                    "active",
                    now,
                    now,
                ),
            )
        return ResumeAttachment(
            id=att_id,
            user_id=uid,
            storage_backend=storage_backend,
            object_key=object_key,
            original_filename=original_filename,
            content_type=content_type,
            size_bytes=size_bytes,
            deletion_state="active",
            created_at=now,
            updated_at=now,
        )

    def get_attachment(
        self,
        attachment_id: str,
        user_id: Optional[str] = None,
    ) -> Optional[ResumeAttachment]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM attachments WHERE id = ? AND user_id = ?"
                ),
                (attachment_id, uid),
            )
            row = cursor.fetchone()
            return _row_to_attachment(row) if row else None

    def get_attachment_by_key(
        self,
        object_key: str,
        user_id: Optional[str] = None,
    ) -> Optional[ResumeAttachment]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM attachments WHERE object_key = ? AND user_id = ?"
                ),
                (object_key, uid),
            )
            row = cursor.fetchone()
            return _row_to_attachment(row) if row else None

    def update_attachment_deletion_state(
        self,
        attachment_id: str,
        deletion_state: str,
        user_id: Optional[str] = None,
    ) -> bool:
        uid = require_user_id(user_id)
        now = utc_now_iso()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE attachments SET deletion_state = ?, updated_at = ? "
                    "WHERE id = ? AND user_id = ?"
                ),
                (deletion_state, now, attachment_id, uid),
            )
            return cursor.rowcount > 0

    def delete_attachment(
        self,
        attachment_id: str,
        user_id: Optional[str] = None,
    ) -> bool:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM attachments WHERE id = ? AND user_id = ?"
                ),
                (attachment_id, uid),
            )
            return cursor.rowcount > 0

    # --- Explicit Unscoped Legacy/Admin Methods ---
    def add_resume_unscoped(
        self,
        name: str,
        content: str,
        file_key: Optional[str] = None,
        attachment_id: Optional[str] = None,
    ) -> Resume:
        return self._add_resume(name, content, file_key, None, attachment_id, None)

    def list_resumes_unscoped(self) -> List[Resume]:
        return self._list_resumes(None)

    def get_resume_unscoped(self, resume_id: str) -> Optional[Resume]:
        return self._get_resume(resume_id, None)

    def update_resume_unscoped(
        self,
        resume_id: str,
        name: Optional[str] = None,
        content: Optional[str] = None,
    ) -> Optional[Resume]:
        return self._update_resume(resume_id, name, content, None)

    def delete_resume_unscoped(self, resume_id: str) -> bool:
        return self._delete_resume(resume_id, None)
