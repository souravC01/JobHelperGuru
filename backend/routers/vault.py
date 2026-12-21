from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from backend.models import User
from backend.models_vault import (
    VaultContactProfile,
    VaultDecisionRequest,
    VaultEntry,
    VaultEntryCreate,
    VaultEntryUpdate,
    VaultFact,
    VaultFactCreate,
    VaultFactUpdate,
    VaultSource,
    VaultView,
)
from backend.routers.auth import get_current_user
from backend.services.document_parser import (
    BlockRef,
    _is_heading_text,
    extract_structured_blocks,
    normalize_safe_http_url,
)
from backend.services.rate_limiter import RateLimiter
from backend.services.vault_assistant import (
    VaultAssistantRequest,
    VaultAssistantResponse,
    VaultAssistantService,
)
from backend.services.vault_ingest import (
    VaultIngestService,
    extract_contact_profile,
    partition_blocks,
    strip_contact_blocks,
)

router = APIRouter(prefix="/api/vault", tags=["vault"])

ALLOWED_VAULT_EXTENSIONS = frozenset({".pdf", ".docx", ".txt", ".md", ".rtf"})
MAX_VAULT_FILE_BYTES = 10 * 1024 * 1024
MAX_USER_STORAGE_BYTES = 50 * 1024 * 1024
MAX_RUN_ALL_BATCHES = 10
_CONTACT_FIELDS = (
    "full_name",
    "phone",
    "email",
    "location",
    "work_authorization",
    "linkedin_url",
    "github_url",
    "portfolio_url",
)
_CONTACT_URL_FIELDS = ("linkedin_url", "github_url", "portfolio_url")


class VaultApproveBatchRequest(BaseModel):
    fact_ids: Optional[List[str]] = None


class VaultEntryMergeRequest(BaseModel):
    target_entry_id: str


def _get_storage():
    from backend import main
    return main.storage


def _get_object_storage():
    from backend import main
    return main.object_storage


def _get_ai_engine(user_id: str):
    from backend import main
    return main.get_ai_engine(user_id=user_id)


def _check_vault_ai_rate_limit(storage: Any, user_id: str) -> None:
    limiter = RateLimiter(storage)
    allowed, _, retry_after = limiter.check("user_ai_ops", user_id, limit=30, window_seconds=60)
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
                    "An active AI provider API key is required for this Vault operation. "
                    "Configure a provider key and disable offline mode in Settings."
                ),
            },
        )
    return ai


def _validate_optional_http_url(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return ""
    safe = normalize_safe_http_url(stripped)
    if safe is None:
        raise HTTPException(
            status_code=400,
            detail="Invalid URL: only http and https URLs are allowed.",
        )
    return safe


def _merge_blank_contact_fields(
    storage: Any,
    user_id: str,
    extracted: VaultContactProfile,
) -> VaultContactProfile:
    existing = storage.vault.get_contact_profile(user_id)
    merged: Dict[str, str] = {}
    changed = False
    for field_name in _CONTACT_FIELDS:
        current_raw = getattr(existing, field_name, "") or ""
        extracted_val = (getattr(extracted, field_name, "") or "").strip()
        if not current_raw.strip() and extracted_val:
            merged[field_name] = extracted_val
            changed = True
        else:
            merged[field_name] = current_raw
    if not changed:
        return existing
    return storage.vault.upsert_contact_profile(user_id, VaultContactProfile(**merged))


def _blocks_from_raw_text(raw_text: str) -> List[BlockRef]:
    lines = [line.strip() for line in (raw_text or "").splitlines() if line.strip()]
    return [
        BlockRef(index=idx, text=line, links=[], is_heading=_is_heading_text(line))
        for idx, line in enumerate(lines)
    ]


def _load_source_blocks(
    storage: Any,
    obj_storage: Any,
    user_id: str,
    source: VaultSource,
) -> List[BlockRef]:
    if source.attachment_id:
        attachment = storage.get_attachment(source.attachment_id, user_id=user_id)
        if attachment and attachment.deletion_state == "active" and attachment.object_key:
            file_bytes = obj_storage.get_file(attachment.object_key, user_id=user_id)
            if file_bytes:
                try:
                    return extract_structured_blocks(
                        file_bytes,
                        attachment.original_filename or source.name,
                    )
                except ValueError:
                    pass
    return _blocks_from_raw_text(source.raw_text)


def _cleanup_failed_upload(
    storage: Any,
    obj_storage: Any,
    user_id: str,
    attachment_id: str,
    file_key: Optional[str],
) -> None:
    blob_removed = True
    if file_key:
        try:
            blob_removed = bool(obj_storage.delete_file(file_key, user_id=user_id))
        except Exception:
            blob_removed = False
    try:
        if blob_removed:
            storage.delete_attachment(attachment_id, user_id=user_id)
        else:
            storage.update_attachment_deletion_state(attachment_id, "failed", user_id=user_id)
    except Exception:
        pass


@router.get("", response_model=VaultView)
def get_vault(current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    return storage.vault.get_vault_view(current_user.id)


@router.get("/sources", response_model=List[VaultSource])
def list_sources(current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    return storage.vault.list_sources(current_user.id)


@router.post("/sources")
def upload_source(
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    current_user: User = Depends(get_current_user),
):
    raw_name = (file.filename or "").strip()
    safe_filename = Path(raw_name.replace("\\", "/")).name
    if not safe_filename or safe_filename in {".", ".."}:
        raise HTTPException(status_code=400, detail="A valid filename is required.")

    ext = Path(safe_filename).suffix.lower()
    if ext not in ALLOWED_VAULT_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext}'. Allowed formats: .pdf, .docx, .txt, .md, .rtf",
        )

    content_bytes = file.file.read(MAX_VAULT_FILE_BYTES + 1)
    if len(content_bytes) > MAX_VAULT_FILE_BYTES:
        raise HTTPException(status_code=413, detail="File exceeds maximum allowed size of 10MB.")
    if not content_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    try:
        blocks = extract_structured_blocks(content_bytes, safe_filename)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    raw_text = "\n".join(b.text for b in blocks if b.text.strip())
    if not raw_text:
        raise HTTPException(status_code=400, detail="No readable text could be extracted from this document.")

    total_batches = len(partition_blocks(strip_contact_blocks(blocks)))
    extracted_contact = extract_contact_profile(blocks)
    source_name = name.strip() if (name and name.strip()) else Path(safe_filename).stem

    storage = _get_storage()
    obj_storage = _get_object_storage()
    storage_backend = "r2" if obj_storage.is_configured else "local"

    try:
        attachment = storage.reserve_upload_bytes(
            user_id=current_user.id,
            size_bytes=len(content_bytes),
            max_storage_bytes=MAX_USER_STORAGE_BYTES,
            max_resumes=None,
            original_filename=safe_filename,
            content_type=file.content_type,
            storage_backend=storage_backend,
        )
    except ValueError as ve:
        raise HTTPException(status_code=422, detail=str(ve))

    file_key: Optional[str] = None
    try:
        file_key = obj_storage.upload_file(
            content_bytes=content_bytes,
            filename=safe_filename,
            content_type=file.content_type,
            user_id=current_user.id,
        )
        if not file_key:
            raise RuntimeError("Object storage did not return a file key.")

        storage.finalize_attachment(
            attachment_id=attachment.id,
            object_key=file_key,
            storage_backend=storage_backend,
            user_id=current_user.id,
        )
        source = storage.vault.create_source(
            user_id=current_user.id,
            name=source_name,
            attachment_id=attachment.id,
            raw_text=raw_text,
            extraction_warnings=[],
            import_status="pending",
            completed_batches=0,
            total_batches=total_batches,
        )
    except RuntimeError as re_err:
        _cleanup_failed_upload(storage, obj_storage, current_user.id, attachment.id, file_key)
        raise HTTPException(
            status_code=503,
            detail=f"Storage service temporarily unavailable: {str(re_err)}",
        )
    except Exception as exc:
        _cleanup_failed_upload(storage, obj_storage, current_user.id, attachment.id, file_key)
        raise HTTPException(status_code=500, detail=f"Failed to save vault source: {str(exc)}")

    contact_profile = _merge_blank_contact_fields(storage, current_user.id, extracted_contact)
    return {"source": source, "contact_profile": contact_profile}


@router.delete("/sources/{source_id}")
def delete_source(source_id: str, current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    obj_storage = _get_object_storage()

    source = storage.vault.get_source(current_user.id, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Vault source not found.")

    if source.attachment_id:
        attachment = storage.get_attachment(source.attachment_id, user_id=current_user.id)
        if attachment:
            storage.update_attachment_deletion_state(attachment.id, "pending", user_id=current_user.id)
            deleted = obj_storage.delete_file(attachment.object_key, user_id=current_user.id)
            if not deleted:
                storage.update_attachment_deletion_state(attachment.id, "failed", user_id=current_user.id)
                raise HTTPException(
                    status_code=503,
                    detail="Failed to delete associated storage file.",
                )
            storage.delete_attachment(attachment.id, user_id=current_user.id)

    storage.vault.delete_source(current_user.id, source_id)
    return {"success": True}


@router.post("/sources/{source_id}/import")
def import_source(
    source_id: str,
    run_all: bool = False,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    _check_vault_ai_rate_limit(storage, current_user.id)

    source = storage.vault.get_source(current_user.id, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Vault source not found.")

    ai = _require_configured_ai_engine(current_user.id)
    obj_storage = _get_object_storage()
    blocks = _load_source_blocks(storage, obj_storage, current_user.id, source)
    ingest_service = VaultIngestService(storage.vault)

    try:
        batch_result = ingest_service.ingest_next_batch(current_user.id, source_id, blocks, ai)
        if run_all:
            batches_run = 1
            entries_created = int(batch_result.get("entries_created", 0))
            claims_imported = int(batch_result.get("claims_imported", 0))
            omitted_claims = int(batch_result.get("omitted_claims", 0))
            while (
                batches_run < MAX_RUN_ALL_BATCHES
                and batch_result.get("import_status") == "in_progress"
                and batch_result.get("completed_batches", 0) < batch_result.get("total_batches", 0)
            ):
                _check_vault_ai_rate_limit(storage, current_user.id)
                prev_completed = batch_result["completed_batches"]
                batch_result = ingest_service.ingest_next_batch(
                    current_user.id, source_id, blocks, ai
                )
                batches_run += 1
                entries_created += int(batch_result.get("entries_created", 0))
                claims_imported += int(batch_result.get("claims_imported", 0))
                omitted_claims += int(batch_result.get("omitted_claims", 0))
                if batch_result.get("completed_batches", 0) <= prev_completed:
                    break
            batch_result["entries_created"] = entries_created
            batch_result["claims_imported"] = claims_imported
            batch_result["omitted_claims"] = omitted_claims
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": str(exc),
                "error_type": "ai_api_error",
                "model_name": getattr(ai, "model_name", ""),
            },
        )

    updated_source = storage.vault.get_source(current_user.id, source_id)
    vault_view = storage.vault.get_vault_view(current_user.id)
    return {
        "source": updated_source,
        "batch_result": batch_result,
        "vault": vault_view,
    }


@router.put("/contact", response_model=VaultContactProfile)
def update_contact(
    profile: VaultContactProfile,
    current_user: User = Depends(get_current_user),
):
    url_updates: Dict[str, str] = {}
    for field_name in _CONTACT_URL_FIELDS:
        validated = _validate_optional_http_url(getattr(profile, field_name, ""))
        if validated is not None:
            url_updates[field_name] = validated
    if url_updates:
        profile = profile.model_copy(update=url_updates)
    storage = _get_storage()
    return storage.vault.upsert_contact_profile(current_user.id, profile)


@router.post("/approve-batch")
def approve_batch(
    req: Optional[VaultApproveBatchRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    fact_ids = req.fact_ids if req else None
    approved_count = storage.vault.approve_batch(current_user.id, fact_ids=fact_ids)
    return {
        "approved_count": approved_count,
        "vault": storage.vault.get_vault_view(current_user.id),
    }


@router.put("/facts/{fact_id}/decision")
def decide_fact(
    fact_id: str,
    decision: VaultDecisionRequest,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    try:
        updated = storage.vault.apply_decision(current_user.id, fact_id, decision)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    if updated is None:
        raise HTTPException(status_code=404, detail="Vault fact not found.")
    vault_hash = storage.vault.get_vault_view(current_user.id).vault_hash
    return {"fact": updated, "vault_hash": vault_hash}


@router.post("/entries", response_model=VaultEntry)
def create_entry(
    entry: VaultEntryCreate,
    current_user: User = Depends(get_current_user),
):
    validated_url = _validate_optional_http_url(entry.project_url)
    entry = entry.model_copy(update={"project_url": validated_url or ""})
    storage = _get_storage()
    try:
        return storage.vault.create_entry(current_user.id, entry)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))


@router.patch("/entries/{entry_id}", response_model=VaultEntry)
def update_entry(
    entry_id: str,
    updates: VaultEntryUpdate,
    current_user: User = Depends(get_current_user),
):
    if "project_url" in updates.model_fields_set and updates.project_url is not None:
        validated_url = _validate_optional_http_url(updates.project_url)
        updates = updates.model_copy(update={"project_url": validated_url})
    storage = _get_storage()
    try:
        updated = storage.vault.update_entry(current_user.id, entry_id, updates)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    if updated is None:
        raise HTTPException(status_code=404, detail="Vault entry not found.")
    return updated


@router.delete("/entries/{entry_id}")
def delete_entry(entry_id: str, current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    if not storage.vault.delete_entry(current_user.id, entry_id):
        raise HTTPException(status_code=404, detail="Vault entry not found.")
    return {"success": True}


@router.post("/entries/{source_entry_id}/merge")
def merge_entries(
    source_entry_id: str,
    req: VaultEntryMergeRequest,
    current_user: User = Depends(get_current_user),
):
    if source_entry_id == req.target_entry_id:
        raise HTTPException(status_code=400, detail="Cannot merge an entry into itself.")
    storage = _get_storage()
    if (
        storage.vault.get_entry(current_user.id, source_entry_id) is None
        or storage.vault.get_entry(current_user.id, req.target_entry_id) is None
    ):
        raise HTTPException(status_code=404, detail="Source or target entry not found.")
    try:
        merged = storage.vault.merge_entries(current_user.id, source_entry_id, req.target_entry_id)
    except ValueError as ve:
        msg = str(ve)
        status_code = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status_code, detail=msg)
    return {
        "entry": merged,
        "vault": storage.vault.get_vault_view(current_user.id),
    }


@router.post("/facts", response_model=VaultFact)
def create_fact(
    fact_in: VaultFactCreate,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    if fact_in.entry_id is not None and storage.vault.get_entry(current_user.id, fact_in.entry_id) is None:
        raise HTTPException(status_code=404, detail="Vault entry not found.")
    try:
        return storage.vault.create_manual_fact(current_user.id, fact_in)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))


@router.patch("/facts/{fact_id}", response_model=VaultFact)
def update_fact(
    fact_id: str,
    updates: VaultFactUpdate,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    try:
        updated = storage.vault.update_manual_fact(current_user.id, fact_id, updates)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    if updated is None:
        raise HTTPException(status_code=404, detail="Vault fact not found.")
    return updated


@router.delete("/facts/{fact_id}")
def delete_fact(fact_id: str, current_user: User = Depends(get_current_user)):
    storage = _get_storage()
    if not storage.vault.delete_fact(current_user.id, fact_id):
        raise HTTPException(status_code=404, detail="Vault fact not found.")
    return {"success": True}


@router.post("/assistant", response_model=VaultAssistantResponse)
def run_assistant(
    req: VaultAssistantRequest,
    current_user: User = Depends(get_current_user),
):
    storage = _get_storage()
    _check_vault_ai_rate_limit(storage, current_user.id)
    ai = _require_configured_ai_engine(current_user.id)
    service = VaultAssistantService(storage.vault)
    try:
        return service.handle_message(current_user.id, req, ai)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": str(exc),
                "error_type": "ai_api_error",
                "model_name": getattr(ai, "model_name", ""),
            },
        )
