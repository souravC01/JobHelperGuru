from typing import Any, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.models import User
from backend.models_tailor import (
    ApplicationAnswer,
    CoverLetterDraftV3,
    SectionName,
    TailoredDraft,
    TemplateId,
)
from backend.routers.auth import get_current_user
from backend.services.ai_engine import UpstreamAIError
from backend.services.outreach_v3 import OutreachV3Service
from backend.services.rate_limiter import RateLimiter
from backend.services.tailoring import TailoringService, draft_has_bullet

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


def _get_storage():
    from backend import main
    return main.storage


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
    if not storage.tailor.delete_draft(current_user.id, draft_id):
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
