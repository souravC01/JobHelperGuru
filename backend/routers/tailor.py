import logging
from typing import Any, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from backend.models import Application, ApplicationStatus, User
from backend.models_tailor import (
    ApplicationAnswer,
    CoverLetterDraftV3,
    SectionName,
    TailoredDraft,
    TailoredExport,
    TemplateId,
)
from backend.routers.auth import get_current_user
from backend.services.ai_engine import UpstreamAIError
from backend.services.export_service import (
    DEFAULT_MAX_USER_STORAGE_BYTES,
    ExportStorageError,
    PDF_MEDIA_TYPE,
    TailorExportService,
)
from backend.services.outreach_v3 import OutreachV3Service
from backend.services.page_fitter import ExportBlockedError
from backend.services.pdf_renderer import (
    LibreOfficeUnavailableError,
    PdfConversionError,
    render_docx_to_pdf,
)
from backend.services.rate_limiter import RateLimiter
from backend.services.resume_files import format_content_disposition
from backend.services.resume_templates import list_template_metadata
from backend.services.tailoring import TailoringService, draft_has_bullet

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tailor", tags=["tailor"])

ALL_SECTIONS: Tuple[SectionName, ...] = ("skills", "work", "projects", "education")
SectionParam = Literal["skills", "work", "projects", "education", "all"]
MAX_ERROR_MESSAGE_CHARS = 400


class DraftCreateRequest(BaseModel):
    job_posting_id: str = Field(..., min_length=1, max_length=128)
    template_id: TemplateId = "classic_ats"


class TemplateSwitchRequest(BaseModel):
    template_id: TemplateId


class BulletUpdateRequest(BaseModel):
    text: Optional[str] = Field(default=None, max_length=500)
    confirm: Optional[bool] = None
    remove: bool = False
    save_to_vault: bool = False


class BulletRegenerateRequest(BaseModel):
    target_keyword: Optional[str] = Field(default=None, max_length=200)
    instruction: Optional[str] = Field(default=None, max_length=500)


class ApplicationAnswerRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    word_limit: Optional[int] = Field(default=None, gt=0, le=5000)
    char_limit: Optional[int] = Field(default=None, gt=0, le=20000)
    tone: str = Field(default="professional", max_length=40)


class PreviewRequest(BaseModel):
    template_id: Optional[TemplateId] = None


class ExportDraftRequest(BaseModel):
    template_id: Optional[TemplateId] = None
    application_id: Optional[str] = Field(default=None, max_length=128)


class LinkApplicationRequest(BaseModel):
    application_id: Optional[str] = Field(default=None, max_length=128)
    status: ApplicationStatus = ApplicationStatus.WISHLIST


def _get_storage():
    from backend import main
    return main.storage


def _get_object_storage():
    from backend import main
    return main.object_storage


def _get_max_user_storage_bytes() -> int:
    from backend import main
    return int(getattr(main, "MAX_USER_STORAGE_BYTES", DEFAULT_MAX_USER_STORAGE_BYTES))


def _get_pdf_renderer():
    def _render(docx_bytes: bytes, margin_top_in: float, margin_bottom_in: float):
        return render_docx_to_pdf(
            docx_bytes,
            margin_top_in=margin_top_in,
            margin_bottom_in=margin_bottom_in,
        )

    return _render


def _get_ai_engine(user_id: str):
    from backend import main
    return main.get_ai_engine(user_id=user_id)


def _check_ai_rate_limit(storage: Any, user_id: str) -> None:
    limiter = RateLimiter(storage)
    allowed, _, retry_after = limiter.check(
        "user_ai_ops", user_id, limit=30, window_seconds=60
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many AI operations requested. Please wait before retrying.",
            headers={"Retry-After": str(int(retry_after))},
        )


def _check_answer_write_rate_limit(storage: Any, user_id: str) -> None:
    limiter = RateLimiter(storage)
    allowed, _, retry_after = limiter.check(
        "user_answer_writes", user_id, limit=60, window_seconds=60
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many application answer requests. Please wait before retrying.",
            headers={"Retry-After": str(int(retry_after))},
        )


def _check_export_rate_limit(storage: Any, user_id: str) -> None:
    limiter = RateLimiter(storage)
    allowed, _, retry_after = limiter.check(
        "user_export_ops", user_id, limit=20, window_seconds=60
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many export or preview operations requested. Please wait before retrying.",
            headers={"Retry-After": str(int(retry_after))},
        )


def _require_configured_ai_engine(user_id: str) -> Any:
    ai = _get_ai_engine(user_id)
    api_key = (getattr(ai, "api_key", "") or "").strip()
    model_name = (getattr(ai, "model_name", "") or "").strip()
    if not api_key or model_name.lower() in {"offline-heuristic", "offline"}:
        raise HTTPException(
            status_code=409,
            detail={
                "error_type": "ai_provider_required",
                "message": (
                    "An active AI provider API key is required for this tailoring operation. "
                    "Configure a provider key and disable offline mode in Settings."
                ),
            },
        )
    return ai


def _safe_ai_error_message(exc: Exception, ai: Any) -> str:
    msg = str(exc) or "Upstream AI provider request failed."
    api_key = (getattr(ai, "api_key", "") or "").strip()
    if api_key and api_key in msg:
        msg = msg.replace(api_key, "[REDACTED]")
    if len(msg) > MAX_ERROR_MESSAGE_CHARS:
        msg = msg[:MAX_ERROR_MESSAGE_CHARS]
    return msg


def _tailoring_service(storage: Any) -> TailoringService:
    return TailoringService(storage.vault, storage.jobs, storage.tailor)


def _outreach_service(storage: Any) -> OutreachV3Service:
    return OutreachV3Service(storage.vault, storage.jobs, storage.tailor)


def _export_service(storage: Any) -> TailorExportService:
    return TailorExportService(
        storage,
        _get_object_storage(),
        max_user_storage_bytes=_get_max_user_storage_bytes(),
        pdf_renderer=_get_pdf_renderer(),
    )


@router.get("/templates")
def list_templates():
    return list_template_metadata()


@router.post("/drafts", response_model=TailoredDraft)
def create_draft(
    req: DraftCreateRequest,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    service = _tailoring_service(storage)
    try:
        return service.create_draft(
            current_user.id,
            req.job_posting_id,
            template_id=req.template_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/drafts", response_model=List[TailoredDraft])
def list_drafts(
    job_posting_id: Optional[str] = None,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    return storage.tailor.list_drafts(
        current_user.id, job_posting_id=job_posting_id
    )


@router.get("/drafts/{draft_id}")
def get_draft(draft_id: str, current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    service = _tailoring_service(storage)
    try:
        return service.get_draft_detail(current_user.id, draft_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.delete("/drafts/{draft_id}")
def delete_draft(draft_id: str, current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    if not _export_service(storage).delete_draft_with_cleanup(current_user.id, draft_id):
        raise HTTPException(status_code=404, detail="Tailored draft not found.")
    return {"success": True}


@router.post("/drafts/{draft_id}/sections/{section}")
def generate_draft_section(
    draft_id: str,
    section: SectionParam,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    if storage.tailor.get_draft(current_user.id, draft_id) is None:
        raise HTTPException(status_code=404, detail="Tailored draft not found.")

    ai = _require_configured_ai_engine(current_user.id)
    service = _tailoring_service(storage)

    if section != "all":
        _check_ai_rate_limit(storage, current_user.id)
        try:
            service.generate_section(current_user.id, draft_id, section, ai)
        except HTTPException:
            raise
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except UpstreamAIError as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": _safe_ai_error_message(exc, ai),
                    "error_type": "ai_api_error",
                    "model_name": getattr(ai, "model_name", ""),
                },
            )
        except Exception:
            raise HTTPException(status_code=500, detail="Internal server error.")
        return service.get_draft_detail(current_user.id, draft_id)

    try:
        snapshot = storage.vault.get_approved_snapshot(current_user.id)
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error.")
    if len(snapshot.facts) < 1:
        raise HTTPException(
            status_code=400,
            detail="Approve at least one fact in your Vault before generating a tailored resume.",
        )

    succeeded_count = 0
    value_errors: Dict[str, str] = {}
    ai_errors: Dict[str, str] = {}

    for sec in ALL_SECTIONS:
        _check_ai_rate_limit(storage, current_user.id)
        try:
            service.generate_section(current_user.id, draft_id, sec, ai)
            succeeded_count += 1
        except HTTPException:
            raise
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            value_errors[sec] = str(exc)
        except UpstreamAIError as exc:
            ai_errors[sec] = _safe_ai_error_message(exc, ai)
        except Exception:
            raise HTTPException(status_code=500, detail="Internal server error.")

    if succeeded_count == 0:
        if ai_errors:
            first_msg = next(iter(ai_errors.values()))
            raise HTTPException(
                status_code=502,
                detail={
                    "message": first_msg,
                    "error_type": "ai_api_error",
                    "model_name": getattr(ai, "model_name", ""),
                },
            )
        if value_errors:
            first_val = next(iter(value_errors.values()))
            raise HTTPException(status_code=400, detail=first_val)

    return service.get_draft_detail(current_user.id, draft_id)


@router.patch("/drafts/{draft_id}/template")
def switch_template(
    draft_id: str,
    req: TemplateSwitchRequest,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    service = _tailoring_service(storage)
    try:
        service.switch_template(current_user.id, draft_id, req.template_id)
        return service.get_draft_detail(current_user.id, draft_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/drafts/{draft_id}/bullets/{bullet_id}")
def update_bullet(
    draft_id: str,
    bullet_id: str,
    req: BulletUpdateRequest,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    service = _tailoring_service(storage)
    try:
        service.update_bullet(
            current_user.id,
            draft_id,
            bullet_id,
            text=req.text,
            confirm=req.confirm,
            remove=req.remove,
            save_to_vault=req.save_to_vault,
        )
        return service.get_draft_detail(current_user.id, draft_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/drafts/{draft_id}/bullets/{bullet_id}/regenerate")
def regenerate_bullet(
    draft_id: str,
    bullet_id: str,
    req: Optional[BulletRegenerateRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    draft = storage.tailor.get_draft(current_user.id, draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="Tailored draft not found.")
    if not draft_has_bullet(draft, bullet_id):
        raise HTTPException(status_code=404, detail=f"Bullet not found: {bullet_id}")

    ai = _require_configured_ai_engine(current_user.id)
    _check_ai_rate_limit(storage, current_user.id)

    service = _tailoring_service(storage)
    try:
        service.regenerate_bullet(
            current_user.id,
            draft_id,
            bullet_id,
            target_keyword=req.target_keyword if req is not None else None,
            instruction=req.instruction if req is not None else None,
            ai_engine=ai,
        )
        return service.get_draft_detail(current_user.id, draft_id)
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except UpstreamAIError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": _safe_ai_error_message(exc, ai),
                "error_type": "ai_api_error",
                "model_name": getattr(ai, "model_name", ""),
            },
        )
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.post("/drafts/{draft_id}/cover-letter", response_model=CoverLetterDraftV3)
def generate_cover_letter(
    draft_id: str,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    if storage.tailor.get_draft(current_user.id, draft_id) is None:
        raise HTTPException(status_code=404, detail="Tailored draft not found.")

    ai = _require_configured_ai_engine(current_user.id)
    _check_ai_rate_limit(storage, current_user.id)

    service = _outreach_service(storage)
    try:
        return service.generate_cover_letter(current_user.id, draft_id, ai)
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except UpstreamAIError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": _safe_ai_error_message(exc, ai),
                "error_type": "ai_api_error",
                "model_name": getattr(ai, "model_name", ""),
            },
        )
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.post("/drafts/{draft_id}/answers", response_model=ApplicationAnswer)
def create_answer(
    draft_id: str,
    req: ApplicationAnswerRequest,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    if storage.tailor.get_draft(current_user.id, draft_id) is None:
        raise HTTPException(status_code=404, detail="Tailored draft not found.")

    service = _outreach_service(storage)
    try:
        needs_llm = service.requires_llm_for_answer(
            current_user.id, draft_id, req.question
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error.")

    ai: Any = None
    if needs_llm:
        ai = _require_configured_ai_engine(current_user.id)
        _check_ai_rate_limit(storage, current_user.id)
    else:
        _check_answer_write_rate_limit(storage, current_user.id)

    try:
        return service.draft_answer(
            current_user.id,
            draft_id,
            question=req.question,
            word_limit=req.word_limit,
            char_limit=req.char_limit,
            tone=req.tone,
            ai_engine=ai,
        )
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except UpstreamAIError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": _safe_ai_error_message(exc, ai),
                "error_type": "ai_api_error",
                "model_name": getattr(ai, "model_name", ""),
            },
        )
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.get("/drafts/{draft_id}/answers", response_model=List[ApplicationAnswer])
def list_answers(
    draft_id: str,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    service = _outreach_service(storage)
    try:
        return service.list_answers(current_user.id, draft_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/drafts/{draft_id}/preview")
def preview_draft(
    draft_id: str,
    format: Literal["pdf", "meta"] = "pdf",
    req: Optional[PreviewRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    if storage.tailor.get_draft(current_user.id, draft_id) is None:
        raise HTTPException(status_code=404, detail="Tailored draft not found.")

    _check_export_rate_limit(storage, current_user.id)
    service = _export_service(storage)
    try:
        fit = service.preview_draft(
            current_user.id,
            draft_id,
            template_id=req.template_id if req is not None else None,
        )
    except HTTPException:
        raise
    except ExportBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error_type": "export_blocked",
                "message": str(exc),
                "export_readiness": exc.readiness.model_dump(),
            },
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except PdfConversionError:
        logger.exception("PDF preview conversion failed for draft %s", draft_id)
        raise HTTPException(
            status_code=500,
            detail="PDF rendering failed. Please try again or export DOCX.",
        )
    except Exception:
        logger.exception("Unexpected error during draft preview for draft %s", draft_id)
        raise HTTPException(status_code=500, detail="Internal server error.")

    if format == "meta":
        return {
            "template_id": fit.template_id,
            "page_count": fit.page_count,
            "fill_ratio": fit.fill_ratio,
            "pdf_available": fit.pdf_available,
            "estimated_only": fit.estimated_only,
            "adjustments": fit.adjustments,
            "trimmed_bullet_ids": fit.trimmed_bullet_ids,
            "can_expand_from_vault": fit.can_expand_from_vault,
            "suggested_vault_entry_ids": fit.suggested_vault_entry_ids,
        }

    if not fit.pdf_bytes:
        raise HTTPException(
            status_code=503,
            detail={
                "error_type": "pdf_renderer_unavailable",
                "message": (
                    "Headless LibreOffice is required for PDF preview. "
                    "You can still export DOCX."
                ),
            },
        )

    return Response(
        content=fit.pdf_bytes,
        media_type=PDF_MEDIA_TYPE,
        headers={
            "X-Page-Count": str(fit.page_count),
            "X-Fill-Ratio": f"{fit.fill_ratio:.4f}",
            "X-Template-Id": fit.template_id,
            "X-Trimmed-Bullets": str(len(fit.trimmed_bullet_ids)),
            "Access-Control-Expose-Headers": (
                "X-Page-Count, X-Fill-Ratio, X-Template-Id, X-Trimmed-Bullets"
            ),
        },
    )


@router.post("/drafts/{draft_id}/export")
def export_draft(
    draft_id: str,
    req: Optional[ExportDraftRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    if storage.tailor.get_draft(current_user.id, draft_id) is None:
        raise HTTPException(status_code=404, detail="Tailored draft not found.")

    _check_export_rate_limit(storage, current_user.id)
    service = _export_service(storage)
    try:
        return service.export_draft(
            current_user.id,
            draft_id,
            template_id=req.template_id if req is not None else None,
            application_id=req.application_id if req is not None else None,
        )
    except HTTPException:
        raise
    except ExportBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error_type": "export_blocked",
                "message": str(exc),
                "export_readiness": exc.readiness.model_dump(),
            },
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except PdfConversionError:
        logger.exception("PDF export conversion failed for draft %s", draft_id)
        raise HTTPException(
            status_code=500,
            detail="PDF rendering failed. Please try again or export DOCX.",
        )
    except ExportStorageError:
        logger.exception("Storage error during draft export for draft %s", draft_id)
        raise HTTPException(
            status_code=503,
            detail="Storage service temporarily unavailable.",
        )
    except Exception:
        logger.exception("Unexpected error during draft export for draft %s", draft_id)
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.get("/drafts/{draft_id}/exports", response_model=List[TailoredExport])
def list_draft_exports(
    draft_id: str,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    if storage.tailor.get_draft(current_user.id, draft_id) is None:
        raise HTTPException(status_code=404, detail="Tailored draft not found.")
    return storage.tailor.list_exports(current_user.id, draft_id=draft_id)


@router.get("/exports", response_model=List[TailoredExport])
def list_all_exports(current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    return storage.tailor.list_exports(current_user.id)


@router.get("/exports/{export_id}/download")
def download_export(
    export_id: str,
    format: Literal["docx", "pdf"] = "docx",
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    service = _export_service(storage)
    try:
        file_bytes, filename, media_type = service.download_export(
            current_user.id,
            export_id,
            format,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except LibreOfficeUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error_type": "pdf_renderer_unavailable",
                "message": str(exc),
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return Response(
        content=file_bytes,
        media_type=media_type,
        headers={
            "Content-Disposition": format_content_disposition(filename),
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


@router.post("/exports/{export_id}/link-application", response_model=Application)
def link_export_to_application(
    export_id: str,
    req: Optional[LinkApplicationRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    service = _export_service(storage)
    try:
        return service.link_to_application(
            current_user.id,
            export_id,
            application_id=req.application_id if req is not None else None,
            status=req.status if req is not None else ApplicationStatus.WISHLIST,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
