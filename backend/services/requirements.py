import hashlib
import re
import uuid
from typing import Dict, List, Optional, Sequence, Set

from backend.models_tailor import (
    GapStatus,
    JobPosting,
    PostingRequirement,
    RequirementCategory,
    VaultGapItem,
)
from backend.models_vault import ApprovedVaultFact, ApprovedVaultSnapshot, VaultEntry
from backend.repositories.base import canonical_posting_url, require_user_id
from backend.repositories.jobs import JobsRepository
from backend.services.ai_engine import AIEngine, call_upstream_ai, sanitize_dashes
from backend.services.document_parser import MAX_EXTRACTED_CHARS
from backend.services.heuristic_parser import SKILL_TAXONOMY, filter_skills
from backend.services.scraper import ScraperService
from backend.services.skill_matching import contains_skill

MIN_POSTING_CHARS = 30
VALID_REQUIREMENT_CATEGORIES = frozenset({"required", "responsibility", "preferred"})

_SCRAPER_ERROR_PREFIXES = (
    "Error fetching URL:",
    "Disallowed or private URL target",
    "Server returned HTTP ",
)

GRADUATION_WINDOW_RE = re.compile(
    r"\b(?:"
    r"graduat(?:e|ing|ed|ion)(?:\s+(?:date|window|timeline|cohort))?\s+"
    r"(?:between|by|before|after|in|from|no\s+(?:earlier|later)\s+than)"
    r"|(?:degree(?:s)?\s+conferred|degree\s+completion|completion)\s+"
    r"(?:between|by|before|after)"
    r"|class\s+of\s+20\d{2}"
    r"|within\s+\d+\s+(?:months?|years?)\s+of\s+(?:graduation|graduating|degree\s+completion)"
    r"|expected\s+(?:to\s+graduate|graduation)"
    r"|graduation\s+(?:window|timeline|date|cohort)"
    r"|currently\s+enrolled\b.{0,120}?(?:graduat(?:e|ing|ed|ion)|returning\s+to\s+school)"
    r")\b",
    re.IGNORECASE,
)

ELIGIBILITY_RE = re.compile(
    r"\b(?:"
    r"work\s+authoriz(?:ation|ed)"
    r"|(?:legally\s+)?authoriz(?:ed|ation)\s+to\s+work"
    r"|(?:legal\s+)?right\s+to\s+work"
    r"|eligible\s+to\s+work"
    r"|(?:visa\s+)?sponsorship"
    r"|(?:will|does|do)\s+not\s+sponsor"
    r"|(?:unable|cannot)\s+(?:to\s+)?sponsor"
    r"|(?:u\.?\s*s\.?\s+)?citizen(?:ship)?"
    r"|permanent\s+residen(?:t|cy)"
    r"|green\s+card"
    r"|h-?1b|stem\s+opt|f-?1\s+(?:opt|cpt|visa)|opt/cpt|cpt/opt|tn\s+visa|work\s+visa"
    r"|equal\s+opportunity\s+employer"
    r"|e-?verify"
    r"|export\s+control|itar"
    r"|security\s+clearance|secret\s+clearance|top\s+secret|ts/sci|public\s+trust"
    r")\b",
    re.IGNORECASE,
)

_TOKEN_RE = re.compile(r"[a-z0-9]{3,}", re.IGNORECASE)

_STOPWORDS = frozenset({
    "able",
    "ability",
    "about",
    "across",
    "also",
    "and",
    "are",
    "background",
    "been",
    "being",
    "can",
    "could",
    "deep",
    "demonstrated",
    "does",
    "etc",
    "experience",
    "experienced",
    "familiar",
    "familiarity",
    "for",
    "from",
    "good",
    "had",
    "hands",
    "has",
    "have",
    "high",
    "including",
    "into",
    "its",
    "knowledge",
    "may",
    "minimum",
    "must",
    "nice",
    "our",
    "plus",
    "preferred",
    "proficient",
    "proficiency",
    "proven",
    "related",
    "relevant",
    "required",
    "requirement",
    "role",
    "should",
    "skill",
    "skills",
    "solid",
    "strong",
    "such",
    "team",
    "that",
    "the",
    "their",
    "them",
    "they",
    "this",
    "through",
    "understanding",
    "use",
    "used",
    "using",
    "was",
    "well",
    "were",
    "will",
    "with",
    "within",
    "without",
    "work",
    "working",
    "year",
    "years",
    "you",
    "your",
})

_SORTED_TAXONOMY = sorted(SKILL_TAXONOMY)
_CASE_SENSITIVE_TAXONOMY_SKILLS = frozenset({"Go", "R", "Express", "Spring"})
_R_AND_D_FOLLOW_RE = re.compile(r"\s*&\s*D\b", re.IGNORECASE)


def compute_posting_hash(raw_text: str) -> str:
    """Compute SHA-256 hex digest of whitespace-normalized job posting text."""
    normalized = " ".join((raw_text or "").split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def number_passages(raw_text: str) -> Dict[str, str]:
    """Map non-empty stripped lines in raw_text to sequential passage IDs p1, p2, ..."""
    passages: Dict[str, str] = {}
    idx = 1
    for line in (raw_text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        passages[f"p{idx}"] = stripped
        idx += 1
    return passages


def _normalize_key(text: str) -> str:
    return " ".join((text or "").casefold().split())


def _is_eligibility_boilerplate(text: str) -> bool:
    if not text:
        return False
    return bool(GRADUATION_WINDOW_RE.search(text) or ELIGIBILITY_RE.search(text))


def _clean_skills(raw_skills: Sequence[str]) -> List[str]:
    candidates: List[str] = []
    for item in raw_skills:
        if not isinstance(item, str):
            continue
        cleaned = sanitize_dashes(item).strip()
        if cleaned:
            candidates.append(cleaned)
    filtered = filter_skills(candidates)
    deduped: List[str] = []
    seen: Set[str] = set()
    for skill in filtered:
        key = skill.casefold()
        if key not in seen:
            seen.add(key)
            deduped.append(skill)
    return deduped


def _stem_token(token: str) -> str:
    low = token.lower()
    if len(low) > 4 and low.endswith("ing"):
        return low[:-3]
    if len(low) > 4 and low.endswith("ied"):
        return low[:-3] + "y"
    if len(low) > 4 and low.endswith("ed"):
        return low[:-2]
    if len(low) > 4 and low.endswith("ies"):
        return low[:-3] + "y"
    if len(low) > 3 and low.endswith("es") and low[-3] in "sxz":
        return low[:-2]
    if len(low) > 3 and low.endswith("s") and not low.endswith("ss"):
        return low[:-1]
    return low


def _content_tokens(text: str) -> Set[str]:
    tokens: Set[str] = set()
    for raw_tok in _TOKEN_RE.findall(text or ""):
        low = raw_tok.lower()
        if low in _STOPWORDS:
            continue
        stemmed = _stem_token(low)
        if len(stemmed) >= 3 and stemmed not in _STOPWORDS:
            tokens.add(stemmed)
    return tokens


def _find_taxonomy_spans(text: str, skill: str) -> List[tuple[int, int]]:
    if not text or not skill:
        return []
    escaped = re.escape(skill)
    prefix = r"(?<![\w+#.])" if skill.startswith(".") else r"(?<![\w+#])"
    suffix = r"(?![\w+#&])" if skill == "R" else r"(?![\w+#])"
    flags = 0 if skill in _CASE_SENSITIVE_TAXONOMY_SKILLS else re.IGNORECASE
    spans: List[tuple[int, int]] = []
    for match in re.finditer(rf"{prefix}{escaped}{suffix}", text, flags):
        if skill == "R" and _R_AND_D_FOLLOW_RE.match(text[match.end():]):
            continue
        spans.append((match.start(), match.end()))
    return spans


def _is_plural_duplicate(candidate_cf: str, seen: Set[str]) -> bool:
    if candidate_cf in seen:
        return True
    if (
        len(candidate_cf) >= 4
        and candidate_cf.endswith("s")
        and not candidate_cf.endswith(("ss", "us", "is"))
        and candidate_cf[:-1] in seen
    ):
        return True
    if (
        len(candidate_cf) >= 3
        and not candidate_cf.endswith("s")
        and f"{candidate_cf}s" in seen
    ):
        return True
    return False


def _extract_target_skills(req: PostingRequirement) -> List[str]:
    skills: List[str] = []
    seen: Set[str] = set()
    for skill in _clean_skills(req.skills):
        cf = skill.casefold()
        if _is_plural_duplicate(cf, seen):
            continue
        seen.add(cf)
        skills.append(skill)

    matched_spans: List[tuple[str, List[tuple[int, int]]]] = []
    all_spans: List[tuple[int, int]] = []
    for tax_skill in _SORTED_TAXONOMY:
        spans = _find_taxonomy_spans(req.interpretation, tax_skill)
        if spans:
            matched_spans.append((tax_skill, spans))
            all_spans.extend(spans)

    for tax_skill, spans in matched_spans:
        tax_cf = tax_skill.casefold()
        if _is_plural_duplicate(tax_cf, seen):
            continue
        has_independent_span = any(
            not any(
                outer_start <= start
                and end <= outer_end
                and (outer_end - outer_start) > (end - start)
                for outer_start, outer_end in all_spans
            )
            for start, end in spans
        )
        if has_independent_span:
            seen.add(tax_cf)
            skills.append(tax_skill)

    return skills


def compute_vault_gap_summary(
    requirements: List[PostingRequirement],
    snapshot: ApprovedVaultSnapshot,
) -> List[VaultGapItem]:
    """Deterministically evaluate each posting requirement against an approved vault snapshot."""
    facts_by_entry: Dict[str, List[ApprovedVaultFact]] = {}
    for fact in snapshot.facts:
        if fact.entry_id:
            facts_by_entry.setdefault(fact.entry_id, []).append(fact)

    entry_headers: List[tuple[VaultEntry, str, Set[str]]] = []
    for entry in snapshot.entries:
        header_text = f"{entry.title} {entry.organization}".strip()
        entry_headers.append((entry, header_text, _content_tokens(header_text)))

    fact_tokens_map: Dict[str, Set[str]] = {
        fact.fact_id: _content_tokens(fact.value_text) for fact in snapshot.facts
    }

    results: List[VaultGapItem] = []

    for req in requirements:
        target_skills = _extract_target_skills(req)
        matched_fact_ids: Set[str] = set()
        matched_skills: Set[str] = set()
        missing_skills: Set[str] = set()
        status: GapStatus

        if target_skills:
            for skill in target_skills:
                direct_matching_facts = [
                    fact for fact in snapshot.facts if contains_skill(fact.value_text, skill)
                ]
                direct_entry_ids = {
                    fact.entry_id for fact in direct_matching_facts if fact.entry_id
                }
                skill_supported = bool(direct_matching_facts)
                for fact in direct_matching_facts:
                    matched_fact_ids.add(fact.fact_id)

                for entry, header_text, _ in entry_headers:
                    if not header_text or not contains_skill(header_text, skill):
                        continue
                    skill_supported = True
                    if entry.id not in direct_entry_ids:
                        for entry_fact in facts_by_entry.get(entry.id, []):
                            matched_fact_ids.add(entry_fact.fact_id)

                if skill_supported:
                    matched_skills.add(skill)
                else:
                    missing_skills.add(skill)

            if not missing_skills:
                status = "supported"
            elif matched_skills:
                status = "partial"
            else:
                status = "gap"
        else:
            req_tokens = _content_tokens(req.interpretation)
            if not req_tokens:
                status = "gap"
            else:
                min_fact_overlap = 1 if len(req_tokens) <= 2 else 2
                all_matched_tokens: Set[str] = set()
                matched_entry_ids: Set[str] = set()

                for fact in snapshot.facts:
                    overlap = req_tokens & fact_tokens_map[fact.fact_id]
                    if len(overlap) >= min_fact_overlap:
                        matched_fact_ids.add(fact.fact_id)
                        all_matched_tokens.update(overlap)
                        if fact.entry_id:
                            matched_entry_ids.add(fact.entry_id)

                for entry, _, header_tokens in entry_headers:
                    overlap = req_tokens & header_tokens
                    if len(overlap) >= min_fact_overlap:
                        all_matched_tokens.update(overlap)
                        if entry.id not in matched_entry_ids:
                            for entry_fact in facts_by_entry.get(entry.id, []):
                                matched_fact_ids.add(entry_fact.fact_id)

                overlap_count = len(all_matched_tokens)
                overlap_ratio = overlap_count / len(req_tokens)
                if (len(req_tokens) == 1 and overlap_count == 1) or (
                    overlap_count >= 2 and overlap_ratio >= 0.5
                ):
                    status = "supported"
                elif overlap_count >= min_fact_overlap:
                    status = "partial"
                else:
                    status = "gap"
                    matched_fact_ids.clear()

        results.append(
            VaultGapItem(
                requirement_id=req.id,
                category=req.category,
                interpretation=req.interpretation,
                status=status,
                matched_fact_ids=sorted(matched_fact_ids),
                matched_skills=sorted(matched_skills),
                missing_skills=sorted(missing_skills),
            )
        )

    return results


class JobRequirementsService:
    """Ingests job postings, extracts passage-anchored requirements, and supports edits."""

    def __init__(
        self,
        jobs_repo: JobsRepository,
        scraper: Optional[ScraperService] = None,
    ):
        self.jobs_repo = jobs_repo
        self.scraper = scraper if scraper is not None else ScraperService()

    def create_posting(
        self,
        user_id: str,
        *,
        url: Optional[str] = None,
        raw_text: Optional[str] = None,
        title: str = "",
        company: str = "",
        location: str = "",
        work_mode: str = "",
        salary_range: str = "",
    ) -> JobPosting:
        uid = require_user_id(user_id)
        clean_url = (url or "").strip()
        clean_text = (raw_text or "").strip()
        resolved_title = (title or "").strip()
        resolved_company = (company or "").strip()
        resolved_location = (location or "").strip()
        resolved_work_mode = (work_mode or "").strip()
        resolved_salary = (salary_range or "").strip()

        if clean_url and not clean_text:
            scraped = self.scraper.scrape_url(clean_url)
            scraped_text = (getattr(scraped, "raw_text", "") or "").strip()
            if not scraped_text or any(
                scraped_text.startswith(prefix) for prefix in _SCRAPER_ERROR_PREFIXES
            ):
                raise ValueError(
                    scraped_text or "Could not extract job description text from URL."
                )
            clean_text = scraped_text
            scraped_title = (getattr(scraped, "title", "") or "").strip()
            scraped_company = (getattr(scraped, "company", "") or "").strip()
            scraped_location = (getattr(scraped, "location", "") or "").strip()
            if not resolved_title and scraped_title not in ("", "Unknown Role", "Invalid Target"):
                resolved_title = scraped_title
            if not resolved_company and scraped_company not in ("", "Unknown Company"):
                resolved_company = scraped_company
            if not resolved_location and scraped_location not in ("", "Unknown"):
                resolved_location = scraped_location
        elif not clean_text:
            raise ValueError("Either url or raw_text must be provided.")

        if len(clean_text) < MIN_POSTING_CHARS:
            raise ValueError(
                f"Job description text must be at least {MIN_POSTING_CHARS} characters."
            )
        if len(clean_text) > MAX_EXTRACTED_CHARS:
            raise ValueError(
                f"Job description text exceeds maximum limit of {MAX_EXTRACTED_CHARS:,} characters."
            )

        canonical_url = canonical_posting_url(clean_url)
        posting_hash = compute_posting_hash(clean_text)

        return self.jobs_repo.create_posting(
            user_id=uid,
            raw_text=clean_text,
            source_url=clean_url,
            canonical_url=canonical_url,
            title=resolved_title,
            company=resolved_company,
            location=resolved_location,
            work_mode=resolved_work_mode,
            salary_range=resolved_salary,
            posting_hash=posting_hash,
        )

    def extract_requirements(
        self,
        user_id: str,
        job_id: str,
        ai_engine: AIEngine,
        *,
        force: bool = False,
    ) -> JobPosting:
        posting = self.jobs_repo.get_posting(user_id, job_id)
        if posting is None:
            raise LookupError(f"Job posting not found: {job_id}")

        if posting.requirements and not force:
            return posting

        passages = number_passages(posting.raw_text)
        if not passages:
            raise ValueError("Job posting has no extractable passages.")

        passages_payload = {
            "passages": [
                {"id": pid, "text": text} for pid, text in passages.items()
            ]
        }
        raw_result = call_upstream_ai(
            ai_engine.extract_job_requirements, passages_payload
        )
        if not isinstance(raw_result, dict) or not isinstance(raw_result.get("items"), list):
            raise ValueError("Requirement extraction result must contain a list field 'items'.")

        validated: List[PostingRequirement] = []
        seen_keys: Set[tuple[str, str]] = set()

        for raw_item in raw_result["items"]:
            if not isinstance(raw_item, dict):
                continue

            category = str(raw_item.get("category") or "").strip().lower()
            if category == "eligibility" or category not in VALID_REQUIREMENT_CATEGORIES:
                continue

            interpretation = sanitize_dashes(str(raw_item.get("interpretation") or "")).strip()
            if not interpretation:
                continue

            raw_pids = raw_item.get("source_passage_ids")
            if not isinstance(raw_pids, list) or not raw_pids:
                continue

            valid_pids: List[str] = []
            seen_pids: Set[str] = set()
            all_pids_valid = True
            for pid in raw_pids:
                if not isinstance(pid, str) or pid not in passages:
                    all_pids_valid = False
                    break
                if pid not in seen_pids:
                    seen_pids.add(pid)
                    valid_pids.append(pid)
            if not all_pids_valid or not valid_pids:
                continue

            if _is_eligibility_boilerplate(interpretation) or all(
                _is_eligibility_boilerplate(passages[pid]) for pid in valid_pids
            ):
                continue

            dedup_key = (category, _normalize_key(interpretation))
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            original_text = "\n".join(passages[pid] for pid in valid_pids)
            raw_skills = raw_item.get("skills")
            clean_skills = _clean_skills(raw_skills) if isinstance(raw_skills, list) else []

            validated.append(
                PostingRequirement(
                    id=f"req_{uuid.uuid4().hex[:12]}",
                    category=category,
                    interpretation=interpretation,
                    source_passage_ids=valid_pids,
                    original_text=original_text,
                    skills=clean_skills,
                )
            )

        if not validated:
            raise ValueError(
                "No valid passage-anchored job requirements could be extracted."
            )

        updated = self.jobs_repo.update_requirements(user_id, job_id, validated)
        if updated is None:
            raise LookupError(f"Job posting not found: {job_id}")
        return updated

    def add_requirement(
        self,
        user_id: str,
        job_id: str,
        *,
        category: RequirementCategory,
        interpretation: str,
        skills: Optional[List[str]] = None,
        original_text: str = "",
    ) -> JobPosting:
        if category not in VALID_REQUIREMENT_CATEGORIES:
            raise ValueError(f"Invalid requirement category: {category}")
        clean_interpretation = sanitize_dashes((interpretation or "").strip())
        if not clean_interpretation:
            raise ValueError("Requirement interpretation is required.")
        clean_original = sanitize_dashes((original_text or "").strip())
        clean_skills = _clean_skills(skills or [])

        posting = self.jobs_repo.get_posting(user_id, job_id)
        if posting is None:
            raise LookupError(f"Job posting not found: {job_id}")

        new_req = PostingRequirement(
            id=f"req_{uuid.uuid4().hex[:12]}",
            category=category,
            interpretation=clean_interpretation,
            source_passage_ids=[],
            original_text=clean_original,
            skills=clean_skills,
        )
        updated = self.jobs_repo.update_requirements(
            user_id,
            job_id,
            list(posting.requirements) + [new_req],
        )
        if updated is None:
            raise LookupError(f"Job posting not found: {job_id}")
        return updated

    def update_requirement(
        self,
        user_id: str,
        job_id: str,
        req_id: str,
        *,
        category: Optional[RequirementCategory] = None,
        interpretation: Optional[str] = None,
        skills: Optional[List[str]] = None,
    ) -> JobPosting:
        posting = self.jobs_repo.get_posting(user_id, job_id)
        if posting is None:
            raise LookupError(f"Job posting not found: {job_id}")

        if category is not None and category not in VALID_REQUIREMENT_CATEGORIES:
            raise ValueError(f"Invalid requirement category: {category}")

        clean_interpretation: Optional[str] = None
        if interpretation is not None:
            clean_interpretation = sanitize_dashes(interpretation.strip())
            if not clean_interpretation:
                raise ValueError("Requirement interpretation cannot be empty.")

        clean_skills: Optional[List[str]] = (
            _clean_skills(skills) if skills is not None else None
        )

        found = False
        updated_reqs: List[PostingRequirement] = []
        for req in posting.requirements:
            if req.id == req_id:
                found = True
                updated_reqs.append(
                    PostingRequirement(
                        id=req.id,
                        category=category if category is not None else req.category,
                        interpretation=(
                            clean_interpretation
                            if clean_interpretation is not None
                            else req.interpretation
                        ),
                        source_passage_ids=list(req.source_passage_ids),
                        original_text=req.original_text,
                        skills=(
                            clean_skills if clean_skills is not None else list(req.skills)
                        ),
                    )
                )
            else:
                updated_reqs.append(req)

        if not found:
            raise LookupError(f"Requirement not found: {req_id}")

        updated = self.jobs_repo.update_requirements(user_id, job_id, updated_reqs)
        if updated is None:
            raise LookupError(f"Job posting not found: {job_id}")
        return updated

    def delete_requirement(
        self,
        user_id: str,
        job_id: str,
        req_id: str,
    ) -> JobPosting:
        posting = self.jobs_repo.get_posting(user_id, job_id)
        if posting is None:
            raise LookupError(f"Job posting not found: {job_id}")

        remaining = [req for req in posting.requirements if req.id != req_id]
        if len(remaining) == len(posting.requirements):
            raise LookupError(f"Requirement not found: {req_id}")

        updated = self.jobs_repo.update_requirements(user_id, job_id, remaining)
        if updated is None:
            raise LookupError(f"Job posting not found: {job_id}")
        return updated
