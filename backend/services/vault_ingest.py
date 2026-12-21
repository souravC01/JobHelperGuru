import re
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

from backend.models_vault import VaultContactProfile, VaultEntryCreate, VaultEntryUpdate
from backend.repositories.vault import VALID_ENTRY_KINDS, VALID_FACT_KINDS, VaultRepository
from backend.services.ai_engine import AIEngine
from backend.services.document_parser import BlockRef, _is_heading_text, normalize_safe_http_url

MAX_BATCH_BLOCKS = 8
MAX_BATCH_CHARS = 3000

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?\d{1,3}[-.\s]?)?(?:\(\d{2,4}\)|\d{3})[-.\s]?\d{3}[-.\s]?\d{4}(?!\d)"
)
_HTTP_URL_RE = re.compile(r"https?://[^\s<>()\[\],;|]+", re.IGNORECASE)
_LINKEDIN_TEXT_RE = re.compile(
    r"(?:https?://)?(?:[a-z0-9-]+\.)?linkedin\.com/[^\s<>()\[\],;|]*",
    re.IGNORECASE,
)
_GITHUB_TEXT_RE = re.compile(
    r"(?:https?://)?(?:[a-z0-9-]+\.)?github\.com/[^\s<>()\[\],;|]*",
    re.IGNORECASE,
)
_RAW_SCHEME_RE = re.compile(r"(?:https?://|javascript:)", re.IGNORECASE)
_MAILTO_RE = re.compile(r"mailto:[^\s<>()\[\],;|]+", re.IGNORECASE)
_LOCATION_RE = re.compile(
    r"^[A-Z][a-zA-Z .'-]+,\s*(?:[A-Z]{2}(?:\s+\d{5})?|[A-Z][a-zA-Z ]{2,20})"
    r"(?:\s*,\s*[A-Z][a-zA-Z ]{2,20})?$"
)
_CONTACT_LABEL_RE = re.compile(
    r"\b(?:e-?mail|phone|tel|telephone|mobile|cell|linkedin|github|portfolio|website|web|url)\s*:\s*",
    re.IGNORECASE,
)
_SEPARATORS_RE = re.compile(r"[|\u2022\u00b7,;:/()\[\]\s\-_.#]+")
_NON_NAME_WORDS = frozenset({
    "resume",
    "cv",
    "curriculum",
    "vitae",
    "experience",
    "work",
    "professional",
    "projects",
    "education",
    "skills",
    "summary",
    "profile",
    "objective",
    "certifications",
    "engineer",
    "developer",
    "manager",
    "analyst",
    "intern",
    "internship",
    "architect",
    "designer",
    "scientist",
    "director",
    "consultant",
    "lead",
    "senior",
    "junior",
    "staff",
    "principal",
    "software",
    "backend",
    "frontend",
    "fullstack",
    "stack",
    "student",
    "university",
    "college",
    "school",
    "inc",
    "corp",
    "llc",
})
_MONTH_TOKENS = frozenset({
    "jan", "january", "feb", "february", "mar", "march", "apr", "april",
    "may", "jun", "june", "jul", "july", "aug", "august", "sep", "sept",
    "september", "oct", "october", "nov", "november", "dec", "december",
})


def _normalize_ws(text: str) -> str:
    return " ".join((text or "").split())


def _normalize_ci(text: str) -> str:
    return " ".join((text or "").casefold().split())


def _contains_forbidden_url(text: str) -> bool:
    return bool(_RAW_SCHEME_RE.search(text or ""))


def _looks_like_phone(candidate: str) -> bool:
    digit_count = sum(1 for ch in candidate if ch.isdigit())
    return 10 <= digit_count <= 15


def _host_matches(url: str, domain: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except Exception:
        return False
    return host == domain or host.endswith(f".{domain}")


def _clean_extracted_url(raw_url: str) -> Optional[str]:
    trimmed = raw_url.strip().rstrip(".,;:)")
    if not trimmed:
        return None
    if not trimmed.lower().startswith(("http://", "https://")):
        trimmed = f"https://{trimmed}"
    return normalize_safe_http_url(trimmed)


def _iter_block_urls(block: BlockRef) -> List[str]:
    urls: List[str] = []
    for link in block.links:
        safe = normalize_safe_http_url(link.url)
        if safe:
            urls.append(safe)
    for match in _HTTP_URL_RE.findall(block.text):
        safe = _clean_extracted_url(match)
        if safe:
            urls.append(safe)
    for match in _LINKEDIN_TEXT_RE.findall(block.text):
        safe = _clean_extracted_url(match)
        if safe:
            urls.append(safe)
    for match in _GITHUB_TEXT_RE.findall(block.text):
        safe = _clean_extracted_url(match)
        if safe:
            urls.append(safe)
    deduped: List[str] = []
    seen = set()
    for url in urls:
        key = url.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(url)
    return deduped


def _header_zone_end(blocks: Sequence[BlockRef]) -> int:
    limit = min(len(blocks), 6)
    for idx in range(limit):
        if _is_heading_text(blocks[idx].text):
            return idx
    return limit


def _looks_like_name(segment: str) -> bool:
    clean = _normalize_ws(segment)
    if not clean or len(clean) < 2 or len(clean) > 60:
        return False
    if any(ch.isdigit() for ch in clean):
        return False
    if "@" in clean or "http" in clean.lower():
        return False
    if not re.fullmatch(r"[A-Za-z][A-Za-z .'-]*", clean):
        return False
    words = [w.strip(".'-").lower() for w in clean.split() if w.strip(".'-")]
    if not (1 <= len(words) <= 5):
        return False
    if any(word in _NON_NAME_WORDS for word in words):
        return False
    return True


def _looks_like_location(segment: str) -> bool:
    clean = _normalize_ws(segment)
    if not clean or "@" in clean or "http" in clean.lower():
        return False
    if not _LOCATION_RE.match(clean):
        return False
    lower_tokens = {tok.strip(".,").lower() for tok in clean.split()}
    if lower_tokens & _MONTH_TOKENS:
        return False
    return True


def _extract_phone_from_text(text: str) -> str:
    for match in _PHONE_RE.finditer(text):
        candidate = match.group(0).strip()
        if _looks_like_phone(candidate):
            return candidate
    return ""


def _redact_phone_match(match: re.Match) -> str:
    return "" if _looks_like_phone(match.group(0)) else match.group(0)


def _line_has_contact_pii(text: str) -> bool:
    if _EMAIL_RE.search(text) or _MAILTO_RE.search(text):
        return True
    if _extract_phone_from_text(text):
        return True
    if _LINKEDIN_TEXT_RE.search(text) or _GITHUB_TEXT_RE.search(text):
        return True
    return False


def _strip_inline_pii(text: str) -> str:
    cleaned = _MAILTO_RE.sub(" ", text or "")
    cleaned = _EMAIL_RE.sub(" ", cleaned)
    cleaned = _LINKEDIN_TEXT_RE.sub(" ", cleaned)
    cleaned = _GITHUB_TEXT_RE.sub(" ", cleaned)
    cleaned = _PHONE_RE.sub(_redact_phone_match, cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned


def _strip_header_profile_fields(text: str, profile: VaultContactProfile) -> tuple[str, bool]:
    cleaned = text
    redacted = False

    def _sub_pattern(pattern: str) -> None:
        nonlocal cleaned, redacted
        updated, count = re.subn(pattern, " ", cleaned, flags=re.IGNORECASE)
        if count:
            cleaned = updated
            redacted = True

    if profile.portfolio_url:
        trimmed_url = profile.portfolio_url.rstrip("/")
        _sub_pattern(re.escape(trimmed_url) + r"/?")
        try:
            parsed = urlsplit(profile.portfolio_url)
            bare = (parsed.netloc + parsed.path).rstrip("/")
            if bare and len(bare) >= 4:
                bare_no_www = re.sub(r"^www\.", "", bare, flags=re.IGNORECASE)
                _sub_pattern(
                    r"(?<![A-Za-z0-9.-])(?:https?://)?(?:www\.)?"
                    + re.escape(bare_no_www)
                    + r"/?(?![A-Za-z0-9.-])"
                )
        except Exception:
            pass

    if profile.location:
        _sub_pattern(r"(?<!\w)" + re.escape(profile.location) + r"(?!\w)")

    if profile.full_name:
        _sub_pattern(r"(?<!\w)" + re.escape(profile.full_name) + r"(?!\w)")

    if redacted:
        cleaned = re.sub(r"^\s*#+\s*", "", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()

    return cleaned, redacted


def extract_contact_profile(blocks: List[BlockRef]) -> VaultContactProfile:
    """Extract candidate contact details locally using regex and heuristics (zero LLM)."""
    header_end = _header_zone_end(blocks)
    header_blocks = blocks[:header_end]

    full_name = ""
    email = ""
    phone = ""
    location = ""
    linkedin_url = ""
    github_url = ""
    portfolio_url = ""

    # 1. Name from top header blocks
    for block in header_blocks[:3]:
        if _is_heading_text(block.text):
            break
        normalized_line = re.sub(r"^#+\s*", "", block.text.strip())
        first_seg = re.split(r"[|\u2022\u00b7\t]", normalized_line, maxsplit=1)[0]
        if _looks_like_name(first_seg):
            full_name = _normalize_ws(first_seg)
            break

    # 2. Email, phone, location, and URLs from header zone first
    for block in header_blocks:
        if not email:
            email_match = _EMAIL_RE.search(block.text)
            if email_match:
                email = email_match.group(0)
        if not phone:
            phone = _extract_phone_from_text(block.text)
        if not location:
            for seg in re.split(r"[|\u2022\u00b7\t;]", block.text):
                stripped_seg = _CONTACT_LABEL_RE.sub("", seg).strip()
                if _looks_like_location(stripped_seg):
                    location = _normalize_ws(stripped_seg)
                    break
        for url in _iter_block_urls(block):
            if not linkedin_url and _host_matches(url, "linkedin.com"):
                linkedin_url = url
            elif not github_url and _host_matches(url, "github.com"):
                github_url = url
            elif (
                not portfolio_url
                and not _host_matches(url, "linkedin.com")
                and not _host_matches(url, "github.com")
            ):
                portfolio_url = url

    # 3. Fallback scan across remaining blocks for email, phone, and LinkedIn only
    for block in blocks[header_end:]:
        if not email:
            email_match = _EMAIL_RE.search(block.text)
            if email_match:
                email = email_match.group(0)
        if not phone:
            phone = _extract_phone_from_text(block.text)
        if not linkedin_url:
            for url in _iter_block_urls(block):
                if _host_matches(url, "linkedin.com"):
                    linkedin_url = url
                    break
        if email and phone and linkedin_url:
            break

    return VaultContactProfile(
        full_name=full_name,
        phone=phone,
        email=email,
        location=location,
        linkedin_url=linkedin_url,
        github_url=github_url,
        portfolio_url=portfolio_url,
    )


def strip_contact_blocks(blocks: List[BlockRef]) -> List[BlockRef]:
    """Remove pure contact lines and redact inline/header contact PII before LLM calls."""
    header_end = _header_zone_end(blocks)
    profile = extract_contact_profile(blocks)

    sanitized: List[BlockRef] = []
    for pos, block in enumerate(blocks):
        in_header = pos < header_end
        had_pii = _line_has_contact_pii(block.text)
        redacted = had_pii
        cleaned = _strip_inline_pii(block.text)

        if in_header:
            cleaned, header_redacted = _strip_header_profile_fields(cleaned, profile)
            redacted = redacted or header_redacted

        remainder = _CONTACT_LABEL_RE.sub(" ", cleaned)
        remainder_alnum = _SEPARATORS_RE.sub("", remainder)
        if not remainder_alnum:
            continue

        # Also strip dangling/repeated separators caused by inline or header redaction.
        if redacted:
            cleaned = re.sub(r"(?:\s*[|\u2022\u00b7,;:]+\s*){2,}", " | ", cleaned)
            cleaned = re.sub(r"^\s*[|\u2022\u00b7,;:]+\s*", "", cleaned)
            cleaned = re.sub(r"\s*[|\u2022\u00b7,;:]+\s*$", "", cleaned)
            cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()

        portfolio_key = (
            profile.portfolio_url.rstrip("/").lower()
            if in_header and profile.portfolio_url
            else ""
        )
        safe_links = [
            link
            for link in block.links
            if not _host_matches(link.url, "linkedin.com")
            and not _host_matches(link.url, "github.com")
            and (not portfolio_key or link.url.strip().rstrip("/").lower() != portfolio_key)
        ]
        sanitized.append(
            BlockRef(
                index=block.index,
                text=cleaned,
                links=safe_links,
                is_heading=block.is_heading,
            )
        )
    return sanitized


def partition_blocks(blocks: List[BlockRef]) -> List[List[BlockRef]]:
    """Group blocks into batches bounded by MAX_BATCH_BLOCKS and MAX_BATCH_CHARS."""
    if not blocks:
        return []
    batches: List[List[BlockRef]] = []
    current: List[BlockRef] = []
    current_chars = 0

    for block in blocks:
        block_len = len(block.text)
        exceeds_count = len(current) >= MAX_BATCH_BLOCKS
        exceeds_chars = bool(current) and (current_chars + block_len > MAX_BATCH_CHARS)
        if exceeds_count or exceeds_chars:
            batches.append(current)
            current = []
            current_chars = 0
        current.append(block)
        current_chars += block_len

    if current:
        batches.append(current)
    return batches


def _extract_project_link(
    heading_blocks: Sequence[BlockRef],
    blocked_urls: Optional[set] = None,
) -> str:
    blocked = blocked_urls or set()
    for block in heading_blocks:
        for link in block.links:
            safe = normalize_safe_http_url(link.url)
            if (
                safe
                and not _host_matches(safe, "linkedin.com")
                and safe.rstrip("/").lower() not in blocked
            ):
                return safe
    return ""


class VaultIngestService:
    """Orchestrates resumable, quote-verified batched ingestion into the Fact Vault."""

    def __init__(self, vault_repo: VaultRepository):
        self.vault_repo = vault_repo

    def ingest_next_batch(
        self,
        user_id: str,
        source_id: str,
        blocks: List[BlockRef],
        ai_engine: AIEngine,
    ) -> Dict[str, Any]:
        source = self.vault_repo.get_source(user_id, source_id)
        if source is None:
            raise ValueError(f"Vault source not found: {source_id}")

        blocks_by_index: Dict[int, BlockRef] = {block.index: block for block in blocks}
        profile = extract_contact_profile(blocks)
        personal_urls = {
            url.rstrip("/").lower()
            for url in (profile.linkedin_url, profile.github_url, profile.portfolio_url)
            if url
        }
        sanitized_blocks = strip_contact_blocks(blocks)
        sanitized_by_index: Dict[int, BlockRef] = {block.index: block for block in sanitized_blocks}
        batches = partition_blocks(sanitized_blocks)
        total_batches = len(batches)

        if total_batches == 0:
            self.vault_repo.update_source_progress(
                user_id,
                source_id,
                import_status="imported",
                completed_batches=0,
                total_batches=0,
            )
            return {
                "source_id": source_id,
                "import_status": "imported",
                "completed_batches": 0,
                "total_batches": 0,
                "entries_created": 0,
                "claims_imported": 0,
                "omitted_claims": 0,
            }

        batch_idx = source.completed_batches
        if batch_idx >= total_batches:
            if source.import_status != "imported" or source.total_batches != total_batches:
                self.vault_repo.update_source_progress(
                    user_id,
                    source_id,
                    import_status="imported",
                    total_batches=total_batches,
                )
            return {
                "source_id": source_id,
                "import_status": "imported",
                "completed_batches": batch_idx,
                "total_batches": total_batches,
                "entries_created": 0,
                "claims_imported": 0,
                "omitted_claims": 0,
            }

        current_batch = batches[batch_idx]
        batch_by_index: Dict[int, BlockRef] = {block.index: block for block in current_batch}
        allowed_heading_indices = set(batch_by_index.keys())
        if batch_idx > 0 and batches[batch_idx - 1]:
            allowed_heading_indices.add(batches[batch_idx - 1][-1].index)
        if batch_idx + 1 < total_batches and batches[batch_idx + 1]:
            allowed_heading_indices.add(batches[batch_idx + 1][0].index)
        existing_entries = self.vault_repo.list_entries(user_id)
        existing_entry_ids = {entry.id for entry in existing_entries}
        existing_by_key = {
            (
                entry.kind,
                _normalize_ci(entry.title),
                _normalize_ci(entry.organization),
                _normalize_ci(entry.start_date),
            ): entry
            for entry in existing_entries
        }

        payload = {
            "source_id": source_id,
            "batch_index": batch_idx,
            "total_batches": total_batches,
            "existing_entries": [
                {
                    "id": entry.id,
                    "kind": entry.kind,
                    "title": entry.title,
                    "organization": entry.organization,
                    "start_date": entry.start_date,
                    "end_date": entry.end_date,
                }
                for entry in existing_entries
            ],
            "blocks": [
                {
                    "index": block.index,
                    "text": block.text,
                    "is_heading": block.is_heading,
                }
                for block in current_batch
            ],
        }

        try:
            extraction = ai_engine.extract_vault_facts(payload)
            if not isinstance(extraction, dict):
                raise ValueError("Vault extraction result must be a JSON object.")
        except Exception:
            self.vault_repo.update_source_progress(
                user_id,
                source_id,
                import_status="failed",
                total_batches=total_batches,
            )
            raise

        raw_entries = extraction.get("entries") or []
        raw_claims = extraction.get("claims") or []
        if not isinstance(raw_entries, list) or not isinstance(raw_claims, list):
            self.vault_repo.update_source_progress(
                user_id,
                source_id,
                import_status="failed",
                total_batches=total_batches,
            )
            raise ValueError("Vault extraction result must contain list fields 'entries' and 'claims'.")

        created_entry_ids: List[Optional[str]] = []
        entries_created = 0

        for raw_entry in raw_entries:
            if not isinstance(raw_entry, dict):
                created_entry_ids.append(None)
                continue
            kind = str(raw_entry.get("kind") or "").strip()
            title = str(raw_entry.get("title") or "").strip()
            if kind not in VALID_ENTRY_KINDS or not title or _contains_forbidden_url(title):
                created_entry_ids.append(None)
                continue

            organization = str(raw_entry.get("organization") or "").strip()
            location = str(raw_entry.get("location") or "").strip()
            start_date = str(raw_entry.get("start_date") or "").strip()
            end_date = str(raw_entry.get("end_date") or "").strip()
            is_current = bool(raw_entry.get("is_current", False))

            if _contains_forbidden_url(organization):
                organization = ""
            if _contains_forbidden_url(location):
                location = ""
            if _contains_forbidden_url(start_date):
                start_date = ""
            if _contains_forbidden_url(end_date):
                end_date = ""

            raw_indices = raw_entry.get("heading_block_indices")
            if not isinstance(raw_indices, list) or not raw_indices:
                created_entry_ids.append(None)
                continue
            if any(
                not isinstance(idx, int)
                or isinstance(idx, bool)
                or idx not in allowed_heading_indices
                or idx not in sanitized_by_index
                for idx in raw_indices
            ):
                created_entry_ids.append(None)
                continue
            unique_sorted_indices = sorted(set(raw_indices))
            if not any(idx in batch_by_index for idx in unique_sorted_indices):
                created_entry_ids.append(None)
                continue
            if max(unique_sorted_indices) - min(unique_sorted_indices) > 2:
                created_entry_ids.append(None)
                continue

            heading_sanitized_blocks = [sanitized_by_index[idx] for idx in unique_sorted_indices]
            combined_heading_ci = _normalize_ci(" ".join(b.text for b in heading_sanitized_blocks))
            if _normalize_ci(title) not in combined_heading_ci:
                created_entry_ids.append(None)
                continue

            if organization and _normalize_ci(organization) not in combined_heading_ci:
                next_idx = max(unique_sorted_indices) + 1
                next_sanitized = sanitized_by_index.get(next_idx)
                if (
                    next_idx in allowed_heading_indices
                    and next_idx - min(unique_sorted_indices) <= 2
                    and next_sanitized is not None
                    and _normalize_ci(organization) in _normalize_ci(next_sanitized.text)
                ):
                    unique_sorted_indices.append(next_idx)
                else:
                    organization = ""

            heading_link_blocks = [
                blocks_by_index[idx] for idx in unique_sorted_indices if idx in blocks_by_index
            ]
            project_url = (
                _extract_project_link(heading_link_blocks, blocked_urls=personal_urls)
                if kind == "project"
                else ""
            )
            reuse_key = (
                kind,
                _normalize_ci(title),
                _normalize_ci(organization),
                _normalize_ci(start_date),
            )
            existing = existing_by_key.get(reuse_key)
            if existing is not None:
                if project_url and not existing.project_url:
                    updated = self.vault_repo.update_entry(
                        user_id, existing.id, VaultEntryUpdate(project_url=project_url)
                    )
                    if updated is not None:
                        existing_by_key[reuse_key] = updated
                created_entry_ids.append(existing.id)
                continue

            created = self.vault_repo.create_entry(
                user_id,
                VaultEntryCreate(
                    kind=kind,
                    title=title,
                    organization=organization,
                    location=location,
                    start_date=start_date,
                    end_date=end_date,
                    is_current=is_current,
                    project_url=project_url,
                ),
            )
            existing_by_key[reuse_key] = created
            existing_entry_ids.add(created.id)
            created_entry_ids.append(created.id)
            entries_created += 1

        claims_imported = 0
        omitted_claims = 0

        for raw_claim in raw_claims:
            if not isinstance(raw_claim, dict):
                omitted_claims += 1
                continue
            kind = str(raw_claim.get("kind") or "").strip()
            value_text = str(raw_claim.get("value_text") or "").strip()
            quote_text = str(raw_claim.get("quote_text") or "").strip()
            block_index = raw_claim.get("block_index")

            if kind not in VALID_FACT_KINDS or not value_text or not quote_text:
                omitted_claims += 1
                continue
            if _contains_forbidden_url(value_text):
                omitted_claims += 1
                continue
            if (
                not isinstance(block_index, int)
                or isinstance(block_index, bool)
                or block_index not in batch_by_index
            ):
                omitted_claims += 1
                continue

            cited_block_text = batch_by_index[block_index].text
            if _normalize_ws(quote_text) not in _normalize_ws(cited_block_text):
                omitted_claims += 1
                continue

            value_ci = _normalize_ci(value_text)
            if (
                value_ci not in _normalize_ci(quote_text)
                and value_ci not in _normalize_ci(cited_block_text)
            ):
                omitted_claims += 1
                continue

            entry_id: Optional[str] = None
            ref_index = raw_claim.get("entry_ref_index")
            existing_ref = raw_claim.get("existing_entry_id")
            if ref_index is not None:
                if (
                    not isinstance(ref_index, int)
                    or isinstance(ref_index, bool)
                    or not (0 <= ref_index < len(created_entry_ids))
                    or created_entry_ids[ref_index] is None
                ):
                    omitted_claims += 1
                    continue
                entry_id = created_entry_ids[ref_index]
            elif existing_ref is not None and str(existing_ref).strip():
                candidate_id = str(existing_ref).strip()
                if candidate_id not in existing_entry_ids:
                    omitted_claims += 1
                    continue
                entry_id = candidate_id

            self.vault_repo.merge_imported_claim(
                user_id=user_id,
                entry_id=entry_id,
                kind=kind,
                value_text=value_text,
                vault_source_id=source_id,
                quote_text=quote_text,
                block_index=block_index,
            )
            claims_imported += 1

        new_completed = batch_idx + 1
        new_status = "imported" if new_completed >= total_batches else "in_progress"
        self.vault_repo.update_source_progress(
            user_id,
            source_id,
            import_status=new_status,
            completed_batches=new_completed,
            total_batches=total_batches,
        )

        return {
            "source_id": source_id,
            "import_status": new_status,
            "completed_batches": new_completed,
            "total_batches": total_batches,
            "entries_created": entries_created,
            "claims_imported": claims_imported,
            "omitted_claims": omitted_claims,
        }
