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
from backend.services.ai_engine import AIEngine, parse_needs_clarification, sanitize_dashes
from backend.services.bulletcraft import (
    TECH_ALIAS_FAMILIES,
    _find_tech_spans,
    detect_unverified_technologies,
    has_unfilled_placeholder,
)

MAX_QUESTION_CHARS = 2000

_SALARY_PATTERN = (
    r"\b(?:"
    r"salary\s+(?:expectation|expectations|requirement|requirements|range|target|history)"
    r"|(?:desired|expected|target|current|minimum|preferred)\s+"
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
    r"|earliest\s+availability"
    r"|date\s+available"
    r"|join\s+date"
    r")\b"
)

_RELOCATION_PATTERN = (
    r"\b(?:"
    r"(?:willing|open|able)\s+to\s+relocat(?:e|ing)"
    r"|open\s+to\s+relocation"
    r"|relocation\s+(?:preference|preferences|assistance)"
    r"|require\s+relocation"
    r"|(?:willing|able)\s+to\s+(?:commute|travel)"
    r")\b"
)

_REFERENCES_PATTERN = (
    r"\b(?:"
    r"professional\s+references?"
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

_COMPOUND_NON_AUTH_PROMPT_RE = re.compile(
    r"\b(?:why\s+do\s+you|why\s+are\s+you|describe\s+|tell\s+(?:us|me)\s+|explain\s+)\b",
    re.IGNORECASE,
)

_NEGATION_CUE_RE = re.compile(
    r"\b(?:not|no|never|without|lack|lacking|limited|unfamiliar|yet\s+to|"
    r"haven't|hasn't|didn't|don't|have\s+not|has\s+not|did\s+not|do\s+not)\b",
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


def _filter_affirmatively_claimed_tools(
    text: str, unverified_tools: Sequence[str]
) -> List[str]:
    """Return unverified technologies that appear in affirmative (non-negated) clauses."""
    if not text or not unverified_tools:
        return []
    clauses = re.split(r"[.!?\n;]+", text)
    flagged: List[str] = []
    for canonical in unverified_tools:
        aliases = TECH_ALIAS_FAMILIES.get(canonical, (canonical,))
        found_affirmative = False
        for clause in clauses:
            for alias in aliases:
                for start, _ in _find_tech_spans(clause, alias):
                    prefix = clause[max(0, start - 60) : start].rsplit(",", 1)[-1]
                    if not _NEGATION_CUE_RE.search(prefix):
                        found_affirmative = True
                        break
                if found_affirmative:
                    break
            if found_affirmative:
                break
        if found_affirmative:
            flagged.append(canonical)
    return flagged


def _detect_missing_personal_facts(
    question: str,
    snapshot: ApprovedVaultSnapshot,
    evidence_texts: Sequence[str],
) -> Tuple[List[str], bool]:
    """Identify personal facts requested by question that are missing from Vault/profile.

    Returns (missing_prompts, matched_local_work_auth_only).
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
        valid_fact_ids: Set[str] = {fact.fact_id for fact in snapshot.facts}
        evidence_texts: List[str] = []

        # Collect verified/user-confirmed placeholder-free bullets by entry_id from draft sections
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
                    clean_text = _collapse_sanitized(bullet.text)
                    if not clean_text:
                        continue
                    safe_fids = [fid for fid in bullet.fact_ids if fid in valid_fact_ids]
                    verified_bullets_by_entry.setdefault(entry.entry_id, []).append(
                        {
                            "text": clean_text,
                            "fact_ids": safe_fids,
                        }
                    )
                    evidence_texts.append(clean_text)

        # Approved skills from draft.sections.skills (grounded to valid_fact_ids)
        draft_skill_groups: List[Dict[str, Any]] = []
        for group in draft.sections.skills:
            safe_fids = [fid for fid in group.fact_ids if fid in valid_fact_ids]
            clean_skills = [_collapse_sanitized(s) for s in group.skills if _collapse_sanitized(s)]
            if not clean_skills:
                continue
            draft_skill_groups.append(
                {
                    "category": _collapse_sanitized(group.category),
                    "skills": clean_skills,
                    "fact_ids": safe_fids,
                }
            )
            if safe_fids:
                evidence_texts.extend(clean_skills)

        # Approved entries (strictly non-PII: id, kind, title, organization only)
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

        # Include any draft entries whose bullets are verified even if not in snapshot.entries
        for entry_id, bullets in verified_bullets_by_entry.items():
            if entry_id in seen_entry_ids:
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

        approved_skills: List[Dict[str, Any]] = []
        approved_facts: List[Dict[str, Any]] = []
        for fact in snapshot.facts:
            clean_val = _collapse_sanitized(fact.value_text)
            if not clean_val or has_unfilled_placeholder(clean_val):
                continue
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

        raw_output = ai_engine.draft_cover_letter_v3(payload)
        if not isinstance(raw_output, dict):
            raise ValueError("Cover letter generation response must be a dictionary.")

        subject_line = _collapse_sanitized(str(raw_output.get("subject_line") or ""))
        if not subject_line:
            fallback_parts = [
                part
                for part in (sanitize_dashes(posting.title).strip(), sanitize_dashes(posting.company).strip())
                if part
            ]
            subject_line = f"Application: {' - '.join(fallback_parts)}" if fallback_parts else "Job Application"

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

    def draft_answer(
        self,
        user_id: str,
        draft_id: str,
        *,
        question: str,
        word_limit: Optional[int] = None,
        char_limit: Optional[int] = None,
        tone: str = "professional",
        ai_engine: AIEngine,
    ) -> ApplicationAnswer:
        uid = require_user_id(user_id)
        if not isinstance(question, str) or not question.strip():
            raise ValueError("Question is required.")
        clean_question = question.strip()
        if len(clean_question) > MAX_QUESTION_CHARS:
            raise ValueError(f"Question must be {MAX_QUESTION_CHARS} characters or fewer.")

        if word_limit is not None and (isinstance(word_limit, bool) or not isinstance(word_limit, int) or word_limit <= 0):
            raise ValueError("word_limit must be a positive integer.")
        if char_limit is not None and (isinstance(char_limit, bool) or not isinstance(char_limit, int) or char_limit <= 0):
            raise ValueError("char_limit must be a positive integer.")

        clean_tone = (tone or "professional").strip().lower() or "professional"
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

        missing_facts, matched_work_auth = _detect_missing_personal_facts(
            clean_question, snapshot, evidence_texts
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

        local_work_auth = _collapse_sanitized(snapshot.contact_profile.work_authorization or "")
        if (
            matched_work_auth
            and local_work_auth
            and not _COMPOUND_NON_AUTH_PROMPT_RE.search(clean_question)
        ):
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

        payload: Dict[str, Any] = {
            "question": sanitize_dashes(clean_question),
            "constraints": dict(constraints),
            "job": _build_job_payload(posting),
            "candidate_context": context,
            "unknown_personal_facts": [
                "salary or compensation expectations",
                "work authorization or visa sponsorship status",
                "earliest start date or notice period",
                "relocation or travel preferences",
                "professional references",
                "GPA (unless explicitly present in candidate_context)",
                "security clearance (unless explicitly present in candidate_context)",
            ],
        }

        raw_output = ai_engine.draft_application_answer(payload)
        if not isinstance(raw_output, dict):
            raise ValueError("Application answer response must be a dictionary.")

        answer_text = sanitize_dashes(str(raw_output.get("answer_text") or "")).strip()
        needs_user_input = parse_needs_clarification(raw_output.get("needs_user_input", False))
        clarifying_question = _collapse_sanitized(str(raw_output.get("clarifying_question") or ""))
        citations = [
            fid for fid in _dedupe_str_ids(raw_output.get("citations")) if fid in valid_fact_ids
        ]

        if matched_work_auth and local_work_auth and not needs_user_input and answer_text:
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
