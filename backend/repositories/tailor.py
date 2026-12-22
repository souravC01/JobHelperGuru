import json
import uuid
from typing import Any, Dict, List, Optional, Sequence, Union

from backend.db.engine import DatabaseEngine
from backend.models_tailor import (
    ApplicationAnswer,
    DraftSections,
    SectionName,
    SectionRunStatus,
    TailoredDraft,
    TailoredExport,
    TemplateId,
    VaultGapItem,
    default_section_status,
)
from backend.repositories.base import require_user_id, row_get, utc_now_iso

VALID_TEMPLATE_IDS = frozenset({
    "classic_ats",
    "modern_minimal",
    "compact_1page",
    "executive_serif",
    "tech_structured",
})
VALID_SECTION_NAMES = frozenset({"skills", "work", "projects", "education"})
VALID_SECTION_RUN_STATUSES = frozenset({"pending", "complete", "failed"})


def _validate_template_id(template_id: str) -> str:
    if template_id not in VALID_TEMPLATE_IDS:
        raise ValueError(f"Unsupported template_id: {template_id}")
    return template_id


def _validate_section_status(
    updates: Dict[str, str],
) -> Dict[SectionName, SectionRunStatus]:
    validated: Dict[SectionName, SectionRunStatus] = {}
    for key, val in updates.items():
        if key not in VALID_SECTION_NAMES:
            raise ValueError(f"Unsupported section: {key}")
        if val not in VALID_SECTION_RUN_STATUSES:
            raise ValueError(f"Unsupported section status: {val}")
        validated[key] = val  # type: ignore[assignment]
    return validated


def _normalize_sections(
    sections: Optional[Union[DraftSections, Dict[str, Any]]],
) -> DraftSections:
    if sections is None:
        return DraftSections()
    if isinstance(sections, DraftSections):
        return sections
    return DraftSections.model_validate(sections)


def _normalize_coverage(
    coverage: Optional[Sequence[Union[VaultGapItem, Dict[str, Any]]]],
) -> List[VaultGapItem]:
    if not coverage:
        return []
    return [
        item if isinstance(item, VaultGapItem) else VaultGapItem.model_validate(item)
        for item in coverage
    ]


def _parse_json_dict(raw: Any) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {}


def _parse_str_list(raw: Any) -> List[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    except Exception:
        pass
    return []


def _parse_sections(raw: Any) -> DraftSections:
    parsed = _parse_json_dict(raw)
    if not parsed:
        return DraftSections()
    return DraftSections.model_validate(parsed)


def _parse_section_status(raw: Any) -> Dict[SectionName, SectionRunStatus]:
    merged = default_section_status()
    parsed = _parse_json_dict(raw)
    for key, val in parsed.items():
        if key in VALID_SECTION_NAMES and val in VALID_SECTION_RUN_STATUSES:
            merged[key] = val  # type: ignore[assignment]
    return merged


def _parse_coverage(raw: Any) -> List[VaultGapItem]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [VaultGapItem.model_validate(item) for item in parsed]
    except Exception:
        pass
    return []


def _row_to_draft(row: Any) -> TailoredDraft:
    return TailoredDraft(
        id=row_get(row, "id"),
        user_id=row_get(row, "user_id"),
        job_posting_id=row_get(row, "job_posting_id"),
        template_id=row_get(row, "template_id", "classic_ats"),
        sections=_parse_sections(row_get(row, "sections_json")),
        section_status=_parse_section_status(row_get(row, "section_status_json")),
        requirement_coverage=_parse_coverage(row_get(row, "requirement_coverage_json")),
        vault_hash=row_get(row, "vault_hash", "") or "",
        posting_revision=int(row_get(row, "posting_revision", 1) or 1),
        draft_revision=int(row_get(row, "draft_revision", 1) or 1),
        created_at=row_get(row, "created_at"),
        updated_at=row_get(row, "updated_at"),
    )


def _row_to_export(row: Any) -> TailoredExport:
    return TailoredExport(
        id=row_get(row, "id"),
        user_id=row_get(row, "user_id"),
        draft_id=row_get(row, "draft_id"),
        draft_revision=int(row_get(row, "draft_revision", 1) or 1),
        template_id=row_get(row, "template_id", "classic_ats"),
        docx_attachment_id=row_get(row, "docx_attachment_id"),
        pdf_attachment_id=row_get(row, "pdf_attachment_id"),
        page_count=int(row_get(row, "page_count", 1) or 1),
        fill_ratio=float(row_get(row, "fill_ratio", 0.0) or 0.0),
        created_at=row_get(row, "created_at"),
    )


def _row_to_answer(row: Any) -> ApplicationAnswer:
    answer_rev = int(row_get(row, "draft_revision", 1) or 1)
    current_rev = row_get(row, "current_draft_revision")
    is_stale = current_rev is not None and answer_rev != int(current_rev)
    return ApplicationAnswer(
        id=row_get(row, "id"),
        user_id=row_get(row, "user_id"),
        draft_id=row_get(row, "draft_id"),
        job_posting_id=row_get(row, "job_posting_id"),
        question=row_get(row, "question", "") or "",
        constraints=_parse_json_dict(row_get(row, "constraints_json")),
        answer_text=row_get(row, "answer_text", "") or "",
        citations=_parse_str_list(row_get(row, "citations_json")),
        needs_user_input=bool(row_get(row, "needs_user_input", False)),
        clarifying_question=row_get(row, "clarifying_question", "") or "",
        draft_revision=answer_rev,
        is_stale=is_stale,
        created_at=row_get(row, "created_at"),
        updated_at=row_get(row, "updated_at"),
    )


class TailorRepository:
    """Multi-tenant repository for tailored drafts, exports, and application answers.

    Every public method fails closed when user_id is missing or blank,
    and scopes every SQL query by user_id.
    """

    def __init__(self, engine: DatabaseEngine):
        self.engine = engine

    # --- Internal Cursor Helpers ---
    def _lock_user_for_update(self, cursor: Any, user_id: str) -> None:
        if self.engine.is_postgres:
            cursor.execute(
                "SELECT id FROM users WHERE id = %s FOR UPDATE",
                (user_id,),
            )

    def _posting_exists(self, cursor: Any, user_id: str, posting_id: str) -> bool:
        cursor.execute(
            self.engine.format_sql(
                "SELECT id FROM job_postings WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (posting_id, user_id),
        )
        return cursor.fetchone() is not None

    def _attachment_exists(self, cursor: Any, user_id: str, attachment_id: str) -> bool:
        cursor.execute(
            self.engine.format_sql(
                "SELECT id FROM attachments WHERE id = ? AND user_id = ? "
                "AND deletion_state = 'active' LIMIT 1"
            ),
            (attachment_id, user_id),
        )
        return cursor.fetchone() is not None

    def _get_draft_in_cursor(
        self, cursor: Any, user_id: str, draft_id: str
    ) -> Optional[TailoredDraft]:
        cursor.execute(
            self.engine.format_sql(
                "SELECT * FROM tailored_drafts WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (draft_id, user_id),
        )
        row = cursor.fetchone()
        return _row_to_draft(row) if row else None

    def _get_export_in_cursor(
        self, cursor: Any, user_id: str, export_id: str
    ) -> Optional[TailoredExport]:
        cursor.execute(
            self.engine.format_sql(
                "SELECT * FROM tailored_exports WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (export_id, user_id),
        )
        row = cursor.fetchone()
        return _row_to_export(row) if row else None

    # --- Drafts ---
    def create_draft(
        self,
        user_id: str,
        job_posting_id: str,
        vault_hash: str,
        template_id: TemplateId = "classic_ats",
        sections: Optional[Union[DraftSections, Dict[str, Any]]] = None,
        section_status: Optional[Dict[SectionName, SectionRunStatus]] = None,
        requirement_coverage: Optional[Sequence[Union[VaultGapItem, Dict[str, Any]]]] = None,
        posting_revision: int = 1,
    ) -> TailoredDraft:
        uid = require_user_id(user_id)
        _validate_template_id(template_id)
        normalized_sections = _normalize_sections(sections)
        effective_status = default_section_status()
        if section_status is not None:
            effective_status.update(_validate_section_status(section_status))
        normalized_coverage = _normalize_coverage(requirement_coverage)
        now = utc_now_iso()
        draft_id = str(uuid.uuid4())

        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            if not self._posting_exists(cursor, uid, job_posting_id):
                raise ValueError("Job posting not found for user.")
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO tailored_drafts ("
                    "id, user_id, job_posting_id, template_id, sections_json, "
                    "section_status_json, requirement_coverage_json, vault_hash, "
                    "posting_revision, draft_revision, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)"
                ),
                (
                    draft_id,
                    uid,
                    job_posting_id,
                    template_id,
                    json.dumps(normalized_sections.model_dump()),
                    json.dumps(effective_status),
                    json.dumps([item.model_dump() for item in normalized_coverage]),
                    vault_hash or "",
                    int(posting_revision),
                    now,
                    now,
                ),
            )

        return TailoredDraft(
            id=draft_id,
            user_id=uid,
            job_posting_id=job_posting_id,
            template_id=template_id,
            sections=normalized_sections,
            section_status=effective_status,
            requirement_coverage=normalized_coverage,
            vault_hash=vault_hash or "",
            posting_revision=int(posting_revision),
            draft_revision=1,
            created_at=now,
            updated_at=now,
        )

    def get_draft(self, user_id: str, draft_id: str) -> Optional[TailoredDraft]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            return self._get_draft_in_cursor(cursor, uid, draft_id)

    def list_drafts(
        self, user_id: str, job_posting_id: Optional[str] = None
    ) -> List[TailoredDraft]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            if job_posting_id is not None:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT * FROM tailored_drafts "
                        "WHERE user_id = ? AND job_posting_id = ? "
                        "ORDER BY updated_at DESC, created_at DESC, id ASC"
                    ),
                    (uid, job_posting_id),
                )
            else:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT * FROM tailored_drafts WHERE user_id = ? "
                        "ORDER BY updated_at DESC, created_at DESC, id ASC"
                    ),
                    (uid,),
                )
            return [_row_to_draft(row) for row in cursor.fetchall()]

    def save_draft_sections(
        self,
        user_id: str,
        draft_id: str,
        sections: Union[DraftSections, Dict[str, Any]],
        requirement_coverage: Optional[Sequence[Union[VaultGapItem, Dict[str, Any]]]] = None,
        section_status: Optional[Dict[SectionName, SectionRunStatus]] = None,
        vault_hash: Optional[str] = None,
        posting_revision: Optional[int] = None,
    ) -> Optional[TailoredDraft]:
        uid = require_user_id(user_id)
        normalized_sections = _normalize_sections(sections)
        validated_status = (
            _validate_section_status(section_status) if section_status is not None else None
        )
        normalized_coverage = (
            _normalize_coverage(requirement_coverage)
            if requirement_coverage is not None
            else None
        )
        now = utc_now_iso()

        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            existing = self._get_draft_in_cursor(cursor, uid, draft_id)
            if existing is None:
                return None

            assignments: List[str] = [
                "sections_json = ?",
                "draft_revision = draft_revision + 1",
                "updated_at = ?",
            ]
            values: List[Any] = [json.dumps(normalized_sections.model_dump()), now]

            if normalized_coverage is not None:
                assignments.append("requirement_coverage_json = ?")
                values.append(json.dumps([item.model_dump() for item in normalized_coverage]))
            if validated_status is not None:
                merged_status = dict(existing.section_status)
                merged_status.update(validated_status)
                assignments.append("section_status_json = ?")
                values.append(json.dumps(merged_status))
            if vault_hash is not None:
                assignments.append("vault_hash = ?")
                values.append(vault_hash)
            if posting_revision is not None:
                assignments.append("posting_revision = ?")
                values.append(int(posting_revision))

            values.extend([draft_id, uid])
            cursor.execute(
                self.engine.format_sql(
                    f"UPDATE tailored_drafts SET {', '.join(assignments)} "
                    "WHERE id = ? AND user_id = ?"
                ),
                tuple(values),
            )
            return self._get_draft_in_cursor(cursor, uid, draft_id)

    def update_section_status(
        self,
        user_id: str,
        draft_id: str,
        section: SectionName,
        status: SectionRunStatus,
    ) -> Optional[TailoredDraft]:
        uid = require_user_id(user_id)
        validated = _validate_section_status({section: status})
        now = utc_now_iso()

        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            existing = self._get_draft_in_cursor(cursor, uid, draft_id)
            if existing is None:
                return None
            merged_status = dict(existing.section_status)
            merged_status.update(validated)
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE tailored_drafts SET section_status_json = ?, updated_at = ? "
                    "WHERE id = ? AND user_id = ?"
                ),
                (json.dumps(merged_status), now, draft_id, uid),
            )
            return self._get_draft_in_cursor(cursor, uid, draft_id)

    def update_template(
        self,
        user_id: str,
        draft_id: str,
        template_id: TemplateId,
    ) -> Optional[TailoredDraft]:
        uid = require_user_id(user_id)
        _validate_template_id(template_id)
        now = utc_now_iso()

        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            if self._get_draft_in_cursor(cursor, uid, draft_id) is None:
                return None
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE tailored_drafts SET template_id = ?, updated_at = ? "
                    "WHERE id = ? AND user_id = ?"
                ),
                (template_id, now, draft_id, uid),
            )
            return self._get_draft_in_cursor(cursor, uid, draft_id)

    def delete_draft(self, user_id: str, draft_id: str) -> bool:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM tailored_drafts WHERE id = ? AND user_id = ?"
                ),
                (draft_id, uid),
            )
            return cursor.rowcount > 0

    # --- Exports ---
    def create_export(
        self,
        user_id: str,
        draft_id: str,
        draft_revision: int,
        template_id: TemplateId,
        docx_attachment_id: Optional[str] = None,
        pdf_attachment_id: Optional[str] = None,
        page_count: int = 1,
        fill_ratio: float = 0.0,
    ) -> TailoredExport:
        uid = require_user_id(user_id)
        _validate_template_id(template_id)
        now = utc_now_iso()
        export_id = str(uuid.uuid4())

        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            if self._get_draft_in_cursor(cursor, uid, draft_id) is None:
                raise ValueError("Draft not found for user.")
            if docx_attachment_id is not None and not self._attachment_exists(
                cursor, uid, docx_attachment_id
            ):
                raise ValueError("Attachment not found for user.")
            if pdf_attachment_id is not None and not self._attachment_exists(
                cursor, uid, pdf_attachment_id
            ):
                raise ValueError("Attachment not found for user.")

            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO tailored_exports ("
                    "id, user_id, draft_id, draft_revision, template_id, "
                    "docx_attachment_id, pdf_attachment_id, page_count, fill_ratio, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    export_id,
                    uid,
                    draft_id,
                    int(draft_revision),
                    template_id,
                    docx_attachment_id,
                    pdf_attachment_id,
                    int(page_count),
                    float(fill_ratio),
                    now,
                ),
            )

        return TailoredExport(
            id=export_id,
            user_id=uid,
            draft_id=draft_id,
            draft_revision=int(draft_revision),
            template_id=template_id,
            docx_attachment_id=docx_attachment_id,
            pdf_attachment_id=pdf_attachment_id,
            page_count=int(page_count),
            fill_ratio=float(fill_ratio),
            created_at=now,
        )

    def get_export(self, user_id: str, export_id: str) -> Optional[TailoredExport]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            return self._get_export_in_cursor(cursor, uid, export_id)

    def list_exports(
        self, user_id: str, draft_id: Optional[str] = None
    ) -> List[TailoredExport]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            if draft_id is not None:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT * FROM tailored_exports WHERE user_id = ? AND draft_id = ? "
                        "ORDER BY created_at DESC, id ASC"
                    ),
                    (uid, draft_id),
                )
            else:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT * FROM tailored_exports WHERE user_id = ? "
                        "ORDER BY created_at DESC, id ASC"
                    ),
                    (uid,),
                )
            return [_row_to_export(row) for row in cursor.fetchall()]

    def delete_export(self, user_id: str, export_id: str) -> bool:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM tailored_exports WHERE id = ? AND user_id = ?"
                ),
                (export_id, uid),
            )
            return cursor.rowcount > 0

    # --- Application Answers ---
    def create_answer(
        self,
        user_id: str,
        draft_id: str,
        job_posting_id: str,
        question: str,
        constraints: Optional[Dict[str, Any]] = None,
        answer_text: str = "",
        citations: Optional[Sequence[str]] = None,
        needs_user_input: bool = False,
        clarifying_question: str = "",
        draft_revision: Optional[int] = None,
    ) -> ApplicationAnswer:
        uid = require_user_id(user_id)
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question is required")
        clean_constraints = dict(constraints or {})
        clean_citations = [str(item) for item in (citations or [])]
        now = utc_now_iso()
        answer_id = str(uuid.uuid4())

        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            draft = self._get_draft_in_cursor(cursor, uid, draft_id)
            if draft is None:
                raise ValueError("Draft not found for user.")
            if not self._posting_exists(cursor, uid, job_posting_id):
                raise ValueError("Job posting not found for user.")
            if draft.job_posting_id != job_posting_id:
                raise ValueError("Draft does not belong to the specified job posting.")

            effective_rev = (
                int(draft_revision) if draft_revision is not None else int(draft.draft_revision)
            )
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO application_answers ("
                    "id, user_id, draft_id, job_posting_id, question, constraints_json, "
                    "answer_text, citations_json, needs_user_input, clarifying_question, "
                    "draft_revision, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    answer_id,
                    uid,
                    draft_id,
                    job_posting_id,
                    question,
                    json.dumps(clean_constraints),
                    answer_text or "",
                    json.dumps(clean_citations),
                    bool(needs_user_input),
                    clarifying_question or "",
                    effective_rev,
                    now,
                    now,
                ),
            )
            is_stale = effective_rev != int(draft.draft_revision)

        return ApplicationAnswer(
            id=answer_id,
            user_id=uid,
            draft_id=draft_id,
            job_posting_id=job_posting_id,
            question=question,
            constraints=clean_constraints,
            answer_text=answer_text or "",
            citations=clean_citations,
            needs_user_input=bool(needs_user_input),
            clarifying_question=clarifying_question or "",
            draft_revision=effective_rev,
            is_stale=is_stale,
            created_at=now,
            updated_at=now,
        )

    def list_answers(
        self, user_id: str, draft_id: Optional[str] = None
    ) -> List[ApplicationAnswer]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            if draft_id is not None:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT a.*, d.draft_revision AS current_draft_revision "
                        "FROM application_answers a "
                        "LEFT JOIN tailored_drafts d "
                        "ON d.id = a.draft_id AND d.user_id = a.user_id "
                        "WHERE a.user_id = ? AND a.draft_id = ? "
                        "ORDER BY a.created_at DESC, a.id ASC"
                    ),
                    (uid, draft_id),
                )
            else:
                cursor.execute(
                    self.engine.format_sql(
                        "SELECT a.*, d.draft_revision AS current_draft_revision "
                        "FROM application_answers a "
                        "LEFT JOIN tailored_drafts d "
                        "ON d.id = a.draft_id AND d.user_id = a.user_id "
                        "WHERE a.user_id = ? "
                        "ORDER BY a.created_at DESC, a.id ASC"
                    ),
                    (uid,),
                )
            return [_row_to_answer(row) for row in cursor.fetchall()]

    def delete_answer(self, user_id: str, answer_id: str) -> bool:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM application_answers WHERE id = ? AND user_id = ?"
                ),
                (answer_id, uid),
            )
            return cursor.rowcount > 0
