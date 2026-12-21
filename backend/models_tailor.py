from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

TemplateId = Literal[
    "classic_ats",
    "modern_minimal",
    "compact_1page",
    "executive_serif",
    "tech_structured",
]
ClaimStatus = Literal[
    "VERIFIED",
    "VERIFIED_DERIVED_METRIC",
    "UNVERIFIED_SKILL",
    "UNVERIFIED_METRIC",
]
SectionName = Literal["skills", "work", "projects", "education"]
SectionRunStatus = Literal["pending", "complete", "failed"]
RequirementCategory = Literal["required", "responsibility", "preferred"]
GapStatus = Literal["supported", "partial", "gap"]


def default_section_status() -> Dict[SectionName, SectionRunStatus]:
    return {
        "skills": "pending",
        "work": "pending",
        "projects": "pending",
        "education": "pending",
    }


class PostingRequirement(BaseModel):
    id: str
    category: RequirementCategory
    interpretation: str
    source_passage_ids: List[str] = Field(default_factory=list)
    original_text: str = ""
    skills: List[str] = Field(default_factory=list)


class VaultGapItem(BaseModel):
    requirement_id: str
    category: RequirementCategory
    interpretation: str
    status: GapStatus
    matched_fact_ids: List[str] = Field(default_factory=list)
    matched_skills: List[str] = Field(default_factory=list)
    missing_skills: List[str] = Field(default_factory=list)


class JobPosting(BaseModel):
    id: str
    user_id: str
    source_url: str = ""
    canonical_url: Optional[str] = None
    title: str = ""
    company: str = ""
    location: str = ""
    work_mode: str = ""
    salary_range: str = ""
    raw_text: str
    posting_hash: str
    requirements: List[PostingRequirement] = Field(default_factory=list)
    revision: int = 1
    created_at: str
    updated_at: str


class DraftBullet(BaseModel):
    id: str
    text: str
    fact_ids: List[str] = Field(default_factory=list)
    claim_status: ClaimStatus = "VERIFIED"
    user_confirmed: bool = False
    user_edited: bool = False
    is_summary: bool = False
    bold_spans: List[str] = Field(default_factory=list)
    unverified_tools: List[str] = Field(default_factory=list)
    warning: Optional[str] = None
    requirement_ids: List[str] = Field(default_factory=list)


class DraftSectionEntry(BaseModel):
    entry_id: str
    kind: str
    title: str
    organization: str = ""
    location: str = ""
    start_date: str = ""
    end_date: str = ""
    is_current: bool = False
    project_url: str = ""
    bullets: List[DraftBullet] = Field(default_factory=list)


class SkillGroup(BaseModel):
    category: str
    skills: List[str] = Field(default_factory=list)
    fact_ids: List[str] = Field(default_factory=list)


class DraftSections(BaseModel):
    skills: List[SkillGroup] = Field(default_factory=list)
    work: List[DraftSectionEntry] = Field(default_factory=list)
    projects: List[DraftSectionEntry] = Field(default_factory=list)
    education: List[DraftSectionEntry] = Field(default_factory=list)
    section_vault_hashes: Dict[str, str] = Field(default_factory=dict)
    section_posting_revisions: Dict[str, int] = Field(default_factory=dict)


class ExportReadiness(BaseModel):
    ready: bool
    blocking_bullet_ids: List[str] = Field(default_factory=list)
    reasons: List[str] = Field(default_factory=list)


class TailoredDraft(BaseModel):
    id: str
    user_id: str
    job_posting_id: str
    template_id: TemplateId = "classic_ats"
    sections: DraftSections = Field(default_factory=DraftSections)
    section_status: Dict[SectionName, SectionRunStatus] = Field(
        default_factory=default_section_status
    )
    requirement_coverage: List[VaultGapItem] = Field(default_factory=list)
    vault_hash: str
    posting_revision: int = 1
    draft_revision: int = 1
    created_at: str
    updated_at: str


class TailoredExport(BaseModel):
    id: str
    user_id: str
    draft_id: str
    draft_revision: int
    template_id: TemplateId
    docx_attachment_id: Optional[str] = None
    pdf_attachment_id: Optional[str] = None
    page_count: int = 1
    fill_ratio: float = 0.0
    created_at: str


class ApplicationAnswer(BaseModel):
    id: str
    user_id: str
    draft_id: str
    job_posting_id: str
    question: str
    constraints: Dict[str, Any] = Field(default_factory=dict)
    answer_text: str = ""
    citations: List[str] = Field(default_factory=list)
    needs_user_input: bool = False
    clarifying_question: str = ""
    draft_revision: int = 1
    is_stale: bool = False
    created_at: str
    updated_at: str


class CoverLetterDraftV3(BaseModel):
    draft_id: str
    draft_revision: int
    subject_line: str
    paragraphs: List[str]
    linkedin_note: str
    signature_name: str = ""
    citations: List[str] = Field(default_factory=list)
    unverified_tools: List[str] = Field(default_factory=list)
