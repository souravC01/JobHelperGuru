import uuid
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field

from backend.models_tailor import (
    ClaimStatus,
    DraftBullet,
    DraftSectionEntry,
    DraftSections,
    JobPosting,
    SectionName,
    SkillGroup,
    TailoredDraft,
    TemplateId,
    default_section_status,
)
from backend.models_vault import (
    ApprovedVaultFact,
    ApprovedVaultSnapshot,
    VaultEntry,
    VaultFactCreate,
)
from backend.repositories.base import require_user_id
from backend.repositories.jobs import JobsRepository
from backend.repositories.tailor import VALID_SECTION_NAMES, TailorRepository
from backend.repositories.vault import VaultRepository
from backend.services.ai_engine import AIEngine, sanitize_dashes
from backend.services.bulletcraft import (
    TECH_ALIAS_FAMILIES,
    _ALIAS_TO_CANONICAL,
    _EVIDENCE_IMPLIES,
    check_export_readiness,
    detect_unverified_technologies,
    has_unfilled_placeholder,
    verify_draft_bullet,
)
from backend.services.requirements import compute_vault_gap_summary
from backend.services.skill_matching import contains_skill

FALLBACK_WARNING = "Reverted to verified vault wording after verification check."
VALID_CLAIM_STATUSES = frozenset(
    {"VERIFIED", "VERIFIED_DERIVED_METRIC", "UNVERIFIED_SKILL", "UNVERIFIED_METRIC"}
)
SECTION_ENTRY_KINDS: Dict[str, Set[str]] = {
    "work": {"work", "internship"},
    "projects": {"project"},
    "education": {"education", "certification"},
}
DEFAULT_EDUCATION_BULLET_CAP = 6


class SectionBudget(BaseModel):
    max_work_entries: int
    work_bullets_per_entry: Dict[str, int] = Field(default_factory=dict)
    max_projects: int
    project_bullets: int
    max_skill_categories: int = 4


def compute_section_budget(snapshot: ApprovedVaultSnapshot) -> SectionBudget:
    """Compute a dynamic 1-page section budget based on work/internship and project counts."""
    work_entries = [
        entry for entry in snapshot.entries if entry.kind in {"work", "internship"}
    ]
    project_entries = [entry for entry in snapshot.entries if entry.kind == "project"]

    if len(work_entries) <= 1:
        work_bullets = {work_entries[0].id: 6} if work_entries else {}
        return SectionBudget(
            max_work_entries=1,
            work_bullets_per_entry=work_bullets,
            max_projects=min(3, len(project_entries)),
            project_bullets=3,
            max_skill_categories=4,
        )

    if len(work_entries) == 2:
        work_bullets = {entry.id: 4 for entry in work_entries}
        return SectionBudget(
            max_work_entries=2,
            work_bullets_per_entry=work_bullets,
            max_projects=min(2, len(project_entries)),
            project_bullets=3,
            max_skill_categories=4,
        )

    work_bullets = {
        work_entries[0].id: 4,
        work_entries[1].id: 3,
        work_entries[2].id: 3,
    }
    return SectionBudget(
        max_work_entries=3,
        work_bullets_per_entry=work_bullets,
        max_projects=min(1, len(project_entries)),
        project_bullets=2,
        max_skill_categories=4,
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


def _is_fact_allowed_for_entry(fact: ApprovedVaultFact, entry_id: str) -> bool:
    return fact.entry_id == entry_id or (
        fact.entry_id is None and fact.kind in {"skill", "tool"}
    )


def _first_valid_cited_fact(
    fact_ids: Sequence[str],
    entry_id: str,
    facts_by_id: Dict[str, ApprovedVaultFact],
) -> Optional[ApprovedVaultFact]:
    standalone_candidate: Optional[ApprovedVaultFact] = None
    for fid in fact_ids:
        fact = facts_by_id.get(fid)
        if fact is None:
            continue
        if fact.entry_id == entry_id:
            return fact
        if (
            standalone_candidate is None
            and fact.entry_id is None
            and fact.kind in {"skill", "tool"}
        ):
            standalone_candidate = fact
    return standalone_candidate


def _build_entry_evidence(
    entry_id: str,
    cited_fact_ids: Sequence[str],
    snapshot: ApprovedVaultSnapshot,
) -> List[str]:
    facts_by_id = {fact.fact_id: fact for fact in snapshot.facts}
    evidence: List[str] = []
    for fid in cited_fact_ids:
        fact = facts_by_id.get(fid)
        if fact is not None and _is_fact_allowed_for_entry(fact, entry_id):
            evidence.append(fact.value_text)
    for fact in snapshot.facts:
        if fact.entry_id == entry_id:
            evidence.append(fact.value_text)
    for entry in snapshot.entries:
        if entry.id == entry_id:
            if entry.title:
                evidence.append(entry.title)
            if entry.organization:
                evidence.append(entry.organization)
    return evidence


def _matching_fact_ids_for_skill(
    skill_text: str,
    snapshot: ApprovedVaultSnapshot,
    all_fact_texts: Sequence[str],
) -> List[str]:
    """Verify a skill item against approved vault facts using alias-aware skill matching."""
    clean = _collapse_sanitized(skill_text)
    if not clean:
        return []
    if detect_unverified_technologies(clean, list(all_fact_texts)):
        return []

    canonical = _ALIAS_TO_CANONICAL.get(clean.casefold())
    candidate_aliases: List[str] = []
    if canonical:
        candidate_aliases.extend(TECH_ALIAS_FAMILIES.get(canonical, (canonical,)))
        for child_tech, implied_parents in _EVIDENCE_IMPLIES.items():
            if canonical in implied_parents:
                candidate_aliases.extend(
                    TECH_ALIAS_FAMILIES.get(child_tech, (child_tech,))
                )
    else:
        candidate_aliases.append(clean)

    unique_aliases = list(dict.fromkeys(candidate_aliases))
    matched_ids: List[str] = []
    for fact in snapshot.facts:
        if any(contains_skill(fact.value_text, alias) for alias in unique_aliases):
            matched_ids.append(fact.fact_id)
    return matched_ids


def _locate_bullet(
    sections: DraftSections,
    bullet_id: str,
) -> Optional[Tuple[SectionName, DraftSectionEntry, int, DraftBullet]]:
    section_lists: Tuple[Tuple[SectionName, List[DraftSectionEntry]], ...] = (
        ("work", sections.work),
        ("projects", sections.projects),
        ("education", sections.education),
    )
    for section_name, entries in section_lists:
        for entry in entries:
            for idx, bullet in enumerate(entry.bullets):
                if bullet.id == bullet_id:
                    return section_name, entry, idx, bullet
    return None


class TailoringService:
    """Resumable per-section resume tailoring engine with BulletCraft verification."""

    def __init__(
        self,
        vault_repo: VaultRepository,
        jobs_repo: JobsRepository,
        tailor_repo: TailorRepository,
    ):
        self.vault_repo = vault_repo
        self.jobs_repo = jobs_repo
        self.tailor_repo = tailor_repo

    def _build_non_pii_section_payload(
        self,
        section: SectionName,
        posting: JobPosting,
        snapshot: ApprovedVaultSnapshot,
        budget: SectionBudget,
    ) -> Dict[str, Any]:
        """Build a strictly non-PII payload omitting contact_profile and entry metadata."""
        facts_by_entry: Dict[str, List[ApprovedVaultFact]] = {}
        standalone_facts: List[ApprovedVaultFact] = []
        for fact in snapshot.facts:
            if fact.entry_id:
                facts_by_entry.setdefault(fact.entry_id, []).append(fact)
            else:
                standalone_facts.append(fact)

        requirements_payload = [
            {
                "id": req.id,
                "category": req.category,
                "interpretation": req.interpretation,
                "skills": list(req.skills),
            }
            for req in posting.requirements
        ]

        payload: Dict[str, Any] = {
            "section": section,
            "job": {
                "title": posting.title,
                "company": posting.company,
            },
            "requirements": requirements_payload,
            "budget": budget.model_dump(),
        }

        if section == "skills":
            payload["approved_facts"] = [
                {
                    "fact_id": fact.fact_id,
                    "entry_id": fact.entry_id,
                    "kind": fact.kind,
                    "value_text": fact.value_text,
                }
                for fact in snapshot.facts
            ]
            return payload

        allowed_kinds = SECTION_ENTRY_KINDS[section]
        entries_payload: List[Dict[str, Any]] = []
        for entry in snapshot.entries:
            if entry.kind not in allowed_kinds:
                continue
            entries_payload.append(
                {
                    "id": entry.id,
                    "kind": entry.kind,
                    "title": entry.title,
                    "facts": [
                        {
                            "fact_id": fact.fact_id,
                            "kind": fact.kind,
                            "value_text": fact.value_text,
                        }
                        for fact in facts_by_entry.get(entry.id, [])
                    ],
                }
            )

        payload["entries"] = entries_payload
        payload["standalone_facts"] = [
            {
                "fact_id": fact.fact_id,
                "kind": fact.kind,
                "value_text": fact.value_text,
            }
            for fact in standalone_facts
            if fact.kind in {"skill", "tool"}
        ]
        return payload

    def _assemble_entry_section(
        self,
        section: SectionName,
        raw_output: Dict[str, Any],
        posting: JobPosting,
        snapshot: ApprovedVaultSnapshot,
        budget: SectionBudget,
    ) -> List[DraftSectionEntry]:
        raw_entries = raw_output.get("entries", [])
        if not isinstance(raw_entries, list):
            raise ValueError(f"Drafted {section} section must contain a list field 'entries'.")

        allowed_kinds = SECTION_ENTRY_KINDS[section]
        allowed_entries: Dict[str, VaultEntry] = {
            entry.id: entry for entry in snapshot.entries if entry.kind in allowed_kinds
        }
        facts_by_id: Dict[str, ApprovedVaultFact] = {
            fact.fact_id: fact for fact in snapshot.facts
        }
        valid_req_ids = {req.id for req in posting.requirements}

        max_entries: Optional[int] = None
        if section == "work":
            max_entries = budget.max_work_entries
        elif section == "projects":
            max_entries = budget.max_projects

        assembled: List[DraftSectionEntry] = []
        seen_entry_ids: Set[str] = set()

        for raw_entry in raw_entries:
            if not isinstance(raw_entry, dict):
                continue
            entry_id = str(raw_entry.get("entry_id") or "").strip()
            if not entry_id or entry_id not in allowed_entries or entry_id in seen_entry_ids:
                continue
            if max_entries is not None and len(assembled) >= max_entries:
                break
            seen_entry_ids.add(entry_id)

            vault_entry = allowed_entries[entry_id]
            if section == "work":
                bullet_cap = budget.work_bullets_per_entry.get(entry_id, 3)
            elif section == "projects":
                bullet_cap = budget.project_bullets
            else:
                bullet_cap = DEFAULT_EDUCATION_BULLET_CAP

            raw_bullets = raw_entry.get("bullets") or []
            if not isinstance(raw_bullets, list):
                raw_bullets = []

            verified_bullets: List[DraftBullet] = []
            seen_fallback_texts: Set[str] = set()

            for raw_bullet in raw_bullets:
                if len(verified_bullets) >= bullet_cap:
                    break
                if not isinstance(raw_bullet, dict):
                    continue

                raw_text = str(raw_bullet.get("text") or "")
                cited_ids = _dedupe_str_ids(raw_bullet.get("fact_ids"))
                raw_bold = raw_bullet.get("bold_spans") or []
                bold_spans = (
                    [str(s) for s in raw_bold if isinstance(s, str)]
                    if isinstance(raw_bold, list)
                    else []
                )
                is_summary = bool(raw_bullet.get("is_summary", False)) if section == "work" else False
                raw_status = raw_bullet.get("claim_status")
                requested_status: Optional[ClaimStatus] = (
                    raw_status
                    if isinstance(raw_status, str) and raw_status in VALID_CLAIM_STATUSES
                    else None
                )
                req_ids = [
                    rid
                    for rid in _dedupe_str_ids(raw_bullet.get("requirement_ids"))
                    if rid in valid_req_ids
                ]

                verification = verify_draft_bullet(
                    raw_text,
                    fact_ids=cited_ids,
                    entry_id=entry_id,
                    snapshot=snapshot,
                    is_summary=is_summary,
                    requested_status=requested_status,
                    bold_spans=bold_spans,
                )

                if verification.accepted:
                    verified_bullets.append(
                        DraftBullet(
                            id=f"bul_{uuid.uuid4().hex[:12]}",
                            text=verification.text,
                            fact_ids=cited_ids,
                            claim_status=verification.claim_status,
                            user_confirmed=False,
                            user_edited=False,
                            is_summary=is_summary,
                            bold_spans=verification.bold_spans,
                            unverified_tools=verification.unverified_tools,
                            warning=verification.warning,
                            requirement_ids=req_ids,
                        )
                    )
                else:
                    fallback_fact = _first_valid_cited_fact(cited_ids, entry_id, facts_by_id)
                    if fallback_fact is None:
                        continue
                    fallback_text = _collapse_sanitized(fallback_fact.value_text)
                    if not fallback_text:
                        continue
                    norm_fallback = fallback_text.casefold()
                    if norm_fallback in seen_fallback_texts:
                        continue
                    seen_fallback_texts.add(norm_fallback)
                    verified_bullets.append(
                        DraftBullet(
                            id=f"bul_{uuid.uuid4().hex[:12]}",
                            text=fallback_text,
                            fact_ids=[fallback_fact.fact_id],
                            claim_status="VERIFIED",
                            user_confirmed=False,
                            user_edited=False,
                            is_summary=False,
                            bold_spans=[],
                            unverified_tools=[],
                            warning=FALLBACK_WARNING,
                            requirement_ids=req_ids,
                        )
                    )

            is_project = vault_entry.kind == "project"
            assembled.append(
                DraftSectionEntry(
                    entry_id=vault_entry.id,
                    kind=vault_entry.kind,
                    title=sanitize_dashes(vault_entry.title),
                    organization=sanitize_dashes(vault_entry.organization),
                    location=sanitize_dashes(vault_entry.location),
                    start_date="" if is_project else sanitize_dashes(vault_entry.start_date),
                    end_date="" if is_project else sanitize_dashes(vault_entry.end_date),
                    is_current=False if is_project else bool(vault_entry.is_current),
                    project_url=vault_entry.project_url,
                    bullets=verified_bullets,
                )
            )

        return assembled

    def _assemble_skills_section(
        self,
        raw_output: Dict[str, Any],
        snapshot: ApprovedVaultSnapshot,
        budget: SectionBudget,
    ) -> List[SkillGroup]:
        raw_groups = raw_output.get("skills", [])
        if not isinstance(raw_groups, list):
            raise ValueError("Drafted skills section must contain a list field 'skills'.")

        valid_fact_ids = {fact.fact_id for fact in snapshot.facts}
        all_fact_texts = [fact.value_text for fact in snapshot.facts]
        groups: List[SkillGroup] = []
        seen_skills_global: Set[str] = set()

        for raw_group in raw_groups:
            if len(groups) >= budget.max_skill_categories:
                break
            if not isinstance(raw_group, dict):
                continue
            category = _collapse_sanitized(str(raw_group.get("category") or ""))
            if not category:
                continue
            raw_skills = raw_group.get("skills") or []
            if not isinstance(raw_skills, list):
                continue

            verified_skills: List[str] = []
            matched_fact_ids: List[str] = []
            seen_fids: Set[str] = set()

            for item in raw_skills:
                if not isinstance(item, str):
                    continue
                clean_skill = _collapse_sanitized(item)
                if not clean_skill:
                    continue
                skill_key = clean_skill.casefold()
                if skill_key in seen_skills_global:
                    continue
                matching_fids = _matching_fact_ids_for_skill(
                    clean_skill, snapshot, all_fact_texts
                )
                if not matching_fids:
                    continue
                seen_skills_global.add(skill_key)
                verified_skills.append(clean_skill)
                for fid in matching_fids:
                    if fid not in seen_fids:
                        seen_fids.add(fid)
                        matched_fact_ids.append(fid)

            if not verified_skills:
                continue

            for fid in _dedupe_str_ids(raw_group.get("fact_ids")):
                if fid in valid_fact_ids and fid not in seen_fids:
                    seen_fids.add(fid)
                    matched_fact_ids.append(fid)

            groups.append(
                SkillGroup(
                    category=category,
                    skills=verified_skills,
                    fact_ids=matched_fact_ids,
                )
            )

        return groups

    # --- Public Service Methods ---

    def create_draft(
        self,
        user_id: str,
        job_posting_id: str,
        template_id: TemplateId = "classic_ats",
    ) -> TailoredDraft:
        uid = require_user_id(user_id)
        posting = self.jobs_repo.get_posting(uid, job_posting_id)
        if posting is None:
            raise LookupError(f"Job posting not found: {job_posting_id}")

        snapshot = self.vault_repo.get_approved_snapshot(uid)
        if len(snapshot.facts) < 1:
            raise ValueError(
                "Approve at least one fact in your Vault before generating a tailored resume."
            )

        coverage = compute_vault_gap_summary(posting.requirements, snapshot)
        return self.tailor_repo.create_draft(
            user_id=uid,
            job_posting_id=job_posting_id,
            vault_hash=snapshot.vault_hash,
            template_id=template_id,
            section_status=default_section_status(),
            requirement_coverage=coverage,
            posting_revision=posting.revision,
        )

    def generate_section(
        self,
        user_id: str,
        draft_id: str,
        section: SectionName,
        ai_engine: AIEngine,
    ) -> TailoredDraft:
        uid = require_user_id(user_id)
        if section not in VALID_SECTION_NAMES:
            raise ValueError(f"Unsupported section: {section}")

        draft = self.tailor_repo.get_draft(uid, draft_id)
        if draft is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")

        posting = self.jobs_repo.get_posting(uid, draft.job_posting_id)
        if posting is None:
            raise LookupError(f"Job posting not found: {draft.job_posting_id}")

        snapshot = self.vault_repo.get_approved_snapshot(uid)
        if len(snapshot.facts) < 1:
            raise ValueError(
                "Approve at least one fact in your Vault before generating a tailored resume."
            )

        budget = compute_section_budget(snapshot)
        payload = self._build_non_pii_section_payload(section, posting, snapshot, budget)

        try:
            raw_output = ai_engine.draft_resume_section(payload)
            if not isinstance(raw_output, dict):
                raise ValueError("AI section drafting response must be a dictionary.")

            updated_sections = draft.sections.model_copy(deep=True)
            if section == "skills":
                updated_sections.skills = self._assemble_skills_section(
                    raw_output, snapshot, budget
                )
            elif section == "work":
                updated_sections.work = self._assemble_entry_section(
                    "work", raw_output, posting, snapshot, budget
                )
            elif section == "projects":
                updated_sections.projects = self._assemble_entry_section(
                    "projects", raw_output, posting, snapshot, budget
                )
            elif section == "education":
                updated_sections.education = self._assemble_entry_section(
                    "education", raw_output, posting, snapshot, budget
                )
        except Exception:
            self.tailor_repo.update_section_status(uid, draft_id, section, "failed")
            raise

        coverage = compute_vault_gap_summary(posting.requirements, snapshot)
        other_complete = any(
            status == "complete"
            for sec_name, status in draft.section_status.items()
            if sec_name != section
        )
        saved = self.tailor_repo.save_draft_sections(
            user_id=uid,
            draft_id=draft_id,
            sections=updated_sections,
            requirement_coverage=coverage,
            section_status={section: "complete"},
            vault_hash=None if other_complete else snapshot.vault_hash,
            posting_revision=None if other_complete else posting.revision,
        )
        if saved is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")
        return saved

    def update_bullet(
        self,
        user_id: str,
        draft_id: str,
        bullet_id: str,
        *,
        text: Optional[str] = None,
        confirm: Optional[bool] = None,
        remove: bool = False,
        save_to_vault: bool = False,
    ) -> TailoredDraft:
        uid = require_user_id(user_id)
        draft = self.tailor_repo.get_draft(uid, draft_id)
        if draft is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")

        sections = draft.sections.model_copy(deep=True)
        located = _locate_bullet(sections, bullet_id)
        if located is None:
            raise LookupError(f"Bullet not found: {bullet_id}")

        _, entry, bullet_idx, bullet = located

        if remove:
            entry.bullets.pop(bullet_idx)
            saved = self.tailor_repo.save_draft_sections(uid, draft_id, sections)
            if saved is None:
                raise LookupError(f"Tailored draft not found: {draft_id}")
            return saved

        snapshot = self.vault_repo.get_approved_snapshot(uid)
        entry_evidence = _build_entry_evidence(entry.entry_id, bullet.fact_ids, snapshot)

        if text is not None:
            cleaned = _collapse_sanitized(text)
            if not cleaned:
                raise ValueError("Bullet text cannot be empty.")
            bullet.text = cleaned
            bullet.user_edited = True
            bullet.bold_spans = [span for span in bullet.bold_spans if span in cleaned]

            if has_unfilled_placeholder(cleaned):
                if confirm is True:
                    raise ValueError(
                        "Cannot confirm a bullet that still contains an unfilled metric placeholder."
                    )
                bullet.user_confirmed = False
                bullet.claim_status = "UNVERIFIED_METRIC"
                bullet.unverified_tools = detect_unverified_technologies(
                    cleaned, entry_evidence
                )
                bullet.warning = (
                    "Replace placeholder metrics with verified numbers before export."
                )
            elif confirm is True:
                bullet.user_confirmed = True
                bullet.claim_status = "VERIFIED"
                bullet.unverified_tools = []
                bullet.warning = None
            else:
                unverified_tools = detect_unverified_technologies(cleaned, entry_evidence)
                if confirm is False:
                    bullet.user_confirmed = False
                    if bullet.fact_ids:
                        verification = verify_draft_bullet(
                            cleaned,
                            fact_ids=bullet.fact_ids,
                            entry_id=entry.entry_id,
                            snapshot=snapshot,
                            is_summary=bullet.is_summary,
                            bold_spans=bullet.bold_spans,
                        )
                        bullet.claim_status = verification.claim_status
                        bullet.unverified_tools = verification.unverified_tools
                        bullet.warning = verification.warning or (
                            " ".join(verification.violations)
                            if verification.violations
                            else None
                        )
                    else:
                        bullet.unverified_tools = unverified_tools
                        bullet.claim_status = (
                            "UNVERIFIED_SKILL" if unverified_tools else "VERIFIED"
                        )
                        bullet.warning = (
                            f"Unverified technologies not evidenced in this entry: {', '.join(unverified_tools)}."
                            if unverified_tools
                            else None
                        )
                elif unverified_tools:
                    bullet.user_confirmed = False
                    bullet.claim_status = "UNVERIFIED_SKILL"
                    bullet.unverified_tools = unverified_tools
                    bullet.warning = (
                        f"Unverified technologies not evidenced in this entry: {', '.join(unverified_tools)}."
                    )
                else:
                    bullet.user_confirmed = True
                    bullet.claim_status = "VERIFIED"
                    bullet.unverified_tools = []
                    bullet.warning = None
        else:
            if confirm is True:
                if has_unfilled_placeholder(bullet.text):
                    raise ValueError(
                        "Cannot confirm a bullet that still contains an unfilled metric placeholder."
                    )
                bullet.user_confirmed = True
                bullet.claim_status = "VERIFIED"
                bullet.unverified_tools = []
                bullet.warning = None
            elif confirm is False:
                bullet.user_confirmed = False
                if bullet.fact_ids:
                    verification = verify_draft_bullet(
                        bullet.text,
                        fact_ids=bullet.fact_ids,
                        entry_id=entry.entry_id,
                        snapshot=snapshot,
                        is_summary=bullet.is_summary,
                        bold_spans=bullet.bold_spans,
                    )
                    bullet.claim_status = verification.claim_status
                    bullet.unverified_tools = verification.unverified_tools
                    bullet.warning = verification.warning or (
                        " ".join(verification.violations)
                        if verification.violations
                        else None
                    )
                else:
                    unverified_tools = detect_unverified_technologies(
                        bullet.text, entry_evidence
                    )
                    bullet.unverified_tools = unverified_tools
                    if has_unfilled_placeholder(bullet.text):
                        bullet.claim_status = "UNVERIFIED_METRIC"
                        bullet.warning = (
                            "Replace placeholder metrics with verified numbers before export."
                        )
                    elif unverified_tools:
                        bullet.claim_status = "UNVERIFIED_SKILL"
                        bullet.warning = (
                            f"Unverified technologies not evidenced in this entry: {', '.join(unverified_tools)}."
                        )
                    else:
                        bullet.claim_status = "VERIFIED"
                        bullet.warning = None

        if save_to_vault and bullet.user_confirmed and not has_unfilled_placeholder(bullet.text):
            try:
                created_fact = self.vault_repo.create_manual_fact(
                    uid,
                    VaultFactCreate(
                        entry_id=entry.entry_id,
                        kind="bullet",
                        value_text=bullet.text,
                    ),
                )
                if created_fact.id not in bullet.fact_ids:
                    bullet.fact_ids.append(created_fact.id)
            except ValueError as exc:
                if "already exists" not in str(exc).lower():
                    raise

        saved = self.tailor_repo.save_draft_sections(uid, draft_id, sections)
        if saved is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")
        return saved

    def regenerate_bullet(
        self,
        user_id: str,
        draft_id: str,
        bullet_id: str,
        *,
        target_keyword: Optional[str] = None,
        instruction: Optional[str] = None,
        ai_engine: AIEngine,
    ) -> TailoredDraft:
        uid = require_user_id(user_id)
        draft = self.tailor_repo.get_draft(uid, draft_id)
        if draft is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")

        sections = draft.sections.model_copy(deep=True)
        located = _locate_bullet(sections, bullet_id)
        if located is None:
            raise LookupError(f"Bullet not found: {bullet_id}")

        section_name, entry, _, bullet = located
        posting = self.jobs_repo.get_posting(uid, draft.job_posting_id)
        if posting is None:
            raise LookupError(f"Job posting not found: {draft.job_posting_id}")

        snapshot = self.vault_repo.get_approved_snapshot(uid)
        facts_by_id = {fact.fact_id: fact for fact in snapshot.facts}

        # Strictly scope facts to this bullet's entry (plus any standalone skill/tool facts already cited)
        allowed_facts: List[ApprovedVaultFact] = []
        seen_fids: Set[str] = set()
        for fact in snapshot.facts:
            if fact.entry_id == entry.entry_id:
                allowed_facts.append(fact)
                seen_fids.add(fact.fact_id)
        for fid in bullet.fact_ids:
            fact = facts_by_id.get(fid)
            if (
                fact is not None
                and fact.entry_id is None
                and fact.kind in {"skill", "tool"}
                and fact.fact_id not in seen_fids
            ):
                allowed_facts.append(fact)
                seen_fids.add(fact.fact_id)

        payload: Dict[str, Any] = {
            "section": section_name,
            "entry": {
                "id": entry.entry_id,
                "kind": entry.kind,
                "title": entry.title,
            },
            "current_bullet": {
                "text": bullet.text,
                "fact_ids": list(bullet.fact_ids),
                "is_summary": bullet.is_summary,
            },
            "facts": [
                {
                    "fact_id": fact.fact_id,
                    "kind": fact.kind,
                    "value_text": fact.value_text,
                }
                for fact in allowed_facts
            ],
            "target_keyword": _collapse_sanitized(target_keyword or ""),
            "instruction": _collapse_sanitized(instruction or ""),
            "requirements": [
                {
                    "id": req.id,
                    "category": req.category,
                    "interpretation": req.interpretation,
                    "skills": list(req.skills),
                }
                for req in posting.requirements
            ],
        }

        rewritten = ai_engine.rewrite_single_bullet(payload)
        if not isinstance(rewritten, dict):
            raise ValueError("Bullet rewrite response must be a dictionary.")

        new_text = str(rewritten.get("text") or "")
        new_fact_ids = _dedupe_str_ids(rewritten.get("fact_ids"))
        raw_bold = rewritten.get("bold_spans") or []
        new_bold_spans = (
            [str(s) for s in raw_bold if isinstance(s, str)]
            if isinstance(raw_bold, list)
            else []
        )
        raw_status = rewritten.get("claim_status")
        requested_status: Optional[ClaimStatus] = (
            raw_status
            if isinstance(raw_status, str) and raw_status in VALID_CLAIM_STATUSES
            else None
        )

        verification = verify_draft_bullet(
            new_text,
            fact_ids=new_fact_ids,
            entry_id=entry.entry_id,
            snapshot=snapshot,
            is_summary=bullet.is_summary,
            requested_status=requested_status,
            bold_spans=new_bold_spans,
        )

        if verification.accepted:
            bullet.text = verification.text
            bullet.fact_ids = new_fact_ids
            bullet.claim_status = verification.claim_status
            bullet.bold_spans = verification.bold_spans
            bullet.unverified_tools = verification.unverified_tools
            bullet.warning = verification.warning
            bullet.user_confirmed = False
            bullet.user_edited = False
        else:
            fallback_fact = _first_valid_cited_fact(
                new_fact_ids, entry.entry_id, facts_by_id
            ) or _first_valid_cited_fact(bullet.fact_ids, entry.entry_id, facts_by_id)
            if fallback_fact is not None:
                fallback_text = _collapse_sanitized(fallback_fact.value_text)
                if fallback_text:
                    bullet.text = fallback_text
                    bullet.fact_ids = [fallback_fact.fact_id]
            bullet.claim_status = "VERIFIED"
            bullet.bold_spans = []
            bullet.unverified_tools = []
            bullet.warning = FALLBACK_WARNING
            bullet.user_confirmed = False
            bullet.user_edited = False

        saved = self.tailor_repo.save_draft_sections(uid, draft_id, sections)
        if saved is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")
        return saved

    def switch_template(
        self,
        user_id: str,
        draft_id: str,
        template_id: TemplateId,
    ) -> TailoredDraft:
        uid = require_user_id(user_id)
        updated = self.tailor_repo.update_template(uid, draft_id, template_id)
        if updated is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")
        return updated

    def get_draft_detail(self, user_id: str, draft_id: str) -> Dict[str, Any]:
        uid = require_user_id(user_id)
        draft = self.tailor_repo.get_draft(uid, draft_id)
        if draft is None:
            raise LookupError(f"Tailored draft not found: {draft_id}")

        current_snapshot = self.vault_repo.get_approved_snapshot(uid)
        current_posting = self.jobs_repo.get_posting(uid, draft.job_posting_id)

        vault_changed = current_snapshot.vault_hash != draft.vault_hash
        posting_changed = (
            current_posting is None
            or current_posting.revision != draft.posting_revision
        )

        return {
            "draft": draft,
            "vault_changed": vault_changed,
            "posting_changed": posting_changed,
            "is_stale_vault": vault_changed,
            "is_stale_job": posting_changed,
            "export_readiness": check_export_readiness(draft),
        }
