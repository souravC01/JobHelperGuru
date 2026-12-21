import hashlib
import json
import re
import uuid
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Sequence, Tuple

from backend.db.engine import DatabaseEngine
from backend.models_vault import (
    ApprovedVaultFact,
    ApprovedVaultSnapshot,
    EntityMergeSuggestion,
    FactKind,
    SourceImportStatus,
    VaultContactProfile,
    VaultDecisionRequest,
    VaultEntry,
    VaultEntryCreate,
    VaultEntryUpdate,
    VaultEntryWithFacts,
    VaultFact,
    VaultFactAlternative,
    VaultFactCreate,
    VaultFactSource,
    VaultFactUpdate,
    VaultSource,
    VaultView,
)
from backend.repositories.base import require_user_id, row_get, utc_now_iso

VALID_ENTRY_KINDS = frozenset({"work", "internship", "project", "education", "certification"})
VALID_FACT_KINDS = frozenset({"bullet", "skill", "metric", "tool", "coursework"})
MASKED_FACT_KINDS = frozenset({"bullet", "metric"})
VALID_IMPORT_STATUSES = frozenset({"pending", "in_progress", "imported", "failed"})

UPDATABLE_ENTRY_COLUMNS = frozenset({
    "kind",
    "title",
    "organization",
    "location",
    "start_date",
    "end_date",
    "is_current",
    "project_url",
    "sort_order",
})

COMPATIBLE_ENTRY_GROUPS = {
    "work": "experience",
    "internship": "experience",
    "project": "project",
    "education": "education",
    "certification": "certification",
}

ORG_STOPWORDS = frozenset({
    "the",
    "of",
    "at",
    "and",
    "in",
    "for",
    "a",
    "an",
    "inc",
    "incorporated",
    "corp",
    "corporation",
    "llc",
    "ltd",
    "limited",
    "co",
    "company",
    "technologies",
    "technology",
    "tech",
    "systems",
    "group",
    "holdings",
    "labs",
    "university",
    "college",
    "institute",
    "school",
})

_NUMBER_MASK_RE = re.compile(r"(?<!\w)\d+(?:[.,]\d+)*(?:%)?")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]")


def normalize_text(text: str) -> str:
    """Casefold and collapse whitespace for deterministic comparisons."""
    return " ".join((text or "").casefold().split())


def compute_dedup_key(kind: str, entry_id: Optional[str], value_text: str) -> str:
    """Compute a stable deduplication key for a vault fact.

    Bullets and metrics mask standalone numbers so identical claims with
    conflicting metrics collide on the same vault_facts row.
    """
    if kind not in VALID_FACT_KINDS:
        raise ValueError(f"Unsupported fact kind: {kind}")
    prefix = f"{kind}:{entry_id or 'standalone'}:"
    normalized = normalize_text(value_text)
    if kind in MASKED_FACT_KINDS:
        return f"{prefix}{_NUMBER_MASK_RE.sub('#', normalized)}"
    return f"{prefix}{normalized}"


def _clean_entity_text(text: str) -> str:
    return " ".join(_NON_ALNUM_RE.sub(" ", normalize_text(text)).split())


def _parse_str_list(raw: Any) -> List[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    except Exception:
        pass
    return []


def _row_to_source(row: Any) -> VaultSource:
    return VaultSource(
        id=row_get(row, "id"),
        user_id=row_get(row, "user_id"),
        name=row_get(row, "name"),
        attachment_id=row_get(row, "attachment_id"),
        raw_text=row_get(row, "raw_text", "") or "",
        extraction_warnings=_parse_str_list(row_get(row, "extraction_warnings_json")),
        import_status=row_get(row, "import_status", "pending"),
        completed_batches=int(row_get(row, "completed_batches", 0) or 0),
        total_batches=int(row_get(row, "total_batches", 0) or 0),
        created_at=row_get(row, "created_at"),
        updated_at=row_get(row, "updated_at"),
    )


def _row_to_contact(row: Any) -> VaultContactProfile:
    return VaultContactProfile(
        full_name=row_get(row, "full_name", "") or "",
        phone=row_get(row, "phone", "") or "",
        email=row_get(row, "email", "") or "",
        location=row_get(row, "location", "") or "",
        work_authorization=row_get(row, "work_authorization", "") or "",
        linkedin_url=row_get(row, "linkedin_url", "") or "",
        github_url=row_get(row, "github_url", "") or "",
        portfolio_url=row_get(row, "portfolio_url", "") or "",
        updated_at=row_get(row, "updated_at"),
    )


def _row_to_entry(row: Any) -> VaultEntry:
    return VaultEntry(
        id=row_get(row, "id"),
        kind=row_get(row, "kind"),
        title=row_get(row, "title"),
        organization=row_get(row, "organization", "") or "",
        location=row_get(row, "location", "") or "",
        start_date=row_get(row, "start_date", "") or "",
        end_date=row_get(row, "end_date", "") or "",
        is_current=bool(row_get(row, "is_current", False)),
        project_url=row_get(row, "project_url", "") or "",
        sort_order=int(row_get(row, "sort_order", 0) or 0),
        created_at=row_get(row, "created_at"),
        updated_at=row_get(row, "updated_at"),
    )


def _row_to_fact_source(row: Any) -> VaultFactSource:
    raw_block_index = row_get(row, "block_index")
    return VaultFactSource(
        id=row_get(row, "id"),
        source_kind=row_get(row, "source_kind"),
        vault_source_id=row_get(row, "vault_source_id"),
        quote_text=row_get(row, "quote_text", "") or "",
        block_index=int(raw_block_index) if raw_block_index is not None else None,
    )


def _compute_vault_hash(
    approved_entries: Sequence[VaultEntry],
    approved_facts: Sequence[ApprovedVaultFact],
) -> str:
    payload = {
        "entries": [
            {
                "id": entry.id,
                "kind": entry.kind,
                "title": entry.title,
                "organization": entry.organization,
                "start_date": entry.start_date,
                "end_date": entry.end_date,
                "project_url": entry.project_url,
            }
            for entry in sorted(approved_entries, key=lambda item: item.id)
        ],
        "facts": [
            {
                "fact_id": fact.fact_id,
                "entry_id": fact.entry_id,
                "kind": fact.kind,
                "value_text": fact.value_text,
            }
            for fact in sorted(approved_facts, key=lambda item: item.fact_id)
        ],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extract_approved_state(
    entries: Sequence[VaultEntry],
    facts: Sequence[VaultFact],
) -> Tuple[List[VaultEntry], List[ApprovedVaultFact], str]:
    approved_facts: List[ApprovedVaultFact] = []
    approved_entry_ids = set()

    for fact in facts:
        if fact.status != "approved" or not fact.chosen_alternative_id:
            continue
        chosen_alt = next(
            (alt for alt in fact.alternatives if alt.id == fact.chosen_alternative_id),
            None,
        )
        if chosen_alt is None:
            continue
        approved_facts.append(
            ApprovedVaultFact(
                fact_id=fact.id,
                entry_id=fact.entry_id,
                kind=fact.kind,
                value_text=chosen_alt.value_text,
                sources=list(chosen_alt.sources),
            )
        )
        if fact.entry_id:
            approved_entry_ids.add(fact.entry_id)

    approved_facts.sort(key=lambda item: item.fact_id)
    approved_entries = [entry for entry in entries if entry.id in approved_entry_ids]
    vault_hash = _compute_vault_hash(approved_entries, approved_facts)
    return approved_entries, approved_facts, vault_hash


def _compare_pair_for_merge(
    target: VaultEntry,
    source: VaultEntry,
) -> Optional[EntityMergeSuggestion]:
    group = COMPATIBLE_ENTRY_GROUPS.get(target.kind)
    if not group or COMPATIBLE_ENTRY_GROUPS.get(source.kind) != group:
        return None

    if group in {"experience", "education"}:
        org_a = _clean_entity_text(target.organization)
        org_b = _clean_entity_text(source.organization)
        if not org_a or not org_b:
            return None
        if org_a == org_b:
            return EntityMergeSuggestion(
                source_entry_id=source.id,
                target_entry_id=target.id,
                reason=f"Matching organization '{target.organization}' and '{source.organization}'",
                similarity=1.0,
            )

        ratio = SequenceMatcher(None, org_a, org_b).ratio()
        core_a = [token for token in org_a.split() if token not in ORG_STOPWORDS]
        core_b = [token for token in org_b.split() if token not in ORG_STOPWORDS]
        core_str_a = " ".join(core_a)
        core_str_b = " ".join(core_b)

        if core_str_a and core_str_a == core_str_b:
            return EntityMergeSuggestion(
                source_entry_id=source.id,
                target_entry_id=target.id,
                reason=f"Matching organization '{target.organization}' and '{source.organization}'",
                similarity=round(max(ratio, 0.92), 4),
            )
        if ratio >= 0.72:
            return EntityMergeSuggestion(
                source_entry_id=source.id,
                target_entry_id=target.id,
                reason=f"Similar organization '{target.organization}' and '{source.organization}'",
                similarity=round(ratio, 4),
            )
        if core_a and core_b:
            set_a, set_b = set(core_a), set(core_b)
            min_tokens = set_a if len(set_a) <= len(set_b) else set_b
            max_tokens = set_b if len(set_a) <= len(set_b) else set_a
            prefix_match = (
                core_str_a.startswith(core_str_b + " ")
                or core_str_b.startswith(core_str_a + " ")
            ) and min(len(core_str_a), len(core_str_b)) >= 3
            strong_subset = min_tokens.issubset(max_tokens) and all(
                len(token) >= 3 for token in min_tokens
            )
            shared_strong = {token for token in (set_a & set_b) if len(token) >= 4}
            if prefix_match or strong_subset:
                return EntityMergeSuggestion(
                    source_entry_id=source.id,
                    target_entry_id=target.id,
                    reason=(
                        f"Overlapping organization '{target.organization}' and '{source.organization}'"
                    ),
                    similarity=round(max(ratio, 0.80), 4),
                )
            if shared_strong:
                return EntityMergeSuggestion(
                    source_entry_id=source.id,
                    target_entry_id=target.id,
                    reason=(
                        f"Shared organization token between '{target.organization}' "
                        f"and '{source.organization}'"
                    ),
                    similarity=round(max(ratio, 0.75), 4),
                )
        return None

    if group == "project":
        title_a = _clean_entity_text(target.title)
        title_b = _clean_entity_text(source.title)
        if not title_a or not title_b:
            return None
        ratio = SequenceMatcher(None, title_a, title_b).ratio()
        if ratio >= 0.72:
            return EntityMergeSuggestion(
                source_entry_id=source.id,
                target_entry_id=target.id,
                reason=f"Similar project title '{target.title}' and '{source.title}'",
                similarity=round(ratio, 4),
            )
    return None


def _compute_merge_suggestions(entries: Sequence[VaultEntry]) -> List[EntityMergeSuggestion]:
    suggestions: List[EntityMergeSuggestion] = []
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            suggestion = _compare_pair_for_merge(entries[i], entries[j])
            if suggestion is not None:
                suggestions.append(suggestion)
    suggestions.sort(
        key=lambda item: (-item.similarity, item.target_entry_id, item.source_entry_id)
    )
    return suggestions


class VaultRepository:
    """Multi-tenant repository for the Candidate Fact Vault.

    Every public method fails closed when user_id is missing or blank,
    and scopes every SQL query by user_id.
    """

    def __init__(self, engine: DatabaseEngine):
        self.engine = engine

    # --- Internal Cursor Helpers ---
    def _entry_exists(self, cursor: Any, user_id: str, entry_id: str) -> bool:
        cursor.execute(
            self.engine.format_sql(
                "SELECT id FROM vault_entries WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (entry_id, user_id),
        )
        return cursor.fetchone() is not None

    def _source_exists(self, cursor: Any, user_id: str, source_id: str) -> bool:
        cursor.execute(
            self.engine.format_sql(
                "SELECT id FROM vault_sources WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (source_id, user_id),
        )
        return cursor.fetchone() is not None

    def _attachment_exists(self, cursor: Any, user_id: str, attachment_id: str) -> bool:
        cursor.execute(
            self.engine.format_sql(
                "SELECT id FROM attachments WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (attachment_id, user_id),
        )
        return cursor.fetchone() is not None

    def _lock_user_for_update(self, cursor: Any, user_id: str) -> None:
        if self.engine.is_postgres:
            cursor.execute(
                "SELECT id FROM users WHERE id = %s FOR UPDATE",
                (user_id,),
            )

    def _get_entry_in_cursor(
        self, cursor: Any, user_id: str, entry_id: str
    ) -> Optional[VaultEntry]:
        cursor.execute(
            self.engine.format_sql(
                "SELECT * FROM vault_entries WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (entry_id, user_id),
        )
        row = cursor.fetchone()
        return _row_to_entry(row) if row else None

    def _get_source_in_cursor(
        self, cursor: Any, user_id: str, source_id: str
    ) -> Optional[VaultSource]:
        cursor.execute(
            self.engine.format_sql(
                "SELECT * FROM vault_sources WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (source_id, user_id),
        )
        row = cursor.fetchone()
        return _row_to_source(row) if row else None

    def _hydrate_facts(self, cursor: Any, fact_rows: Sequence[Any]) -> List[VaultFact]:
        if not fact_rows:
            return []

        fact_ids = [row_get(row, "id") for row in fact_rows]
        fact_placeholders = ", ".join("?" for _ in fact_ids)
        cursor.execute(
            self.engine.format_sql(
                f"SELECT * FROM vault_fact_alternatives WHERE fact_id IN ({fact_placeholders}) "
                "ORDER BY created_at ASC, id ASC"
            ),
            tuple(fact_ids),
        )
        alt_rows = cursor.fetchall()

        sources_by_alt: Dict[str, List[VaultFactSource]] = {}
        if alt_rows:
            alt_ids = [row_get(row, "id") for row in alt_rows]
            alt_placeholders = ", ".join("?" for _ in alt_ids)
            cursor.execute(
                self.engine.format_sql(
                    f"SELECT * FROM vault_fact_sources WHERE alternative_id IN ({alt_placeholders}) "
                    "ORDER BY id ASC"
                ),
                tuple(alt_ids),
            )
            for src_row in cursor.fetchall():
                alt_id = row_get(src_row, "alternative_id")
                sources_by_alt.setdefault(alt_id, []).append(_row_to_fact_source(src_row))

        alts_by_fact: Dict[str, List[VaultFactAlternative]] = {}
        for alt_row in alt_rows:
            alt_id = row_get(alt_row, "id")
            fact_id = row_get(alt_row, "fact_id")
            alts_by_fact.setdefault(fact_id, []).append(
                VaultFactAlternative(
                    id=alt_id,
                    value_text=row_get(alt_row, "value_text", ""),
                    sources=sources_by_alt.get(alt_id, []),
                    created_at=row_get(alt_row, "created_at"),
                )
            )

        facts: List[VaultFact] = []
        for row in fact_rows:
            fact_id = row_get(row, "id")
            facts.append(
                VaultFact(
                    id=fact_id,
                    entry_id=row_get(row, "entry_id"),
                    kind=row_get(row, "kind"),
                    dedup_key=row_get(row, "dedup_key"),
                    status=row_get(row, "status"),
                    chosen_alternative_id=row_get(row, "chosen_alternative_id"),
                    exclusion_note=row_get(row, "exclusion_note"),
                    alternatives=alts_by_fact.get(fact_id, []),
                    created_at=row_get(row, "created_at"),
                    updated_at=row_get(row, "updated_at"),
                )
            )
        return facts

    def _load_fact_in_cursor(
        self, cursor: Any, user_id: str, fact_id: str
    ) -> Optional[VaultFact]:
        cursor.execute(
            self.engine.format_sql(
                "SELECT * FROM vault_facts WHERE id = ? AND user_id = ? LIMIT 1"
            ),
            (fact_id, user_id),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return self._hydrate_facts(cursor, [row])[0]

    def _load_all_facts_in_cursor(self, cursor: Any, user_id: str) -> List[VaultFact]:
        cursor.execute(
            self.engine.format_sql(
                "SELECT * FROM vault_facts WHERE user_id = ? ORDER BY created_at ASC, id ASC"
            ),
            (user_id,),
        )
        return self._hydrate_facts(cursor, cursor.fetchall())

    def _insert_fact_source_if_missing(
        self,
        cursor: Any,
        alternative_id: str,
        source_kind: str,
        vault_source_id: Optional[str],
        quote_text: str,
        block_index: Optional[int],
    ) -> bool:
        clauses = ["alternative_id = ?", "source_kind = ?", "quote_text = ?"]
        params: List[Any] = [alternative_id, source_kind, quote_text]
        if vault_source_id is None:
            clauses.append("vault_source_id IS NULL")
        else:
            clauses.append("vault_source_id = ?")
            params.append(vault_source_id)
        if block_index is None:
            clauses.append("block_index IS NULL")
        else:
            clauses.append("block_index = ?")
            params.append(block_index)

        where_sql = " AND ".join(clauses)
        cursor.execute(
            self.engine.format_sql(
                f"SELECT id FROM vault_fact_sources WHERE {where_sql} LIMIT 1"
            ),
            tuple(params),
        )
        if cursor.fetchone() is not None:
            return False

        cursor.execute(
            self.engine.format_sql(
                "INSERT INTO vault_fact_sources "
                "(id, alternative_id, source_kind, vault_source_id, quote_text, block_index) "
                "VALUES (?, ?, ?, ?, ?, ?)"
            ),
            (
                str(uuid.uuid4()),
                alternative_id,
                source_kind,
                vault_source_id,
                quote_text,
                block_index,
            ),
        )
        return True

    def _list_entries_in_cursor(self, cursor: Any, user_id: str) -> List[VaultEntry]:
        cursor.execute(
            self.engine.format_sql(
                "SELECT * FROM vault_entries WHERE user_id = ? "
                "ORDER BY sort_order ASC, created_at ASC, id ASC"
            ),
            (user_id,),
        )
        return [_row_to_entry(row) for row in cursor.fetchall()]

    # --- Sources ---
    def create_source(
        self,
        user_id: str,
        name: str,
        attachment_id: Optional[str] = None,
        raw_text: str = "",
        extraction_warnings: Optional[List[str]] = None,
        import_status: SourceImportStatus = "pending",
        completed_batches: int = 0,
        total_batches: int = 0,
    ) -> VaultSource:
        uid = require_user_id(user_id)
        if import_status not in VALID_IMPORT_STATUSES:
            raise ValueError(f"Unsupported import status: {import_status}")
        now = utc_now_iso()
        source_id = str(uuid.uuid4())
        warnings = list(extraction_warnings or [])
        with self.engine.cursor() as cursor:
            if attachment_id is not None and not self._attachment_exists(
                cursor, uid, attachment_id
            ):
                raise ValueError("Attachment not found for user.")
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO vault_sources ("
                    "id, user_id, name, attachment_id, raw_text, extraction_warnings_json, "
                    "import_status, completed_batches, total_batches, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    source_id,
                    uid,
                    name,
                    attachment_id,
                    raw_text or "",
                    json.dumps(warnings),
                    import_status,
                    int(completed_batches),
                    int(total_batches),
                    now,
                    now,
                ),
            )
        return VaultSource(
            id=source_id,
            user_id=uid,
            name=name,
            attachment_id=attachment_id,
            raw_text=raw_text or "",
            extraction_warnings=warnings,
            import_status=import_status,
            completed_batches=int(completed_batches),
            total_batches=int(total_batches),
            created_at=now,
            updated_at=now,
        )

    def get_source(self, user_id: str, source_id: str) -> Optional[VaultSource]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            return self._get_source_in_cursor(cursor, uid, source_id)

    def list_sources(self, user_id: str) -> List[VaultSource]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM vault_sources WHERE user_id = ? "
                    "ORDER BY created_at DESC, id ASC"
                ),
                (uid,),
            )
            return [_row_to_source(row) for row in cursor.fetchall()]

    def update_source_progress(
        self,
        user_id: str,
        source_id: str,
        import_status: Optional[SourceImportStatus] = None,
        completed_batches: Optional[int] = None,
        total_batches: Optional[int] = None,
        extraction_warnings: Optional[List[str]] = None,
        raw_text: Optional[str] = None,
    ) -> Optional[VaultSource]:
        uid = require_user_id(user_id)
        if import_status is not None and import_status not in VALID_IMPORT_STATUSES:
            raise ValueError(f"Unsupported import status: {import_status}")

        assignments: List[str] = []
        values: List[Any] = []
        if import_status is not None:
            assignments.append("import_status = ?")
            values.append(import_status)
        if completed_batches is not None:
            assignments.append("completed_batches = ?")
            values.append(int(completed_batches))
        if total_batches is not None:
            assignments.append("total_batches = ?")
            values.append(int(total_batches))
        if extraction_warnings is not None:
            assignments.append("extraction_warnings_json = ?")
            values.append(json.dumps(list(extraction_warnings)))
        if raw_text is not None:
            assignments.append("raw_text = ?")
            values.append(raw_text)

        with self.engine.immediate_cursor() as cursor:
            existing = self._get_source_in_cursor(cursor, uid, source_id)
            if not existing:
                return None
            if not assignments:
                return existing
            assignments.append("updated_at = ?")
            values.append(utc_now_iso())
            values.extend([source_id, uid])
            cursor.execute(
                self.engine.format_sql(
                    f"UPDATE vault_sources SET {', '.join(assignments)} "
                    "WHERE id = ? AND user_id = ?"
                ),
                tuple(values),
            )
            return self._get_source_in_cursor(cursor, uid, source_id)

    def delete_source(self, user_id: str, source_id: str) -> bool:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM vault_sources WHERE id = ? AND user_id = ?"
                ),
                (source_id, uid),
            )
            return cursor.rowcount > 0

    # --- Contact Profile ---
    def get_contact_profile(self, user_id: str) -> VaultContactProfile:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM vault_contact_profile WHERE user_id = ? LIMIT 1"
                ),
                (uid,),
            )
            row = cursor.fetchone()
            return _row_to_contact(row) if row else VaultContactProfile()

    def upsert_contact_profile(
        self,
        user_id: str,
        profile: VaultContactProfile,
    ) -> VaultContactProfile:
        uid = require_user_id(user_id)
        now = utc_now_iso()
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO vault_contact_profile ("
                    "user_id, full_name, phone, email, location, work_authorization, "
                    "linkedin_url, github_url, portfolio_url, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "full_name = excluded.full_name, "
                    "phone = excluded.phone, "
                    "email = excluded.email, "
                    "location = excluded.location, "
                    "work_authorization = excluded.work_authorization, "
                    "linkedin_url = excluded.linkedin_url, "
                    "github_url = excluded.github_url, "
                    "portfolio_url = excluded.portfolio_url, "
                    "updated_at = excluded.updated_at"
                ),
                (
                    uid,
                    profile.full_name or "",
                    profile.phone or "",
                    profile.email or "",
                    profile.location or "",
                    profile.work_authorization or "",
                    profile.linkedin_url or "",
                    profile.github_url or "",
                    profile.portfolio_url or "",
                    now,
                ),
            )
        return VaultContactProfile(
            full_name=profile.full_name or "",
            phone=profile.phone or "",
            email=profile.email or "",
            location=profile.location or "",
            work_authorization=profile.work_authorization or "",
            linkedin_url=profile.linkedin_url or "",
            github_url=profile.github_url or "",
            portfolio_url=profile.portfolio_url or "",
            updated_at=now,
        )

    # --- Entries ---
    def create_entry(self, user_id: str, entry: VaultEntryCreate) -> VaultEntry:
        uid = require_user_id(user_id)
        if entry.kind not in VALID_ENTRY_KINDS:
            raise ValueError(f"Unsupported entry kind: {entry.kind}")
        now = utc_now_iso()
        entry_id = str(uuid.uuid4())
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO vault_entries ("
                    "id, user_id, kind, title, organization, location, "
                    "start_date, end_date, is_current, project_url, sort_order, "
                    "created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    entry_id,
                    uid,
                    entry.kind,
                    entry.title,
                    entry.organization or "",
                    entry.location or "",
                    entry.start_date or "",
                    entry.end_date or "",
                    bool(entry.is_current),
                    entry.project_url or "",
                    int(entry.sort_order),
                    now,
                    now,
                ),
            )
        return VaultEntry(
            id=entry_id,
            kind=entry.kind,
            title=entry.title,
            organization=entry.organization or "",
            location=entry.location or "",
            start_date=entry.start_date or "",
            end_date=entry.end_date or "",
            is_current=bool(entry.is_current),
            project_url=entry.project_url or "",
            sort_order=int(entry.sort_order),
            created_at=now,
            updated_at=now,
        )

    def get_entry(self, user_id: str, entry_id: str) -> Optional[VaultEntry]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            return self._get_entry_in_cursor(cursor, uid, entry_id)

    def list_entries(self, user_id: str) -> List[VaultEntry]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            return self._list_entries_in_cursor(cursor, uid)

    def update_entry(
        self,
        user_id: str,
        entry_id: str,
        updates: VaultEntryUpdate,
    ) -> Optional[VaultEntry]:
        uid = require_user_id(user_id)
        raw_updates = updates.model_dump(exclude_unset=True)
        invalid_keys = sorted(set(raw_updates.keys()) - UPDATABLE_ENTRY_COLUMNS)
        if invalid_keys:
            raise ValueError(f"Disallowed entry update field(s): {', '.join(invalid_keys)}")

        assignments: List[str] = []
        values: List[Any] = []
        for col in sorted(UPDATABLE_ENTRY_COLUMNS):
            if col not in raw_updates:
                continue
            val = raw_updates[col]
            if val is None:
                continue
            if col == "is_current":
                val = bool(val)
            elif col == "sort_order":
                val = int(val)
            assignments.append(f"{col} = ?")
            values.append(val)

        with self.engine.immediate_cursor() as cursor:
            existing = self._get_entry_in_cursor(cursor, uid, entry_id)
            if not existing:
                return None
            if not assignments:
                return existing
            assignments.append("updated_at = ?")
            values.append(utc_now_iso())
            values.extend([entry_id, uid])
            cursor.execute(
                self.engine.format_sql(
                    f"UPDATE vault_entries SET {', '.join(assignments)} "
                    "WHERE id = ? AND user_id = ?"
                ),
                tuple(values),
            )
            return self._get_entry_in_cursor(cursor, uid, entry_id)

    def delete_entry(self, user_id: str, entry_id: str) -> bool:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM vault_entries WHERE id = ? AND user_id = ?"
                ),
                (entry_id, uid),
            )
            return cursor.rowcount > 0

    def find_merge_suggestions(self, user_id: str) -> List[EntityMergeSuggestion]:
        uid = require_user_id(user_id)
        entries = self.list_entries(uid)
        return _compute_merge_suggestions(entries)

    def merge_entries(
        self,
        user_id: str,
        source_entry_id: str,
        target_entry_id: str,
    ) -> VaultEntry:
        uid = require_user_id(user_id)
        if source_entry_id == target_entry_id:
            raise ValueError("Cannot merge an entry into itself.")

        now = utc_now_iso()
        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            source_entry = self._get_entry_in_cursor(cursor, uid, source_entry_id)
            target_entry = self._get_entry_in_cursor(cursor, uid, target_entry_id)
            if not source_entry or not target_entry:
                raise ValueError("Source or target entry not found.")

            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM vault_facts WHERE user_id = ? AND entry_id = ? "
                    "ORDER BY created_at ASC, id ASC"
                ),
                (uid, source_entry_id),
            )
            source_facts = self._hydrate_facts(cursor, cursor.fetchall())

            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM vault_facts WHERE user_id = ? AND entry_id = ? "
                    "ORDER BY created_at ASC, id ASC"
                ),
                (uid, target_entry_id),
            )
            target_facts = self._hydrate_facts(cursor, cursor.fetchall())
            target_by_key: Dict[str, VaultFact] = {f.dedup_key: f for f in target_facts}

            for src_fact in source_facts:
                old_prefix = f"{src_fact.kind}:{source_entry_id}:"
                if src_fact.dedup_key.startswith(old_prefix):
                    suffix = src_fact.dedup_key[len(old_prefix):]
                    new_key = f"{src_fact.kind}:{target_entry_id}:{suffix}"
                else:
                    rep_alt = next(
                        (
                            alt
                            for alt in src_fact.alternatives
                            if alt.id == src_fact.chosen_alternative_id
                        ),
                        src_fact.alternatives[0] if src_fact.alternatives else None,
                    )
                    if rep_alt is not None:
                        new_key = compute_dedup_key(
                            src_fact.kind, target_entry_id, rep_alt.value_text
                        )
                    else:
                        new_key = f"{src_fact.kind}:{target_entry_id}:{src_fact.dedup_key}"

                existing_target = target_by_key.get(new_key)
                if existing_target is None:
                    cursor.execute(
                        self.engine.format_sql(
                            "UPDATE vault_facts SET entry_id = ?, dedup_key = ?, updated_at = ? "
                            "WHERE id = ? AND user_id = ?"
                        ),
                        (target_entry_id, new_key, now, src_fact.id, uid),
                    )
                    moved_fact = src_fact.model_copy(
                        update={"entry_id": target_entry_id, "dedup_key": new_key, "updated_at": now}
                    )
                    target_by_key[new_key] = moved_fact
                    continue

                target_alts_by_norm: Dict[str, VaultFactAlternative] = {
                    normalize_text(alt.value_text): alt for alt in existing_target.alternatives
                }
                introduced_conflict = False
                for src_alt in src_fact.alternatives:
                    if (
                        compute_dedup_key(src_fact.kind, target_entry_id, src_alt.value_text)
                        != new_key
                    ):
                        # Skip superseded pre-edit alternatives from update_manual_fact.
                        continue
                    norm_val = normalize_text(src_alt.value_text)
                    matching_alt = target_alts_by_norm.get(norm_val)
                    if matching_alt is not None:
                        for src_prov in src_alt.sources:
                            self._insert_fact_source_if_missing(
                                cursor,
                                matching_alt.id,
                                src_prov.source_kind,
                                src_prov.vault_source_id,
                                src_prov.quote_text,
                                src_prov.block_index,
                            )
                    else:
                        cursor.execute(
                            self.engine.format_sql(
                                "UPDATE vault_fact_alternatives SET fact_id = ? "
                                "WHERE id = ? AND fact_id = ?"
                            ),
                            (existing_target.id, src_alt.id, src_fact.id),
                        )
                        target_alts_by_norm[norm_val] = src_alt
                        existing_target.alternatives.append(src_alt)
                        introduced_conflict = True

                if introduced_conflict:
                    cursor.execute(
                        self.engine.format_sql(
                            "UPDATE vault_facts SET status = 'conflicted', "
                            "chosen_alternative_id = NULL, updated_at = ? "
                            "WHERE id = ? AND user_id = ?"
                        ),
                        (now, existing_target.id, uid),
                    )
                    existing_target.status = "conflicted"
                    existing_target.chosen_alternative_id = None

                cursor.execute(
                    self.engine.format_sql(
                        "DELETE FROM vault_facts WHERE id = ? AND user_id = ?"
                    ),
                    (src_fact.id, uid),
                )

            cursor.execute(
                self.engine.format_sql(
                    "UPDATE vault_entries SET updated_at = ? WHERE id = ? AND user_id = ?"
                ),
                (now, target_entry_id, uid),
            )
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM vault_entries WHERE id = ? AND user_id = ?"
                ),
                (source_entry_id, uid),
            )
            refreshed = self._get_entry_in_cursor(cursor, uid, target_entry_id)
            if refreshed is None:
                raise ValueError("Target entry missing after merge.")
            return refreshed

    # --- Facts ---
    def merge_imported_claim(
        self,
        user_id: str,
        entry_id: Optional[str],
        kind: FactKind,
        value_text: str,
        vault_source_id: Optional[str] = None,
        quote_text: str = "",
        block_index: Optional[int] = None,
    ) -> VaultFact:
        uid = require_user_id(user_id)
        if kind not in VALID_FACT_KINDS:
            raise ValueError(f"Unsupported fact kind: {kind}")
        clean_value = (value_text or "").strip()
        if not clean_value:
            raise ValueError("value_text is required")
        clean_quote = (quote_text if quote_text else clean_value).strip()
        dedup_key = compute_dedup_key(kind, entry_id, clean_value)
        norm_value = normalize_text(clean_value)
        now = utc_now_iso()

        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            if entry_id is not None and not self._entry_exists(cursor, uid, entry_id):
                raise ValueError("Entry not found for user.")
            if vault_source_id is not None and not self._source_exists(
                cursor, uid, vault_source_id
            ):
                raise ValueError("Source not found for user.")

            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM vault_facts WHERE user_id = ? AND dedup_key = ? "
                    "ORDER BY created_at ASC, id ASC LIMIT 1"
                ),
                (uid, dedup_key),
            )
            existing_row = cursor.fetchone()

            if existing_row is None:
                fact_id = str(uuid.uuid4())
                alt_id = str(uuid.uuid4())
                cursor.execute(
                    self.engine.format_sql(
                        "INSERT INTO vault_facts ("
                        "id, user_id, entry_id, kind, dedup_key, status, "
                        "chosen_alternative_id, exclusion_note, created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, 'pending', ?, NULL, ?, ?)"
                    ),
                    (fact_id, uid, entry_id, kind, dedup_key, alt_id, now, now),
                )
                cursor.execute(
                    self.engine.format_sql(
                        "INSERT INTO vault_fact_alternatives (id, fact_id, value_text, created_at) "
                        "VALUES (?, ?, ?, ?)"
                    ),
                    (alt_id, fact_id, clean_value, now),
                )
                self._insert_fact_source_if_missing(
                    cursor, alt_id, "resume", vault_source_id, clean_quote, block_index
                )
            else:
                fact = self._hydrate_facts(cursor, [existing_row])[0]
                fact_id = fact.id
                matching_alt = next(
                    (alt for alt in fact.alternatives if normalize_text(alt.value_text) == norm_value),
                    None,
                )
                if matching_alt is not None:
                    inserted = self._insert_fact_source_if_missing(
                        cursor,
                        matching_alt.id,
                        "resume",
                        vault_source_id,
                        clean_quote,
                        block_index,
                    )
                    if inserted:
                        cursor.execute(
                            self.engine.format_sql(
                                "UPDATE vault_facts SET updated_at = ? "
                                "WHERE id = ? AND user_id = ?"
                            ),
                            (now, fact_id, uid),
                        )
                else:
                    new_alt_id = str(uuid.uuid4())
                    cursor.execute(
                        self.engine.format_sql(
                            "INSERT INTO vault_fact_alternatives "
                            "(id, fact_id, value_text, created_at) VALUES (?, ?, ?, ?)"
                        ),
                        (new_alt_id, fact_id, clean_value, now),
                    )
                    self._insert_fact_source_if_missing(
                        cursor, new_alt_id, "resume", vault_source_id, clean_quote, block_index
                    )
                    cursor.execute(
                        self.engine.format_sql(
                            "UPDATE vault_facts SET status = 'conflicted', "
                            "chosen_alternative_id = NULL, updated_at = ? "
                            "WHERE id = ? AND user_id = ?"
                        ),
                        (now, fact_id, uid),
                    )

            loaded = self._load_fact_in_cursor(cursor, uid, fact_id)
            if loaded is None:
                raise RuntimeError("Failed to load fact after merge.")
            return loaded

    def create_manual_fact(self, user_id: str, fact_in: VaultFactCreate) -> VaultFact:
        uid = require_user_id(user_id)
        if fact_in.kind not in VALID_FACT_KINDS:
            raise ValueError(f"Unsupported fact kind: {fact_in.kind}")
        clean_value = (fact_in.value_text or "").strip()
        if not clean_value:
            raise ValueError("value_text is required")
        clean_quote = (fact_in.quote_text or clean_value).strip()
        dedup_key = compute_dedup_key(fact_in.kind, fact_in.entry_id, clean_value)
        now = utc_now_iso()

        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            if fact_in.entry_id is not None and not self._entry_exists(
                cursor, uid, fact_in.entry_id
            ):
                raise ValueError("Entry not found for user.")

            cursor.execute(
                self.engine.format_sql(
                    "SELECT id FROM vault_facts WHERE user_id = ? AND dedup_key = ? "
                    "ORDER BY created_at ASC, id ASC LIMIT 1"
                ),
                (uid, dedup_key),
            )
            if cursor.fetchone() is not None:
                raise ValueError("A matching fact already exists in this entry.")

            fact_id = str(uuid.uuid4())
            alt_id = str(uuid.uuid4())
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO vault_facts ("
                    "id, user_id, entry_id, kind, dedup_key, status, "
                    "chosen_alternative_id, exclusion_note, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, 'approved', ?, NULL, ?, ?)"
                ),
                (fact_id, uid, fact_in.entry_id, fact_in.kind, dedup_key, alt_id, now, now),
            )
            cursor.execute(
                self.engine.format_sql(
                    "INSERT INTO vault_fact_alternatives (id, fact_id, value_text, created_at) "
                    "VALUES (?, ?, ?, ?)"
                ),
                (alt_id, fact_id, clean_value, now),
            )
            self._insert_fact_source_if_missing(
                cursor, alt_id, "manual", None, clean_quote, None
            )
            loaded = self._load_fact_in_cursor(cursor, uid, fact_id)
            if loaded is None:
                raise RuntimeError("Failed to load created manual fact.")
            return loaded

    def update_manual_fact(
        self,
        user_id: str,
        fact_id: str,
        fact_update: VaultFactUpdate,
    ) -> Optional[VaultFact]:
        uid = require_user_id(user_id)
        clean_value = (fact_update.value_text or "").strip()
        if not clean_value:
            raise ValueError("value_text is required")
        clean_quote = (fact_update.quote_text or clean_value).strip()
        norm_value = normalize_text(clean_value)
        now = utc_now_iso()

        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            existing = self._load_fact_in_cursor(cursor, uid, fact_id)
            if existing is None:
                return None

            new_key = compute_dedup_key(existing.kind, existing.entry_id, clean_value)
            cursor.execute(
                self.engine.format_sql(
                    "SELECT id FROM vault_facts WHERE user_id = ? AND dedup_key = ? AND id != ? "
                    "ORDER BY created_at ASC, id ASC LIMIT 1"
                ),
                (uid, new_key, fact_id),
            )
            if cursor.fetchone() is not None:
                raise ValueError("A matching fact already exists in this entry.")

            matching_alt = next(
                (alt for alt in existing.alternatives if normalize_text(alt.value_text) == norm_value),
                None,
            )
            if matching_alt is not None:
                chosen_alt_id = matching_alt.id
            else:
                chosen_alt_id = str(uuid.uuid4())
                cursor.execute(
                    self.engine.format_sql(
                        "INSERT INTO vault_fact_alternatives (id, fact_id, value_text, created_at) "
                        "VALUES (?, ?, ?, ?)"
                    ),
                    (chosen_alt_id, fact_id, clean_value, now),
                )

            self._insert_fact_source_if_missing(
                cursor, chosen_alt_id, "manual", None, clean_quote, None
            )
            cursor.execute(
                self.engine.format_sql(
                    "UPDATE vault_facts SET dedup_key = ?, status = 'approved', "
                    "chosen_alternative_id = ?, exclusion_note = NULL, updated_at = ? "
                    "WHERE id = ? AND user_id = ?"
                ),
                (new_key, chosen_alt_id, now, fact_id, uid),
            )
            return self._load_fact_in_cursor(cursor, uid, fact_id)

    def get_fact(self, user_id: str, fact_id: str) -> Optional[VaultFact]:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            return self._load_fact_in_cursor(cursor, uid, fact_id)

    def delete_fact(self, user_id: str, fact_id: str) -> bool:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "DELETE FROM vault_facts WHERE id = ? AND user_id = ?"
                ),
                (fact_id, uid),
            )
            return cursor.rowcount > 0

    def approve_batch(
        self,
        user_id: str,
        fact_ids: Optional[List[str]] = None,
    ) -> int:
        uid = require_user_id(user_id)
        now = utc_now_iso()
        with self.engine.immediate_cursor() as cursor:
            if fact_ids is not None:
                clean_ids = [fid for fid in fact_ids if isinstance(fid, str) and fid.strip()]
                if not clean_ids:
                    return 0
                placeholders = ", ".join("?" for _ in clean_ids)
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE vault_facts SET status = 'approved', exclusion_note = NULL, "
                        "updated_at = ? WHERE user_id = ? AND status = 'pending' "
                        f"AND chosen_alternative_id IS NOT NULL AND id IN ({placeholders})"
                    ),
                    (now, uid, *clean_ids),
                )
            else:
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE vault_facts SET status = 'approved', exclusion_note = NULL, "
                        "updated_at = ? WHERE user_id = ? AND status = 'pending' "
                        "AND chosen_alternative_id IS NOT NULL"
                    ),
                    (now, uid),
                )
            return max(int(cursor.rowcount or 0), 0)

    def apply_decision(
        self,
        user_id: str,
        fact_id: str,
        decision: VaultDecisionRequest,
    ) -> Optional[VaultFact]:
        uid = require_user_id(user_id)
        now = utc_now_iso()
        with self.engine.immediate_cursor() as cursor:
            self._lock_user_for_update(cursor, uid)
            fact = self._load_fact_in_cursor(cursor, uid, fact_id)
            if fact is None:
                return None

            valid_alt_ids = {alt.id for alt in fact.alternatives}
            if decision.action == "approve":
                if fact.status == "conflicted":
                    raise ValueError("Conflicted facts must be resolved with an alternative_id.")
                if decision.alternative_id is not None:
                    if decision.alternative_id not in valid_alt_ids:
                        raise ValueError("Invalid alternative_id for fact.")
                    chosen_id = decision.alternative_id
                elif fact.chosen_alternative_id in valid_alt_ids:
                    chosen_id = fact.chosen_alternative_id
                elif fact.alternatives:
                    chosen_id = fact.alternatives[0].id
                else:
                    raise ValueError("Fact has no alternatives to approve.")

                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE vault_facts SET status = 'approved', chosen_alternative_id = ?, "
                        "exclusion_note = NULL, updated_at = ? WHERE id = ? AND user_id = ?"
                    ),
                    (chosen_id, now, fact_id, uid),
                )
            elif decision.action == "resolve":
                if not decision.alternative_id or decision.alternative_id not in valid_alt_ids:
                    raise ValueError(
                        "A valid alternative_id belonging to this fact is required to resolve."
                    )
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE vault_facts SET status = 'approved', chosen_alternative_id = ?, "
                        "exclusion_note = NULL, updated_at = ? WHERE id = ? AND user_id = ?"
                    ),
                    (decision.alternative_id, now, fact_id, uid),
                )
            elif decision.action == "exclude":
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE vault_facts SET status = 'excluded', exclusion_note = ?, "
                        "updated_at = ? WHERE id = ? AND user_id = ?"
                    ),
                    (decision.exclusion_note, now, fact_id, uid),
                )
            elif decision.action == "restore":
                if len(fact.alternatives) > 1 and fact.chosen_alternative_id not in valid_alt_ids:
                    restored_status = "conflicted"
                    restored_choice = None
                else:
                    restored_status = "pending"
                    restored_choice = (
                        fact.chosen_alternative_id
                        if fact.chosen_alternative_id in valid_alt_ids
                        else (fact.alternatives[0].id if fact.alternatives else None)
                    )
                cursor.execute(
                    self.engine.format_sql(
                        "UPDATE vault_facts SET status = ?, chosen_alternative_id = ?, "
                        "exclusion_note = NULL, updated_at = ? WHERE id = ? AND user_id = ?"
                    ),
                    (restored_status, restored_choice, now, fact_id, uid),
                )
            else:
                raise ValueError(f"Unsupported decision action: {decision.action}")

            return self._load_fact_in_cursor(cursor, uid, fact_id)

    # --- Views ---
    def get_vault_view(self, user_id: str) -> VaultView:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM vault_contact_profile WHERE user_id = ? LIMIT 1"
                ),
                (uid,),
            )
            contact_row = cursor.fetchone()
            contact_profile = _row_to_contact(contact_row) if contact_row else VaultContactProfile()

            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM vault_sources WHERE user_id = ? "
                    "ORDER BY created_at DESC, id ASC"
                ),
                (uid,),
            )
            sources = [_row_to_source(row) for row in cursor.fetchall()]
            entries = self._list_entries_in_cursor(cursor, uid)
            all_facts = self._load_all_facts_in_cursor(cursor, uid)

        facts_by_entry: Dict[str, List[VaultFact]] = {}
        standalone_facts: List[VaultFact] = []
        pending_count = 0
        conflicted_count = 0
        approved_count = 0

        for fact in all_facts:
            if fact.status == "pending":
                pending_count += 1
            elif fact.status == "conflicted":
                conflicted_count += 1
            elif fact.status == "approved":
                approved_count += 1

            if fact.entry_id:
                facts_by_entry.setdefault(fact.entry_id, []).append(fact)
            else:
                standalone_facts.append(fact)

        entry_groups = [
            VaultEntryWithFacts(entry=entry, facts=facts_by_entry.get(entry.id, []))
            for entry in entries
        ]
        _, _, vault_hash = _extract_approved_state(entries, all_facts)

        return VaultView(
            contact_profile=contact_profile,
            sources=sources,
            entries=entry_groups,
            standalone_facts=standalone_facts,
            merge_suggestions=_compute_merge_suggestions(entries),
            pending_count=pending_count,
            conflicted_count=conflicted_count,
            approved_count=approved_count,
            vault_hash=vault_hash,
        )

    def get_approved_snapshot(self, user_id: str) -> ApprovedVaultSnapshot:
        uid = require_user_id(user_id)
        with self.engine.cursor() as cursor:
            cursor.execute(
                self.engine.format_sql(
                    "SELECT * FROM vault_contact_profile WHERE user_id = ? LIMIT 1"
                ),
                (uid,),
            )
            contact_row = cursor.fetchone()
            contact_profile = _row_to_contact(contact_row) if contact_row else VaultContactProfile()
            entries = self._list_entries_in_cursor(cursor, uid)
            all_facts = self._load_all_facts_in_cursor(cursor, uid)

        approved_entries, approved_facts, vault_hash = _extract_approved_state(entries, all_facts)
        return ApprovedVaultSnapshot(
            contact_profile=contact_profile,
            entries=approved_entries,
            facts=approved_facts,
            vault_hash=vault_hash,
        )
