import hashlib
import json
import uuid
from typing import Any, Dict, List, Optional, Sequence, Union

from backend.db.engine import DatabaseEngine
from backend.models_tailor import JobPosting, PostingRequirement
from backend.repositories.base import (
    canonical_posting_url,
    require_user_id,
    row_get,
    utc_now_iso,
)


def _normalize_requirements(
    requirements: Optional[Sequence[Union[PostingRequirement, Dict[str, Any]]]],
) -> List[PostingRequirement]:
    if not requirements:
        return []
    return [
        item
        if isinstance(item, PostingRequirement)
        else PostingRequirement.model_validate(item)
        for item in requirements
    ]


def _parse_requirements(raw: Any) -> List[PostingRequirement]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [PostingRequirement.model_validate(item) for item in parsed]
    except Exception:
        pass
    return []


def _row_to_posting(row: Any) -> JobPosting:
    return JobPosting(
        id=row_get(row, "id"),
        user_id=row_get(row, "user_id"),
        source_url=row_get(row, "source_url", "") or "",
        canonical_url=row_get(row, "canonical_url"),
        title=row_get(row, "title", "") or "",
        company=row_get(row, "company", "") or "",
        location=row_get(row, "location", "") or "",
        work_mode=row_get(row, "work_mode", "") or "",
        salary_range=row_get(row, "salary_range", "") or "",
        raw_text=row_get(row, "raw_text", "") or "",
        posting_hash=row_get(row, "posting_hash", "") or "",
        requirements=_parse_requirements(row_get(row, "requirements_json")),
        revision=int(row_get(row, "revision", 1) or 1),
        created_at=row_get(row, "created_at"),
        updated_at=row_get(row, "updated_at"),
    )


class JobsRepository:
    """Multi-tenant repository for ingested job postings.

    Every public method fails closed when user_id is missing or blank,
    and scopes every SQL query by user_id.
    """

    def __init__(self, engine: DatabaseEngine):
        self.engine = engine

    def _lock_user_for_update(self, cursor: Any, user_id: str) -> None:
        if self.engine.is_postgres:
            cursor.execute(
                "SELECT id FROM users WHERE id = %s FOR UPDATE",
                (user_id,),
            )

    def _get_posting_in_cursor(
        self, cursor: Any, user_id: str, posting_id: str
    ) -> Optional[JobPosting]:
        cursor.execute(
            self.engine.format_sql(
                "SELECT * FROM job_postings WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (posting_id, user_id),
        )
        row = cursor.fetchone()
        return _row_to_posting(row) if row else None

    def create_posting(
        self,
        user_id: str,
        raw_text: str,
        source_url: str = "",
        canonical_url: Optional[str] = None,
        title: str = "",
        company: str = "",
        location: str = "",
        work_mode: str = "",
        salary_range: str = "",
        posting_hash: Optional[str] = None,
        requirements: Optional[Sequence[Union[PostingRequirement, Dict[str, Any]]]] = None,
    ) -> JobPosting:
        uid = require_user_id(user_id)
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise ValueError("raw_text is required")
        clean_source_url = (source_url or "").strip()
        effective_canonical_url = (
            canonical_url
            if canonical_url is not None
            else canonical_posting_url(clean_source_url)
        )
        effective_hash = (
            posting_hash
            if posting_hash is not None
            else hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        )
        normalized_reqs = _normalize_requirements(requirements)
        reqs_json = json.dumps([req.model_dump() for req in normalized_reqs])
        now = utc_now_iso()
        posting_id = str(uuid.uuid4())

        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO job_postings ("
                    "id, user_id, source_url, canonical_url, title, company, "
                    "location, work_mode, salary_range, raw_text, posting_hash, "
                    "requirements_json, revision, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)"
                ),
                (
                    posting_id,
                    uid,
                    clean_source_url,
                    effective_canonical_url,
                    title or "",
                    company or "",
                    location or "",
                    work_mode or "",
                    salary_range or "",
                    raw_text,
                    effective_hash,
                    reqs_json,
                    now,
                    now,
                ),
            )

        return JobPosting(
            id=posting_id,
            user_id=uid,
            source_url=clean_source_url,
            canonical_url=effective_canonical_url,
            title=title or "",
            company=company or "",
            location=location or "",
            work_mode=work_mode or "",
            salary_range=salary_range or "",
            raw_text=raw_text,
            posting_hash=effective_hash,
            requirements=normalized_reqs,
            revision=1,
            created_at=now,
            updated_at=now,
        )

    def get_posting(self, user_id: str, posting_id: str) -> Optional[JobPosting]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            return self._get_posting_in_cursor(cursor, uid, posting_id)

    def list_postings(self, user_id: str) -> List[JobPosting]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM job_postings WHERE user_id = ? "
                    "ORDER BY created_at DESC, id ASC"
                ),
                (uid,),
            )
            return [_row_to_posting(row) for row in cursor.fetchall()]

    def update_requirements(
        self,
        user_id: str,
        posting_id: str,
        requirements: Sequence[Union[PostingRequirement, Dict[str, Any]]],
        title: Optional[str] = None,
        company: Optional[str] = None,
        location: Optional[str] = None,
        work_mode: Optional[str] = None,
        salary_range: Optional[str] = None,
    ) -> Optional[JobPosting]:
        uid = require_user_id(user_id)
        normalized_reqs = _normalize_requirements(requirements)
        reqs_json = json.dumps([req.model_dump() for req in normalized_reqs])

        assignments: List[str] = ["requirements_json = ?", "revision = revision + 1"]
        values: List[Any] = [reqs_json]
        for col, val in (
            ("title", title),
            ("company", company),
            ("location", location),
            ("work_mode", work_mode),
            ("salary_range", salary_range),
        ):
            if val is not None:
                assignments.append(f"{col} = ?")
                values.append(val)

        now = utc_now_iso()
        assignments.append("updated_at = ?")
        values.append(now)
        values.extend([posting_id, uid])

        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            if self._get_posting_in_cursor(cursor, uid, posting_id) is None:
                return None
            cursor.execute(
                self.engine.format_sql(
                    f"UPDATE job_postings SET {', '.join(assignments)} "
                    "WHERE id = ? AND user_id = ?"
                ),
                tuple(values),
            )
            return self._get_posting_in_cursor(cursor, uid, posting_id)

    def delete_posting(self, user_id: str, posting_id: str) -> bool:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM job_postings WHERE id = ? AND user_id = ?"
                ),
                (posting_id, uid),
            )
            return cursor.rowcount > 0
