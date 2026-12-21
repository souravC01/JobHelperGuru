import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from backend.models_tailor import (
    ApplicationAnswer,
    CoverLetterDraftV3,
    DraftBullet,
    DraftSectionEntry,
    JobPosting,
    TailoredDraft,
)
from backend.models_vault import ApprovedVaultSnapshot
from backend.repositories.base import require_user_id
from backend.repositories.jobs import JobsRepository
from backend.repositories.tailor import TailorRepository
from backend.repositories.vault import VaultRepository
from backend.services.ai_engine import (
    AIEngine,
    call_upstream_ai,
    parse_needs_clarification,
    sanitize_dashes,
)
from backend.services.bulletcraft import (
    _ALIAS_TO_CANONICAL,
    _DECIMAL_RE,
    _DOTTED_ABBREV_RE,
    _DOTTED_INITIALS_RE,
    _DOTTED_TECH_RE,
    _HONORIFIC_ABBREV_RE,
    _VERSION_RE,
    TECH_ALIAS_FAMILIES,
    _find_tech_spans,
    detect_unverified_technologies,
    has_unfilled_placeholder,
)

MAX_QUESTION_CHARS = 2000
MAX_TONE_CHARS = 40

_SKILL_ITEM_SPLIT_RE = re.compile(r"[,;|\n]+")

_SALARY_PATTERN = (
    r"\b(?:"
    r"salary\s+(?:expectation|expectations|requirement|requirements|range|target|history)"
    r"|(?:desired|expected|target|current|minimum|preferred)\s+"
    r"(?:(?:total|annual|base|target|yearly|monthly|gross|net)\s+)?"
    r"(?:salary|compensation|pay|(?:hourly|daily|bill|pay)\s+rate|ctc|base\s+salary)"
    r"|compensation\s+(?:expectation|expectations|requirement|requirements|range)"
    r"|pay\s+(?:expectation|expectations|range)"
    r"|what\s+(?:salary|compensation|pay)\b"
    r"|hourly\s+rate\s+(?:expectation|expectations|requirement|requirements)"
    r")\b"
)

_WORK_AUTH_PATTERN = (
    r"\b(?:"
    r"work\s+authorization"
    r"|(?:legally\s+)?authorized\s+to\s+work"
    r"|eligible\s+to\s+work"
    r"|visa\s+sponsorship"
    r"|(?:require|need)\s+(?:visa\s+|employment\s+)?sponsorship"
    r"|sponsorship\s+(?:now\s+or\s+in\s+the\s+future|to\s+work)"
    r"|visa\s+status"
    r"|immigration\s+status"
    r"|citizenship\s+status"
    r"|u\.?s\.?\s+citizen(?:ship)?"
    r"|permanent\s+resident"
    r"|h-?1b|f-?1|tn\s+visa|green\s+card"
    r"|(?:opt|cpt)\s+(?:visa|status|ead|authorization|work\s+authorization)"
    r")\b"
)

_START_DATE_PATTERN = (
    r"\b(?:"
    r"(?:earliest|available|expected|preferred)?\s*start\s+date"
    r"|notice\s+period"
    r"|when\s+(?:can|could|are)\s+you\s+(?:available\s+to\s+)?(?:start|join|begin)"
    r"|how\s+soon\s+(?:can|could)\s+you\s+(?:start|join)"
    r"|(?:your|earliest)\s+availability"
    r"|date\s+available"
    r"|join\s+date"
    r")\b"
)

_RELOCATION_PATTERN = (
    r"\b(?:"
    r"(?:willing|open|able)\s+to\s+relocat(?:e|ing)"
    r"|(?:can|could|would|are)\s+you\s+(?:(?:willing|able|open)\s+to\s+)?relocat(?:e|ing)"
    r"|open\s+to\s+relocation"
    r"|relocation\s+(?:preference|preferences|assistance)"
    r"|require\s+relocation"
    r"|(?:willing|able)\s+to\s+(?:commute|travel)"
    r")\b"
)

_REFERENCES_PATTERN = (
    r"\b(?:"
    r"professional\s+references?"
    r"|your\s+(?:professional\s+)?references"
    r"|(?:provide|list|share|supply)\s+(?:(?:\d+|one|two|three|four|five|your|professional|work|former|manager|supervisor|contact)\s+){0,2}references"
    r"|list\s+of\s+(?:your\s+)?(?:professional\s+)?references"
    r"|reference\s+contacts?"
    r")\b"
)

_GPA_PATTERN = r"\b(?:(?:cumulative\s+)?c?gpa|grade\s+point\s+average)\b"

_CLEARANCE_PATTERN = (
    r"\b(?:"
    r"security\s+clearance"
    r"|active\s+clearance"
    r"|clearance\s+level"
    r"|(?:hold|have|possess)\s+(?:(?:a|an|active)\s+)?(?:security\s+)?clearance"
    r"|top\s+secret"
    r"|secret\s+clearance"
    r"|ts/sci"
    r")\b"
)

_SALARY_RE = re.compile(_SALARY_PATTERN, re.IGNORECASE)
_WORK_AUTH_RE = re.compile(_WORK_AUTH_PATTERN, re.IGNORECASE)
_START_DATE_RE = re.compile(_START_DATE_PATTERN, re.IGNORECASE)
_RELOCATION_RE = re.compile(_RELOCATION_PATTERN, re.IGNORECASE)
_REFERENCES_RE = re.compile(_REFERENCES_PATTERN, re.IGNORECASE)
_GPA_RE = re.compile(_GPA_PATTERN, re.IGNORECASE)
_CLEARANCE_RE = re.compile(_CLEARANCE_PATTERN, re.IGNORECASE)

UNKNOWN_PERSONAL_FACT_RE = re.compile(
    "|".join(
        (
            _SALARY_PATTERN,
            _WORK_AUTH_PATTERN,
            _START_DATE_PATTERN,
            _RELOCATION_PATTERN,
            _REFERENCES_PATTERN,
            _GPA_PATTERN,
            _CLEARANCE_PATTERN,
        )
    ),
    re.IGNORECASE,
)

_SENTENCE_BOUNDARY_RE = re.compile(r"[.!?\n;]+")
_SUBCLAUSE_SPLIT_RE = re.compile(
    r"[,:]|\s+-\s+|\b(?:but|however|although|whereas|yet|while)\b",
    re.IGNORECASE,
)

_EXPLICIT_PRE_NEGATION_RE = re.compile(
    r"\b(?:"
    r"(?:do\s+not|don't|have\s+not|haven't|has\s+not|hasn't|did\s+not|didn't)\s+"
    r"(?:yet\s+)?(?:"
    r"have\s+(?:(?:any|direct|hands-on|production|professional|prior|formal)\s+){0,3}"
    r"(?:experience|exposure|background|knowledge|familiarity)"
    r"|use|used|work|worked|build|built|deploy|deployed|implement|implemented|manage|managed|utilize|utilized"
    r")"
    r"|never\s+(?:used|worked|built|deployed|implemented|managed|utilized|"
    r"had\s+(?:(?:any|direct|hands-on|production|prior)\s+){0,2}(?:experience|exposure))"
    r"|no\s+(?:(?:prior|direct|hands-on|production|professional|formal)\s+){0,3}"
    r"(?:experience|exposure|background|knowledge|familiarity|work)"
    r"|not\s+(?:yet\s+)?(?:used|worked|built|deployed|implemented|experienced|familiar|proficient)"
    r"|without\s+(?:(?:any|prior|direct|hands-on|production)\s+){0,2}"
    r"(?:experience|exposure|using|working|having\s+used)"
    r"|lack(?:s|ing|ed)?\s+(?:(?:any|direct|hands-on|production|prior)\s+){0,2}"
    r"(?:experience|exposure|familiarity|background)"
    r"|limited\s+(?:(?:prior|direct|hands-on|production)\s+){0,2}"
    r"(?:experience|exposure|familiarity)"
    r"|unfamiliar\s+with"
    r"|yet\s+to\s+(?:use|work\s+with|deploy|build\s+with)"
    r")\b",
    re.IGNORECASE,
)

_BRACKETED_NEGATION_LEAD_RE = re.compile(
    r"\b(?:(?:do\s+not|don't|have\s+not|haven't)\s+have|have\s+no|no|lack(?:s|ing|ed)?|limited)\s+"
    r"(?:(?:any|prior|direct|hands-on|production|professional|formal|extensive)\s+){0,3}$",
    re.IGNORECASE,
)
_BRACKETED_NEGATION_TAIL_RE = re.compile(
    r"^\s+(?:experience|exposure|background|knowledge|familiarity|skills?|expertise)\b",
    re.IGNORECASE,
)

_EXPLICIT_POST_NEGATION_RE = re.compile(
    r"^\s*(?:is|was)\s+(?:"
    r"not\s+(?:a\s+(?:tool|technology|framework|language|platform|skill|system)|something|one)\s+"
    r"(?:that\s+)?I\s+(?:have\s+|ever\s+)?(?:used|worked\s+with|built\s+with|deployed)"
    r"|something\s+I\s+(?:do\s+not|don't|have\s+not|haven't|never)\s+"
    r"(?:used?|worked?\s+with|built\s+with|deployed?|have\s+(?:experience|exposure)\s+(?:with|in))"
    r"|not\s+(?:in\s+my\s+background|part\s+of\s+my\s+experience)"
    r")\b",
    re.IGNORECASE,
)

_SECONDARY_CLAUSE_SPLIT_RE = re.compile(
    r"(?:,\s*(?:and|also|plus)\s+|\s+(?:and|also|plus)\s+|,\s+)",
    re.IGNORECASE,
)
_INTERROGATIVE_OR_IMPERATIVE_RE = re.compile(
    r"\b(?:"
    r"what|why|how|where|when|which|who|"
    r"describe|summarize|explain|tell|share|list|provide|outline|discuss|elaborate|highlight|walk"
    r")\b",
    re.IGNORECASE,
)


def _collapse_sanitized(text: str) -> str:
    return " ".join(sanitize_dashes(text or "").split())


def _dedupe_str_ids(raw_values: Any) -> List[str]:
    if not isinstance(raw_values, list):
        return []
    result: List[str] = []
    seen: Set[str] = set()
    for item in raw_values:
        if not isinstance(item, str):
            continue
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
    return result


def _is_bullet_verified(bullet: DraftBullet) -> bool:
    """Return True only if bullet is verified or explicitly user-confirmed and placeholder-free."""
    if not (bullet.text or "").strip():
        return False
    if has_unfilled_placeholder(bullet.text):
        return False
    if bullet.claim_status in {"VERIFIED", "VERIFIED_DERIVED_METRIC"}:
        return True
    return bool(bullet.user_confirmed)


def _skill_fact_items(value_text: str) -> Set[str]:
    """Extract normalized list items from an explicit skill/tool vault fact."""
    cleaned = sanitize_dashes(value_text or "")
    items: Set[str] = set()
    for chunk in _SKILL_ITEM_SPLIT_RE.split(cleaned):
        item = " ".join(chunk.split()).strip()
        if not item:
            continue
        items.add(item.casefold())
        if ":" in item:
            _, after = item.split(":", 1)
            after_clean = " ".join(after.split()).strip()
            if after_clean:
                items.add(after_clean.casefold())
    return items


def _is_skill_evidenced(
    skill_text: str,
    approved_fact_texts: Sequence[str],
    approved_skill_items: Set[str],
) -> bool:
    """Verify an individual draft skill is still supported by current approved Vault facts."""
    clean = _collapse_sanitized(skill_text)
    if not clean:
        return False

    canonical = _ALIAS_TO_CANONICAL.get(clean.casefold())
    if canonical is not None:
        return not detect_unverified_technologies(canonical, list(approved_fact_texts))

    if detect_unverified_technologies(clean, list(approved_fact_texts)):
        return False
    return clean.casefold() in approved_skill_items


def _mask_non_boundary_periods(text: str) -> str:
    """Replace periods inside dotted tech names, decimals, versions, and abbreviations
    with same-length underscores so sentence splitting preserves exact character offsets."""
    masked = text
    for pattern in (
        _DOTTED_TECH_RE,
        _VERSION_RE,
        _DECIMAL_RE,
        _DOTTED_ABBREV_RE,
        _HONORIFIC_ABBREV_RE,
        _DOTTED_INITIALS_RE,
    ):
        masked = pattern.sub(lambda m: m.group(0).replace(".", "_"), masked)
    return masked


def _split_sentences_preserving_dotted_tokens(text: str) -> List[str]:
    if not text:
        return []
    masked = _mask_non_boundary_periods(text)
    sentences: List[str] = []
    pos = 0
    for match in _SENTENCE_BOUNDARY_RE.finditer(masked):
        chunk = text[pos : match.start()].strip()
        if chunk:
            sentences.append(chunk)
        pos = match.end()
    tail = text[pos:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def _is_span_explicitly_negated(subclause: str, start: int, end: int) -> bool:
    prefix = subclause[max(0, start - 80) : start]
    suffix = subclause[end : end + 80]

    if _EXPLICIT_PRE_NEGATION_RE.search(prefix):
        return True
    if _BRACKETED_NEGATION_LEAD_RE.search(prefix) and _BRACKETED_NEGATION_TAIL_RE.search(suffix):
        return True
    if _EXPLICIT_POST_NEGATION_RE.search(suffix):
        return True
    return False


def _filter_affirmatively_claimed_tools(
    text: str, unverified_tools: Sequence[str]
) -> List[str]:
    """Return unverified technologies that appear in affirmative (non-negated) sub-clauses."""
    if not text or not unverified_tools:
        return []

    subclauses: List[str] = []
    for sentence in _split_sentences_preserving_dotted_tokens(text):
        for part in _SUBCLAUSE_SPLIT_RE.split(sentence):
            stripped = part.strip()
            if stripped:
                subclauses.append(stripped)

    flagged: List[str] = []
    for canonical in unverified_tools:
        aliases = TECH_ALIAS_FAMILIES.get(canonical, (canonical,))
        found_affirmative = False
        for subclause in subclauses:
            for alias in aliases:
                for start, end in _find_tech_spans(subclause, alias):
                    if not _is_span_explicitly_negated(subclause, start, end):
                        found_affirmative = True
                        break
                if found_affirmative:
                    break
            if found_affirmative:
                break
        if found_affirmative:
            flagged.append(canonical)
    return flagged


def _is_pure_work_auth_question(question: str) -> bool:
    """Return True ONLY if the question is purely about work authorization / visa status
    and contains no second non-auth question, clause, interrogative, or imperative."""
    if not _WORK_AUTH_RE.search(question):
        return False
    if question.count("?") > 1:
        return False

    sentences = _split_sentences_preserving_dotted_tokens(question)
    if len(sentences) > 1:
        for sentence in sentences:
            if not _WORK_AUTH_RE.search(sentence):
                return False

    for sentence in sentences:
        parts = [p.strip() for p in _SECONDARY_CLAUSE_SPLIT_RE.split(sentence) if p.strip()]
        if len(parts) <= 1:
            continue
        for part in parts:
            if _WORK_AUTH_RE.search(part):
                continue
            if _INTERROGATIVE_OR_IMPERATIVE_RE.search(part):
                return False
            if len(part.split()) >= 4:
                return False
    return True


def _detect_missing_personal_facts(
    question: str,
    snapshot: ApprovedVaultSnapshot,
    evidence_texts: Sequence[str],
) -> Tuple[List[str], bool]:
    """Identify personal facts requested by question that are missing from Vault/profile.

    Returns (missing_prompts, matched_work_auth).
    """
    evidence_blob = "\n".join(text for text in evidence_texts if text)
    missing: List[str] = []
    matched_work_auth = False

    if _SALARY_RE.search(question):
        missing.append("your salary or compensation expectations")

    if _WORK_AUTH_RE.search(question):
        matched_work_auth = True
        if not (snapshot.contact_profile.work_authorization or "").strip():
            missing.append("your work authorization or visa sponsorship status")

    if _START_DATE_RE.search(question):
        missing.append("your earliest start date or notice period")

    if _RELOCATION_RE.search(question):
        missing.append("your relocation or travel preferences")

    if _REFERENCES_RE.search(question):
        missing.append("your professional references")

    if _GPA_RE.search(question) and not _GPA_RE.search(evidence_blob):
        missing.append("your GPA")

    if _CLEARANCE_RE.search(question) and not _CLEARANCE_RE.search(evidence_blob):
        missing.append("your security clearance status")

    return missing, matched_work_auth


def _build_clarifying_question(missing_items: Sequence[str]) -> str:
    if not missing_items:
        return "Please provide the missing personal details needed to answer this question accurately."
    if len(missing_items) == 1:
        return f"Please share {missing_items[0]} so this application question can be answered accurately."
    joined = ", ".join(missing_items[:-1]) + f" and {missing_items[-1]}"
    return f"Please share {joined} so this application question can be answered accurately."


def _build_job_payload(posting: JobPosting) -> Dict[str, Any]:
    return {
        "title": sanitize_dashes(posting.title),
        "company": sanitize_dashes(posting.company),
        "work_mode": sanitize_dashes(posting.work_mode),
        "requirements": [
            {
                "id": req.id,
                "category": req.category,
                "interpretation": sanitize_dashes(req.interpretation),
                "skills": [sanitize_dashes(skill) for skill in req.skills],
            }
            for req in posting.requirements
        ],
    }


class OutreachV3Service:
    """Unified vault-backed cover letter and application Q&A service."""

    def __init__(
        self,
        vault_repo: VaultRepository,
        jobs_repo: JobsRepository,
        tailor_repo: TailorRepository,
    ):
        self.vault_repo = vault_repo
        self.jobs_repo = jobs_repo
        self.tailor_repo = tailor_repo

    def _build_verified_context(
        self,
        draft: TailoredDraft,
        snapshot: ApprovedVaultSnapshot,
    ) -> Tuple[Dict[str, Any], List[str], Set[str]]:
        """Extract strictly non-PII verified draft bullets, approved skills, and entry titles/orgs."""
        valid_fact_ids: Set[str] = set()
        approved_skills: List[Dict[str, Any]] = []
        approved_facts: List[Dict[str, Any]] = []
        approved_fact_texts: List[str] = []
        approved_skill_items: Set[str] = set()
        evidence_texts: List[str] = []

        # 1. Build valid_fact_ids and approved facts strictly excluding placeholder facts
        for fact in snapshot.facts:
            clean_val = _collapse_sanitized(fact.value_text)
            if not clean_val or has_unfilled_placeholder(clean_val):
                continue
            valid_fact_ids.add(fact.fact_id)
            approved_fact_texts.append(clean_val)
            evidence_texts.append(clean_val)
            fact_payload = {
                "fact_id": fact.fact_id,
                "entry_id": fact.entry_id,
                "kind": fact.kind,
                "value_text": clean_val,
            }
            approved_facts.append(fact_payload)
            if fact.kind in {"skill", "tool"}:
                approved_skills.append(fact_payload)
                approved_skill_items.update(_skill_fact_items(clean_val))

        # 2. Collect verified/user-confirmed placeholder-free bullets by entry_id.
        # Non-user_confirmed bullets MUST cite at least one still-approved Vault fact.
        verified_bullets_by_entry: Dict[str, List[Dict[str, Any]]] = {}
        draft_entries_by_id: Dict[str, DraftSectionEntry] = {}

        section_lists: Tuple[Sequence[DraftSectionEntry], ...] = (
            draft.sections.work,
            draft.sections.projects,
            draft.sections.education,
        )
        for entries in section_lists:
            for entry in entries:
                draft_entries_by_id[entry.entry_id] = entry
                for bullet in entry.bullets:
                    if not _is_bullet_verified(bullet):
                        continue
                    safe_fids = [fid for fid in bullet.fact_ids if fid in valid_fact_ids]
                    if not bullet.user_confirmed and not safe_fids:
                        continue
                    clean_text = _collapse_sanitized(bullet.text)
                    if not clean_text:
                        continue
                    verified_bullets_by_entry.setdefault(entry.entry_id, []).append(
                        {
                            "text": clean_text,
                            "fact_ids": safe_fids,
                        }
                    )
                    evidence_texts.append(clean_text)

        # 3. Filter draft.sections.skills against current approved Vault facts
        draft_skill_groups: List[Dict[str, Any]] = []
        for group in draft.sections.skills:
            safe_fids = [fid for fid in group.fact_ids if fid in valid_fact_ids]
            if not safe_fids:
                continue
            verified_skills = [
                _collapse_sanitized(skill)
                for skill in group.skills
                if _is_skill_evidenced(skill, approved_fact_texts, approved_skill_items)
            ]
            if not verified_skills:
                continue
            draft_skill_groups.append(
                {
                    "category": _collapse_sanitized(group.category),
                    "skills": verified_skills,
                    "fact_ids": safe_fids,
                }
            )
            evidence_texts.extend(verified_skills)

        # 4. Approved entries (strictly non-PII: id, kind, title, organization only)
        entries_payload: List[Dict[str, Any]] = []
        seen_entry_ids: Set[str] = set()
        for vault_entry in snapshot.entries:
            seen_entry_ids.add(vault_entry.id)
            clean_title = _collapse_sanitized(vault_entry.title)
            clean_org = _collapse_sanitized(vault_entry.organization)
            if clean_title:
                evidence_texts.append(clean_title)
            if clean_org:
                evidence_texts.append(clean_org)
            entries_payload.append(
                {
                    "entry_id": vault_entry.id,
                    "kind": vault_entry.kind,
                    "title": clean_title,
                    "organization": clean_org,
                    "verified_bullets": verified_bullets_by_entry.get(vault_entry.id, []),
                }
            )

        # Include orphan draft entries ONLY when they still have surviving verified bullets
        for entry_id, bullets in verified_bullets_by_entry.items():
            if entry_id in seen_entry_ids or not bullets:
                continue
            draft_entry = draft_entries_by_id[entry_id]
            clean_title = _collapse_sanitized(draft_entry.title)
            clean_org = _collapse_sanitized(draft_entry.organization)
            if clean_title:
                evidence_texts.append(clean_title)
            if clean_org:
                evidence_texts.append(clean_org)
            entries_payload.append(
                {
                    "entry_id": entry_id,
                    "kind": draft_entry.kind,
                    "title": clean_title,
                    "organization": clean_org,
                    "verified_bullets": bullets,
                }
            )

        non_pii_context: Dict[str, Any] = {
            "skills": draft_skill_groups,
            "approved_skills": approved_skills,
            "entries": entries_payload,
            "approved_facts": approved_facts,
        }
        return non_pii_context, evidence_texts, valid_fact_ids

    def generate_cover_letter(
        self,
        user_id: str,
        draft_id: str,
        ai_engine: AIEngine,
    ) -> CoverLetterDraftV3:
        uid = require_user_id(user_id)
        draft = self.tailor_repo.get_draft(uid, draft_id)
        if draft is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")

        posting = self.jobs_repo.get_posting(uid, draft.job_posting_id)
        if posting is None:
            raise LookupError(f"Job posting not found: {draft.job_posting_id}")

        snapshot = self.vault_repo.get_approved_snapshot(uid)
        context, evidence_texts, valid_fact_ids = self._build_verified_context(draft, snapshot)
        if not evidence_texts:
            raise ValueError(
                "Approve at least one fact in your Vault or confirm a draft bullet before generating a cover letter."
            )

        payload: Dict[str, Any] = {
            "job": _build_job_payload(posting),
            "candidate_context": context,
        }

        raw_output = call_upstream_ai(ai_engine.draft_cover_letter_v3, payload)
        if not isinstance(raw_output, dict):
            raise ValueError("Cover letter generation response must be a dictionary.")

        subject_line = _collapse_sanitized(str(raw_output.get("subject_line") or ""))
        if not subject_line:
            fallback_parts = [
                part
                for part in (
                    sanitize_dashes(posting.title).strip(),
                    sanitize_dashes(posting.company).strip(),
                )
                if part
            ]
            subject_line = (
                f"Application: {' - '.join(fallback_parts)}"
                if fallback_parts
                else "Job Application"
            )

        raw_paragraphs = raw_output.get("paragraphs")
        if isinstance(raw_paragraphs, list):
            paragraphs = [
                _collapse_sanitized(str(p))
                for p in raw_paragraphs
                if p is not None and _collapse_sanitized(str(p))
            ]
        elif isinstance(raw_paragraphs, str):
            paragraphs = [
                _collapse_sanitized(chunk)
                for chunk in raw_paragraphs.split("\n\n")
                if _collapse_sanitized(chunk)
            ]
        else:
            paragraphs = []

        linkedin_note = _collapse_sanitized(str(raw_output.get("linkedin_note") or ""))
        citations = [
            fid for fid in _dedupe_str_ids(raw_output.get("citations")) if fid in valid_fact_ids
        ]

        generated_text = "\n".join(
            part for part in (subject_line, *paragraphs, linkedin_note) if part
        )
        unverified_tools = detect_unverified_technologies(generated_text, evidence_texts)

        # Attach candidate signature locally after LLM returns (never sent in prompt)
        signature_name = _collapse_sanitized(snapshot.contact_profile.full_name or "")

        return CoverLetterDraftV3(
            draft_id=draft.id,
            draft_revision=draft.draft_revision,
            subject_line=subject_line,
            paragraphs=paragraphs,
            linkedin_note=linkedin_note,
            signature_name=signature_name,
            citations=citations,
            unverified_tools=unverified_tools,
        )

    def _classify_answer_route(
        self,
        question: str,
        snapshot: ApprovedVaultSnapshot,
        evidence_texts: Sequence[str],
    ) -> Tuple[List[str], bool, bool, str]:
        missing_facts, matched_work_auth = _detect_missing_personal_facts(
            question, snapshot, evidence_texts
        )
        local_work_auth = _collapse_sanitized(
            snapshot.contact_profile.work_authorization or ""
        )
        is_pure_work_auth = matched_work_auth and _is_pure_work_auth_question(question)
        return missing_facts, matched_work_auth, is_pure_work_auth, local_work_auth

    def requires_llm_for_answer(
        self,
        user_id: str,
        draft_id: str,
        question: str,
    ) -> bool:
        """Return False when draft_answer will short-circuit locally without calling an LLM."""
        uid = require_user_id(user_id)
        if not isinstance(question, str) or not question.strip():
            raise ValueError("Question is required.")
        clean_question = question.strip()
        if len(clean_question) > MAX_QUESTION_CHARS:
            raise ValueError(f"Question must be {MAX_QUESTION_CHARS} characters or fewer.")

        draft = self.tailor_repo.get_draft(uid, draft_id)
        if draft is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")

        posting = self.jobs_repo.get_posting(uid, draft.job_posting_id)
        if posting is None:
            raise LookupError(f"Job posting not found: {draft.job_posting_id}")

        snapshot = self.vault_repo.get_approved_snapshot(uid)
        _, evidence_texts, _ = self._build_verified_context(draft, snapshot)
        missing_facts, _, is_pure_work_auth, local_work_auth = self._classify_answer_route(
            clean_question, snapshot, evidence_texts
        )
        if missing_facts:
            return False
        if is_pure_work_auth and local_work_auth:
            return False
        return True

    def draft_answer(
        self,
        user_id: str,
        draft_id: str,
        *,
        question: str,
        word_limit: Optional[int] = None,
        char_limit: Optional[int] = None,
        tone: str = "professional",
        ai_engine: Optional[AIEngine] = None,
    ) -> ApplicationAnswer:
        uid = require_user_id(user_id)
        if not isinstance(question, str) or not question.strip():
            raise ValueError("Question is required.")
        clean_question = question.strip()
        if len(clean_question) > MAX_QUESTION_CHARS:
            raise ValueError(f"Question must be {MAX_QUESTION_CHARS} characters or fewer.")

        if word_limit is not None and (
            isinstance(word_limit, bool) or not isinstance(word_limit, int) or word_limit <= 0
        ):
            raise ValueError("word_limit must be a positive integer.")
        if char_limit is not None and (
            isinstance(char_limit, bool) or not isinstance(char_limit, int) or char_limit <= 0
        ):
            raise ValueError("char_limit must be a positive integer.")

        if tone is None:
            clean_tone = "professional"
        elif not isinstance(tone, str):
            raise ValueError("tone must be a string.")
        else:
            clean_tone = _collapse_sanitized(tone).lower() or "professional"
            if len(clean_tone) > MAX_TONE_CHARS:
                raise ValueError(f"tone must be {MAX_TONE_CHARS} characters or fewer.")

        constraints: Dict[str, Any] = {"tone": clean_tone}
        if word_limit is not None:
            constraints["word_limit"] = word_limit
        if char_limit is not None:
            constraints["char_limit"] = char_limit

        draft = self.tailor_repo.get_draft(uid, draft_id)
        if draft is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")

        posting = self.jobs_repo.get_posting(uid, draft.job_posting_id)
        if posting is None:
            raise LookupError(f"Job posting not found: {draft.job_posting_id}")

        snapshot = self.vault_repo.get_approved_snapshot(uid)
        context, evidence_texts, valid_fact_ids = self._build_verified_context(draft, snapshot)

        missing_facts, matched_work_auth, is_pure_work_auth, local_work_auth = (
            self._classify_answer_route(clean_question, snapshot, evidence_texts)
        )
        if missing_facts:
            return self.tailor_repo.create_answer(
                user_id=uid,
                draft_id=draft.id,
                job_posting_id=draft.job_posting_id,
                question=clean_question,
                constraints=constraints,
                answer_text="",
                citations=[],
                needs_user_input=True,
                clarifying_question=_build_clarifying_question(missing_facts),
                draft_revision=draft.draft_revision,
            )

        if is_pure_work_auth and local_work_auth:
            local_answer = (
                local_work_auth
                if local_work_auth.endswith((".", "!", "?"))
                else f"{local_work_auth}."
            )
            return self.tailor_repo.create_answer(
                user_id=uid,
                draft_id=draft.id,
                job_posting_id=draft.job_posting_id,
                question=clean_question,
                constraints=constraints,
                answer_text=local_answer,
                citations=[],
                needs_user_input=False,
                clarifying_question="",
                draft_revision=draft.draft_revision,
            )

        if not evidence_texts:
            raise ValueError(
                "Approve at least one fact in your Vault or confirm a draft bullet before drafting application answers."
            )

        if ai_engine is None:
            raise RuntimeError("AI provider API key is required for application Q&A drafting.")

        is_hybrid_work_auth = matched_work_auth and bool(local_work_auth) and not is_pure_work_auth
        llm_constraints = dict(constraints)
        unknown_personal_facts = [
            "salary or compensation expectations",
            "earliest start date or notice period",
            "relocation or travel preferences",
            "professional references",
            "GPA (unless explicitly present in candidate_context)",
            "security clearance (unless explicitly present in candidate_context)",
        ]
        if is_hybrid_work_auth:
            llm_constraints["work_authorization_handled_locally"] = True
        else:
            unknown_personal_facts.insert(1, "work authorization or visa sponsorship status")

        payload: Dict[str, Any] = {
            "question": sanitize_dashes(clean_question),
            "constraints": llm_constraints,
            "job": _build_job_payload(posting),
            "candidate_context": context,
            "unknown_personal_facts": unknown_personal_facts,
        }

        raw_output = call_upstream_ai(ai_engine.draft_application_answer, payload)
        if not isinstance(raw_output, dict):
            raise ValueError("Application answer response must be a dictionary.")

        answer_text = sanitize_dashes(str(raw_output.get("answer_text") or "")).strip()
        needs_user_input = parse_needs_clarification(raw_output.get("needs_user_input", False))
        clarifying_question = _collapse_sanitized(str(raw_output.get("clarifying_question") or ""))
        citations = [
            fid for fid in _dedupe_str_ids(raw_output.get("citations")) if fid in valid_fact_ids
        ]

        if is_hybrid_work_auth and not needs_user_input and answer_text:
            work_auth_sentence = (
                local_work_auth
                if local_work_auth.endswith((".", "!", "?"))
                else f"{local_work_auth}."
            )
            answer_text = f"{answer_text}\n\nWork authorization: {work_auth_sentence}"

        if not needs_user_input and answer_text:
            unverified_in_answer = detect_unverified_technologies(answer_text, evidence_texts)
            affirmatively_claimed = _filter_affirmatively_claimed_tools(
                answer_text, unverified_in_answer
            )
            if affirmatively_claimed:
                needs_user_input = True
                tool_note = (
                    f"Please confirm whether you have direct experience with "
                    f"{', '.join(affirmatively_claimed)} before submitting this answer."
                )
                clarifying_question = (
                    f"{clarifying_question} {tool_note}".strip()
                    if clarifying_question
                    else tool_note
                )

        if needs_user_input and not clarifying_question:
            clarifying_question = (
                "Please provide the missing personal detail needed to answer this question accurately."
            )

        return self.tailor_repo.create_answer(
            user_id=uid,
            draft_id=draft.id,
            job_posting_id=draft.job_posting_id,
            question=clean_question,
            constraints=constraints,
            answer_text=answer_text,
            citations=citations,
            needs_user_input=needs_user_input,
            clarifying_question=clarifying_question,
            draft_revision=draft.draft_revision,
        )

    def list_answers(self, user_id: str, draft_id: str) -> List[ApplicationAnswer]:
        uid = require_user_id(user_id)
        draft = self.tailor_repo.get_draft(uid, draft_id)
        if draft is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")

        answers = self.tailor_repo.list_answers(uid, draft_id=draft_id)
        return [
            ans.model_copy(update={"is_stale": ans.draft_revision != draft.draft_revision})
            for ans in answers
        ]
