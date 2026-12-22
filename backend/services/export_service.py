import logging
import re
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Tuple

from backend.models import Application, ApplicationCreate, ApplicationStatus
from backend.models_tailor import TailoredExport, TemplateId
from backend.repositories.base import require_user_id
from backend.services.page_fitter import FitRenderResult, fit_and_render_resume
from backend.services.pdf_renderer import LibreOfficeUnavailableError

logger = logging.getLogger(__name__)

DOCX_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
PDF_MEDIA_TYPE = "application/pdf"
DEFAULT_MAX_USER_STORAGE_BYTES = 50 * 1024 * 1024

_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9]+")


class ExportStorageError(RuntimeError):
    """Raised when object storage fails to persist an export artifact."""


def _sanitize_segment(raw: Optional[str]) -> str:
    if not raw:
        return ""
    cleaned = _FILENAME_SAFE_RE.sub("_", raw.strip()).strip("_")
    return cleaned


def build_export_filename(
    contact_name: str,
    company: str,
    role: str,
    ext: Literal["docx", "pdf"],
) -> str:
    """Build a safe, deterministic export filename capped at 100 characters."""
    clean_ext = ext.lower().lstrip(".")
    if clean_ext not in ("docx", "pdf"):
        raise ValueError(f"Unsupported export file extension: {ext}")

    parts = [
        segment
        for segment in (
            _sanitize_segment(contact_name),
            _sanitize_segment(company),
            _sanitize_segment(role),
        )
        if segment
    ]
    stem = "_".join(parts) if parts else "Tailored_Resume"
    max_stem_len = 100 - len(clean_ext) - 1
    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].rstrip("_") or "Tailored_Resume"
    return f"{stem}.{clean_ext}"


class TailorExportService:
    """Orchestrates in-memory preview, atomic DOCX+PDF export persistence, download, and tracker linking."""

    def __init__(
        self,
        storage: Any,
        object_storage: Any,
        *,
        max_user_storage_bytes: int = DEFAULT_MAX_USER_STORAGE_BYTES,
        pdf_renderer: Optional[Callable] = None,
    ) -> None:
        self.storage = storage
        self.object_storage = object_storage
        self.max_user_storage_bytes = max_user_storage_bytes
        self.pdf_renderer = pdf_renderer

    def _cleanup_stored_attachment(
        self,
        user_id: str,
        attachment_id: str,
        file_key: Optional[str],
    ) -> None:
        blob_removed = True
        if file_key:
            try:
                blob_removed = bool(
                    self.object_storage.delete_file(file_key, user_id=user_id)
                )
                if not blob_removed:
                    logger.warning(
                        "Export rollback could not delete object %s for attachment %s",
                        file_key,
                        attachment_id,
                    )
            except Exception as exc:
                logger.warning(
                    "Export rollback failed deleting object %s for attachment %s: %s",
                    file_key,
                    attachment_id,
                    exc,
                )
                blob_removed = False
        try:
            if blob_removed:
                self.storage.delete_attachment(attachment_id, user_id=user_id)
            else:
                self.storage.update_attachment_deletion_state(
                    attachment_id, "failed", user_id=user_id
                )
        except Exception as exc:
            logger.warning(
                "Export rollback failed updating attachment %s cleanup state: %s",
                attachment_id,
                exc,
            )

    def _store_artifact(
        self,
        user_id: str,
        content_bytes: bytes,
        filename: str,
        content_type: str,
        stored_records: List[Tuple[str, Optional[str]]],
    ) -> str:
        storage_backend = "r2" if self.object_storage.is_configured else "local"
        attachment = self.storage.reserve_upload_bytes(
            user_id=user_id,
            size_bytes=len(content_bytes),
            max_storage_bytes=self.max_user_storage_bytes,
            max_resumes=None,
            original_filename=filename,
            content_type=content_type,
            storage_backend=storage_backend,
        )
        record_idx = len(stored_records)
        stored_records.append((attachment.id, None))

        try:
            file_key = self.object_storage.upload_file(
                content_bytes=content_bytes,
                filename=filename,
                content_type=content_type,
                user_id=user_id,
            )
        except Exception as exc:
            raise ExportStorageError("Failed to upload export artifact.") from exc

        if not file_key:
            raise ExportStorageError("Object storage did not return a file key.")

        stored_records[record_idx] = (attachment.id, file_key)
        self.storage.finalize_attachment(
            attachment_id=attachment.id,
            object_key=file_key,
            storage_backend=storage_backend,
            user_id=user_id,
        )
        return attachment.id

    def preview_draft(
        self,
        user_id: str,
        draft_id: str,
        *,
        template_id: Optional[TemplateId] = None,
    ) -> FitRenderResult:
        """Render and fit a draft strictly in memory without persisting blobs or DB rows."""
        uid = require_user_id(user_id)
        draft = self.storage.tailor.get_draft(uid, draft_id)
        if draft is None:
            raise LookupError("Tailored draft not found.")
        snapshot = self.storage.vault.get_approved_snapshot(uid)
        return fit_and_render_resume(
            draft,
            snapshot.contact_profile,
            template_id=template_id,
            vault_snapshot=snapshot,
            pdf_renderer=self.pdf_renderer,
        )

    def export_draft(
        self,
        user_id: str,
        draft_id: str,
        *,
        template_id: Optional[TemplateId] = None,
        application_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Render, atomically persist DOCX (and PDF when available), and optionally link to an application."""
        uid = require_user_id(user_id)
        draft = self.storage.tailor.get_draft(uid, draft_id)
        if draft is None:
            raise LookupError("Tailored draft not found.")

        clean_app_id = (application_id or "").strip() or None
        if clean_app_id is not None:
            owned_app = self.storage.applications.get_application(
                clean_app_id, user_id=uid
            )
            if owned_app is None:
                raise LookupError("Application not found.")

        posting = self.storage.jobs.get_posting(uid, draft.job_posting_id)
        snapshot = self.storage.vault.get_approved_snapshot(uid)
        fit = fit_and_render_resume(
            draft,
            snapshot.contact_profile,
            template_id=template_id,
            vault_snapshot=snapshot,
            pdf_renderer=self.pdf_renderer,
        )

        contact_name = snapshot.contact_profile.full_name or ""
        company = (posting.company if posting else "") or ""
        role = (posting.title if posting else "") or ""
        docx_filename = build_export_filename(contact_name, company, role, "docx")
        pdf_filename = build_export_filename(contact_name, company, role, "pdf")

        stored_records: List[Tuple[str, Optional[str]]] = []
        created_export_id: Optional[str] = None
        try:
            docx_att_id = self._store_artifact(
                uid,
                fit.docx_bytes,
                docx_filename,
                DOCX_MEDIA_TYPE,
                stored_records,
            )
            pdf_att_id: Optional[str] = None
            if fit.pdf_bytes:
                pdf_att_id = self._store_artifact(
                    uid,
                    fit.pdf_bytes,
                    pdf_filename,
                    PDF_MEDIA_TYPE,
                    stored_records,
                )

            export = self.storage.tailor.create_export(
                uid,
                draft_id=draft.id,
                draft_revision=draft.draft_revision,
                template_id=fit.template_id,
                docx_attachment_id=docx_att_id,
                pdf_attachment_id=pdf_att_id,
                page_count=fit.page_count,
                fill_ratio=fit.fill_ratio,
            )
            created_export_id = export.id

            if clean_app_id is not None:
                updated_app = self.storage.applications.update_application(
                    clean_app_id,
                    {"tailored_export_id": export.id},
                    user_id=uid,
                )
                if updated_app is None:
                    raise LookupError("Application not found.")
        except Exception:
            if created_export_id:
                try:
                    self.storage.tailor.delete_export(uid, created_export_id)
                except Exception as exc:
                    logger.warning(
                        "Export rollback failed deleting export %s: %s",
                        created_export_id,
                        exc,
                    )
            for att_id, f_key in reversed(stored_records):
                self._cleanup_stored_attachment(uid, att_id, f_key)
            raise

        return {
            "export": export,
            "docx_download_url": f"/api/tailor/exports/{export.id}/download?format=docx",
            "pdf_download_url": (
                f"/api/tailor/exports/{export.id}/download?format=pdf"
                if export.pdf_attachment_id
                else None
            ),
            "pdf_available": bool(export.pdf_attachment_id),
            "estimated_only": fit.estimated_only,
            "adjustments": fit.adjustments,
            "trimmed_bullet_ids": fit.trimmed_bullet_ids,
            "can_expand_from_vault": fit.can_expand_from_vault,
            "suggested_vault_entry_ids": fit.suggested_vault_entry_ids,
        }

    def download_export(
        self,
        user_id: str,
        export_id: str,
        fmt: Literal["docx", "pdf"],
    ) -> Tuple[bytes, str, str]:
        """Load an owned export's binary artifact, filename, and MIME media type."""
        uid = require_user_id(user_id)
        if fmt not in ("docx", "pdf"):
            raise ValueError(f"Unsupported export format: {fmt}")

        export = self.storage.tailor.get_export(uid, export_id)
        if export is None:
            raise LookupError("Tailored export not found.")

        if fmt == "pdf":
            if not export.pdf_attachment_id:
                raise LibreOfficeUnavailableError(
                    "PDF file is not available for this export."
                )
            att_id = export.pdf_attachment_id
            media_type = PDF_MEDIA_TYPE
            fallback_filename = "Tailored_Resume.pdf"
        else:
            if not export.docx_attachment_id:
                raise LookupError("DOCX file is not available for this export.")
            att_id = export.docx_attachment_id
            media_type = DOCX_MEDIA_TYPE
            fallback_filename = "Tailored_Resume.docx"

        attachment = self.storage.get_attachment(att_id, user_id=uid)
        if (
            attachment is None
            or attachment.deletion_state != "active"
            or not attachment.object_key
        ):
            raise LookupError("Export file is no longer available.")

        file_bytes = self.object_storage.get_file(attachment.object_key, user_id=uid)
        if not file_bytes:
            raise LookupError("Export file was not found in storage.")

        filename = (attachment.original_filename or "").strip() or fallback_filename
        return file_bytes, filename, media_type

    def link_to_application(
        self,
        user_id: str,
        export_id: str,
        *,
        application_id: Optional[str] = None,
        status: ApplicationStatus = ApplicationStatus.WISHLIST,
    ) -> Application:
        """Link an owned export to an existing or newly created tracker application."""
        uid = require_user_id(user_id)
        export = self.storage.tailor.get_export(uid, export_id)
        if export is None:
            raise LookupError("Tailored export not found.")

        clean_app_id = (application_id or "").strip() or None
        if clean_app_id is not None:
            existing = self.storage.applications.get_application(
                clean_app_id, user_id=uid
            )
            if existing is None:
                raise LookupError("Application not found.")
            updated = self.storage.applications.update_application(
                clean_app_id,
                {"tailored_export_id": export.id},
                user_id=uid,
            )
            if updated is None:
                raise LookupError("Application not found.")
            return updated

        draft = self.storage.tailor.get_draft(uid, export.draft_id)
        if draft is None:
            raise LookupError("Tailored draft not found.")
        posting = self.storage.jobs.get_posting(uid, draft.job_posting_id)
        if posting is None:
            raise LookupError("Job posting not found.")

        company = (posting.company or "").strip() or "Unknown Company"
        role = (posting.title or "").strip() or "Software Engineer"
        existing = self.storage.applications.find_existing_application(
            posting.source_url,
            company,
            role,
            user_id=uid,
        )
        if existing is not None:
            updated = self.storage.applications.update_application(
                existing.id,
                {"tailored_export_id": export.id},
                user_id=uid,
            )
            return updated if updated is not None else existing

        required_skills: List[str] = []
        seen_skills: set[str] = set()
        for req in posting.requirements:
            for skill in req.skills:
                cleaned = (skill or "").strip()
                if cleaned and cleaned.lower() not in seen_skills:
                    seen_skills.add(cleaned.lower())
                    required_skills.append(cleaned)

        app_create = ApplicationCreate(
            company=company,
            role=role,
            status=status,
            location=(posting.location or "").strip() or "Unknown",
            salary=(posting.salary_range or "").strip() or "Not specified",
            url=(posting.source_url or "").strip(),
            required_skills=required_skills,
            tailored_export_id=export.id,
        )
        return self.storage.applications.add_application(app_create, user_id=uid)

    def _delete_export_attachments_and_unlink(
        self,
        user_id: str,
        exports: Sequence[TailoredExport],
    ) -> None:
        uid = require_user_id(user_id)
        export_ids = [exp.id for exp in exports if exp.id]
        attachment_ids = list(
            dict.fromkeys(
                att_id.strip()
                for exp in exports
                for att_id in (exp.docx_attachment_id, exp.pdf_attachment_id)
                if isinstance(att_id, str) and att_id.strip()
            )
        )

        if export_ids:
            self.storage.applications.clear_tailored_export_references(uid, export_ids)

        for att_id in attachment_ids:
            attachment = self.storage.get_attachment(att_id, user_id=uid)
            if attachment is None:
                continue

            try:
                self.storage.update_attachment_deletion_state(
                    attachment.id, "pending", user_id=uid
                )
            except Exception as exc:
                logger.warning(
                    "Export cleanup failed marking attachment %s pending: %s",
                    attachment.id,
                    exc,
                )

            blob_removed = True
            if attachment.object_key:
                try:
                    blob_removed = bool(
                        self.object_storage.delete_file(
                            attachment.object_key, user_id=uid
                        )
                    )
                    if not blob_removed:
                        logger.warning(
                            "Export cleanup could not delete object %s for attachment %s",
                            attachment.object_key,
                            attachment.id,
                        )
                except Exception as exc:
                    logger.warning(
                        "Export cleanup failed deleting object %s for attachment %s: %s",
                        attachment.object_key,
                        attachment.id,
                        exc,
                    )
                    blob_removed = False

            try:
                if blob_removed:
                    self.storage.delete_attachment(attachment.id, user_id=uid)
                else:
                    self.storage.update_attachment_deletion_state(
                        attachment.id, "failed", user_id=uid
                    )
            except Exception as exc:
                logger.warning(
                    "Export cleanup failed updating attachment %s state: %s",
                    attachment.id,
                    exc,
                )

    def delete_draft_with_cleanup(self, user_id: str, draft_id: str) -> bool:
        """Delete an owned draft after unlinking applications and removing export blobs/attachments."""
        uid = require_user_id(user_id)
        draft = self.storage.tailor.get_draft(uid, draft_id)
        if draft is None:
            return False
        exports = self.storage.tailor.list_exports(uid, draft_id=draft_id)
        self._delete_export_attachments_and_unlink(uid, exports)
        return self.storage.tailor.delete_draft(uid, draft_id)

    def delete_job_with_cleanup(self, user_id: str, job_id: str) -> bool:
        """Delete an owned job posting after unlinking applications and removing all export blobs/attachments."""
        uid = require_user_id(user_id)
        posting = self.storage.jobs.get_posting(uid, job_id)
        if posting is None:
            return False
        drafts = self.storage.tailor.list_drafts(uid, job_posting_id=job_id)
        exports: List[TailoredExport] = []
        for draft in drafts:
            exports.extend(self.storage.tailor.list_exports(uid, draft_id=draft.id))
        self._delete_export_attachments_and_unlink(uid, exports)
        return self.storage.jobs.delete_posting(uid, job_id)
