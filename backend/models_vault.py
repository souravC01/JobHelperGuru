from typing import List, Literal, Optional

from pydantic import BaseModel, Field, ValidationInfo, field_validator

EntryKind = Literal["work", "internship", "project", "education", "certification"]
FactKind = Literal["bullet", "skill", "metric", "tool", "coursework"]
FactStatus = Literal["pending", "approved", "conflicted", "excluded"]
SourceImportStatus = Literal["pending", "in_progress", "imported", "failed"]


class VaultSource(BaseModel):
    id: str
    user_id: str
    name: str
    attachment_id: Optional[str] = None
    raw_text: str = ""
    extraction_warnings: List[str] = Field(default_factory=list)
    import_status: SourceImportStatus = "pending"
    completed_batches: int = 0
    total_batches: int = 0
    created_at: str
    updated_at: str


class VaultContactProfile(BaseModel):
    full_name: str = ""
    phone: str = ""
    email: str = ""
    location: str = ""
    work_authorization: str = ""
    linkedin_url: str = ""
    github_url: str = ""
    portfolio_url: str = ""
    updated_at: Optional[str] = None


class VaultEntryCreate(BaseModel):
    kind: EntryKind
    title: str
    organization: str = ""
    location: str = ""
    start_date: str = ""
    end_date: str = ""
    is_current: bool = False
    project_url: str = ""
    sort_order: int = 0


class VaultEntryUpdate(BaseModel):
    kind: Optional[EntryKind] = None
    title: Optional[str] = None
    organization: Optional[str] = None
    location: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    is_current: Optional[bool] = None
    project_url: Optional[str] = None
    sort_order: Optional[int] = None

    @field_validator(
        "kind",
        "title",
        "organization",
        "location",
        "start_date",
        "end_date",
        "is_current",
        "project_url",
        "sort_order",
        mode="before",
    )
    @classmethod
    def reject_null_fields(cls, value: object, info: ValidationInfo) -> object:
        if value is None:
            raise ValueError(f"{info.field_name} cannot be null")
        return value


class VaultEntry(BaseModel):
    id: str
    kind: EntryKind
    title: str
    organization: str = ""
    location: str = ""
    start_date: str = ""
    end_date: str = ""
    is_current: bool = False
    project_url: str = ""
    sort_order: int = 0
    created_at: str
    updated_at: str


class VaultFactSource(BaseModel):
    id: str
    source_kind: Literal["resume", "manual"]
    vault_source_id: Optional[str] = None
    quote_text: str
    block_index: Optional[int] = None


class VaultFactAlternative(BaseModel):
    id: str
    value_text: str
    sources: List[VaultFactSource] = Field(default_factory=list)
    created_at: str


class VaultFact(BaseModel):
    id: str
    entry_id: Optional[str] = None
    kind: FactKind
    dedup_key: str
    status: FactStatus
    chosen_alternative_id: Optional[str] = None
    exclusion_note: Optional[str] = None
    alternatives: List[VaultFactAlternative] = Field(default_factory=list)
    created_at: str
    updated_at: str


class VaultFactCreate(BaseModel):
    entry_id: Optional[str] = None
    kind: FactKind
    value_text: str
    quote_text: Optional[str] = None


class VaultFactUpdate(BaseModel):
    value_text: str
    quote_text: Optional[str] = None


class VaultDecisionRequest(BaseModel):
    action: Literal["approve", "resolve", "exclude", "restore"]
    alternative_id: Optional[str] = None
    exclusion_note: Optional[str] = None


class EntityMergeSuggestion(BaseModel):
    source_entry_id: str
    target_entry_id: str
    reason: str
    similarity: float


class VaultEntryWithFacts(BaseModel):
    entry: VaultEntry
    facts: List[VaultFact] = Field(default_factory=list)


class VaultView(BaseModel):
    contact_profile: VaultContactProfile
    sources: List[VaultSource] = Field(default_factory=list)
    entries: List[VaultEntryWithFacts] = Field(default_factory=list)
    standalone_facts: List[VaultFact] = Field(default_factory=list)
    merge_suggestions: List[EntityMergeSuggestion] = Field(default_factory=list)
    pending_count: int = 0
    conflicted_count: int = 0
    approved_count: int = 0
    vault_hash: str


class ApprovedVaultFact(BaseModel):
    fact_id: str
    entry_id: Optional[str] = None
    kind: FactKind
    value_text: str
    sources: List[VaultFactSource] = Field(default_factory=list)


class ApprovedVaultSnapshot(BaseModel):
    contact_profile: VaultContactProfile
    entries: List[VaultEntry] = Field(default_factory=list)
    facts: List[ApprovedVaultFact] = Field(default_factory=list)
    vault_hash: str
