from typing import Any, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.models import User
from backend.models_tailor import JobPosting, RequirementCategory
from backend.routers.auth import get_current_user
from backend.services.ai_engine import UpstreamAIError
from backend.services.document_parser import normalize_safe_http_url
from backend.services.export_service import TailorExportService
from backend.services.outbound_http import (
    OutboundPolicy,
    SSRFBlockedError,
    validate_destination_url,
)
from backend.services.rate_limiter import RateLimiter
from backend.services.requirements import (
    JobRequirementsService,
    compute_vault_gap_summary,
)

router = APIRouter(prefix="/api/v3/jobs", tags=["jobs-v3"])

MAX_ERROR_MESSAGE_CHARS = 400


class JobPostingCreateRequest(BaseModel):
    url: Optional[str] = Field(default=None, max_length=2048)
    raw_text: Optional[str] = None
    title: str = Field(default="", max_length=300)
    company: str = Field(default="", max_length=300)
    location: str = Field(default="", max_length=300)
    work_mode: str = Field(default="", max_length=100)
    salary_range: str = Field(default="", max_length=200)


class ExtractRequirementsRequest(BaseModel):
    force: bool = False


class RequirementItemCreateRequest(BaseModel):
    category: RequirementCategory
    interpretation: str = Field(..., max_length=1000)
    skills: Optional[List[str]] = None
    original_text: str = Field(default="", max_length=2000)


class RequirementItemUpdateRequest(BaseModel):
    category: Optional[RequirementCategory] = None
    interpretation: Optional[str] = Field(default=None, max_length=1000)
    skills: Optional[List[str]] = None


def _get_storage():
    from backend import main
    return main.storage


def _get_object_storage():
    from backend import main
    return main.object_storage


def _get_scraper():
    from backend import main
    return main.scraper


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
                    "An active AI provider API key is required for this operation. "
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


def _posting_with_gap(storage: Any, user_id: str, posting: JobPosting) -> dict:
    snapshot = storage.vault.get_approved_snapshot(user_id)
    gap_summary = compute_vault_gap_summary(posting.requirements, snapshot)
    return {"posting": posting, "gap_summary": gap_summary}


@router.post("", response_model=JobPosting)
def create_job(
    req: JobPostingCreateRequest,
    current_user: User = Depends(get_current_user),
):
    validated_url: Optional[str] = None
    if req.url is not None and req.url.strip():
        safe_url = normalize_safe_http_url(req.url)
        if safe_url is None:
            raise HTTPException(
                status_code=400,
                detail="Invalid URL: only http and https URLs are allowed.",
            )
        try:
            safe_url, hostname = validate_destination_url(
                safe_url,
                OutboundPolicy(is_scraping_request=True),
                resolve_addresses=False,
            )
        except (SSRFBlockedError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".localhost"):
            raise HTTPException(
                status_code=400,
                detail="Localhost URLs are not permitted.",
            )
        validated_url = safe_url

    storage = _get_storage()
    scraper = _get_scraper()
    service = JobRequirementsService(storage.jobs, scraper=scraper)
    try:
        return service.create_posting(
            current_user.id,
            url=validated_url,
            raw_text=req.raw_text,
            title=req.title,
            company=req.company,
            location=req.location,
            work_mode=req.work_mode,
            salary_range=req.salary_range,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))


@router.get("", response_model=List[JobPosting])
def list_jobs(current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    return storage.jobs.list_postings(current_user.id)


@router.get("/{job_id}")
def get_job(job_id: str, current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    posting = storage.jobs.get_posting(current_user.id, job_id)
    if posting is None:
        raise HTTPException(status_code=404, detail="Job posting not found.")
    return _posting_with_gap(storage, current_user.id, posting)


@router.delete("/{job_id}")
def delete_job(job_id: str, current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    if not TailorExportService(storage, _get_object_storage()).delete_job_with_cleanup(
        current_user.id, job_id
    ):
        raise HTTPException(status_code=404, detail="Job posting not found.")
    return {"success": True}


@router.post("/{job_id}/requirements")
def extract_requirements(
    job_id: str,
    force: bool = False,
    body: Optional[ExtractRequirementsRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    posting = storage.jobs.get_posting(current_user.id, job_id)
    if posting is None:
        raise HTTPException(status_code=404, detail="Job posting not found.")

    effective_force = bool(force or (body.force if body is not None else False))
    if posting.requirements and not effective_force:
        return _posting_with_gap(storage, current_user.id, posting)

    ai = _require_configured_ai_engine(current_user.id)
    _check_ai_rate_limit(storage, current_user.id)

    service = JobRequirementsService(storage.jobs, scraper=_get_scraper())
    try:
        updated = service.extract_requirements(
            current_user.id, job_id, ai, force=effective_force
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

    return _posting_with_gap(storage, current_user.id, updated)


@router.post("/{job_id}/requirements/items")
def add_requirement_item(
    job_id: str,
    req: RequirementItemCreateRequest,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    service = JobRequirementsService(storage.jobs, scraper=_get_scraper())
    try:
        updated = service.add_requirement(
            current_user.id,
            job_id,
            category=req.category,
            interpretation=req.interpretation,
            skills=req.skills,
            original_text=req.original_text,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _posting_with_gap(storage, current_user.id, updated)


@router.put("/{job_id}/requirements/items/{req_id}")
def update_requirement_item(
    job_id: str,
    req_id: str,
    req: RequirementItemUpdateRequest,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    service = JobRequirementsService(storage.jobs, scraper=_get_scraper())
    try:
        updated = service.update_requirement(
            current_user.id,
            job_id,
            req_id,
            category=req.category,
            interpretation=req.interpretation,
            skills=req.skills,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _posting_with_gap(storage, current_user.id, updated)


@router.delete("/{job_id}/requirements/items/{req_id}")
def delete_requirement_item(
    job_id: str,
    req_id: str,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    service = JobRequirementsService(storage.jobs, scraper=_get_scraper())
    try:
        updated = service.delete_requirement(current_user.id, job_id, req_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _posting_with_gap(storage, current_user.id, updated)
