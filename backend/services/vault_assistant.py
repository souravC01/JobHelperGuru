import re
from typing import Any, Dict, List, Literal, Optional, Sequence, Set

from pydantic import BaseModel, Field, field_validator

from backend.models_vault import (
    VaultDecisionRequest,
    VaultEntryCreate,
    VaultEntryUpdate,
    VaultFact,
    VaultFactCreate,
    VaultFactUpdate,
    VaultView,
)
from backend.repositories.vault import (
    VALID_ENTRY_KINDS,
    VALID_FACT_KINDS,
    VaultRepository,
    normalize_text,
)
from backend.services.ai_engine import AIEngine, parse_needs_clarification, sanitize_dashes
from backend.services.document_parser import normalize_safe_http_url


_SHORT_SKILL_QUOTES = frozenset({"go", "c#", "c++"})
_NUMERIC_RE = re.compile(r"(?<!\w)\d+(?:[.,]\d+)*(?:%)?")
_TOKEN_RE = re.compile(r"[a-z0-9+#]+")
_RAW_SCHEME_RE = re.compile(r"(?:https?://|\b(?:javascript|data|file):)", re.IGNORECASE)


def _contains_forbidden_url(text: str) -> bool:
    return bool(_RAW_SCHEME_RE.search(text or ""))


class AssistantMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., max_length=4000)


class VaultAssistantRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    history: List[AssistantMessage] = Field(default_factory=list, max_length=20)

    @field_validator("message")
    @classmethod
    def reject_blank_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message must not be blank")
        return value


class AppliedMutation(BaseModel):
    action: str
    target_id: str
    summary: str


class VaultAssistantResponse(BaseModel):
    reply: str
    applied_changes: List[AppliedMutation] = Field(default_factory=list)
    rejected_count: int = 0
    needs_clarification: bool = False
    vault_hash: str


def _serialize_fact_summary(fact: VaultFact) -> Dict[str, Any]:
    chosen = next(
        (alt for alt in fact.alternatives if alt.id == fact.chosen_alternative_id),
        fact.alternatives[0] if fact.alternatives else None,
    )
    item: Dict[str, Any] = {
        "id": fact.id,
        "kind": fact.kind,
        "status": fact.status,
        "value_text": chosen.value_text if chosen else "",
    }
    if len(fact.alternatives) > 1:
        item["alternatives"] = [
            {"id": alt.id, "value_text": alt.value_text}
            for alt in fact.alternatives
        ]
    return item


def _build_non_pii_vault_summary(view: VaultView) -> Dict[str, Any]:
    """Build a compact vault summary omitting contact_profile and raw source text."""
    return {
        "entries": [
            {
                "id": group.entry.id,
                "kind": group.entry.kind,
                "title": group.entry.title,
                "organization": group.entry.organization,
                "start_date": group.entry.start_date,
                "end_date": group.entry.end_date,
                "facts": [_serialize_fact_summary(fact) for fact in group.facts],
            }
            for group in view.entries
        ],
        "standalone_facts": [
            _serialize_fact_summary(fact) for fact in view.standalone_facts
        ],
    }


def _verify_user_quote(
    user_quote: Any,
    normalized_utterances: Sequence[str],
) -> Optional[str]:
    if not isinstance(user_quote, str):
        return None
    raw_quote = user_quote.strip()
    norm_quote = normalize_text(raw_quote)
    if not norm_quote:
        return None
    if len(norm_quote) < 3 and norm_quote not in _SHORT_SKILL_QUOTES:
        return None
    pattern = re.compile(rf"(?<!\w){re.escape(norm_quote)}(?!\w)")
    if any(pattern.search(utterance) for utterance in normalized_utterances):
        return raw_quote
    return None


def _extract_tokens(text: str) -> List[str]:
    return _TOKEN_RE.findall(normalize_text(text))


def _tokens_grounded(text: str, user_tokens: Set[str]) -> bool:
    tokens = _extract_tokens(text)
    return bool(tokens) and all(token in user_tokens for token in tokens)


def _extract_numbers(text: str) -> List[str]:
    return _NUMERIC_RE.findall(text or "")


def _numbers_grounded(
    value_text: str,
    allowed_numbers: Set[str],
) -> bool:
    return all(num in allowed_numbers for num in _extract_numbers(value_text))


def _url_grounded(url: str, normalized_utterances: Sequence[str]) -> bool:
    norm_url = normalize_text(url)
    if not norm_url:
        return False
    pattern = re.compile(rf"(?<!\w){re.escape(norm_url)}(?=$|[\s,.;:)\]>'\"])")
    return any(pattern.search(utterance) for utterance in normalized_utterances)


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} is required.")
    return cleaned


def _optional_str(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    return value.strip()


class VaultAssistantService:
    """Applies quote-verified conversational updates to the Candidate Fact Vault."""

    def __init__(self, vault_repo: VaultRepository):
        self.vault_repo = vault_repo

    def _apply_mutation(
        self,
        user_id: str,
        mutation: Any,
        normalized_utterances: Sequence[str],
    ) -> Optional[AppliedMutation]:
        if not isinstance(mutation, dict):
            return None
        raw_action = mutation.get("action")
        if not isinstance(raw_action, str):
            return None
        action = raw_action.strip()
        if not action:
            return None

        verified_quote = _verify_user_quote(
            mutation.get("user_quote"), normalized_utterances
        )
        if not verified_quote:
            return None

        user_tokens: Set[str] = {
            token
            for utterance in normalized_utterances
            for token in _extract_tokens(utterance)
        }
        user_numbers: Set[str] = {
            num
            for utterance in normalized_utterances
            for num in _extract_numbers(utterance)
        }

        try:
            if action == "add_entry":
                kind = _require_non_empty_str(mutation.get("kind"), "kind")
                if kind not in VALID_ENTRY_KINDS:
                    return None
                title = _require_non_empty_str(mutation.get("title"), "title")
                if not _tokens_grounded(title, user_tokens):
                    return None
                organization = _optional_str(mutation.get("organization"), "organization")
                if organization and not _tokens_grounded(organization, user_tokens):
                    return None
                location = _optional_str(mutation.get("location"), "location")
                if location and not _tokens_grounded(location, user_tokens):
                    return None
                start_date = _optional_str(mutation.get("start_date"), "start_date")
                if start_date and (
                    not _tokens_grounded(start_date, user_tokens)
                    or not _numbers_grounded(start_date, user_numbers)
                ):
                    return None
                end_date = _optional_str(mutation.get("end_date"), "end_date")
                if end_date and (
                    not _tokens_grounded(end_date, user_tokens)
                    or not _numbers_grounded(end_date, user_numbers)
                ):
                    return None
                raw_is_current = mutation.get("is_current", False)
                if raw_is_current is None:
                    is_current = False
                elif isinstance(raw_is_current, bool):
                    is_current = raw_is_current
                else:
                    return None
                raw_url = _optional_str(mutation.get("project_url"), "project_url")
                project_url = ""
                if raw_url:
                    if kind != "project":
                        return None
                    safe_url = normalize_safe_http_url(raw_url)
                    if not safe_url or not _url_grounded(safe_url, normalized_utterances):
                        return None
                    project_url = safe_url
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
                suffix = f" at {organization}" if organization else ""
                return AppliedMutation(
                    action=action,
                    target_id=created.id,
                    summary=f"Added {kind} entry: {title}{suffix}",
                )

            if action == "add_fact":
                kind = _require_non_empty_str(mutation.get("kind"), "kind")
                if kind not in VALID_FACT_KINDS:
                    return None
                value_text = _require_non_empty_str(mutation.get("value_text"), "value_text")
                if _contains_forbidden_url(value_text):
                    return None
                if not _numbers_grounded(value_text, user_numbers):
                    return None
                raw_entry_id = mutation.get("entry_id")
                entry_id: Optional[str]
                if raw_entry_id is None:
                    entry_id = None
                elif isinstance(raw_entry_id, str):
                    entry_id = raw_entry_id.strip()
                    if not entry_id:
                        return None
                else:
                    return None
                created_fact = self.vault_repo.create_manual_fact(
                    user_id,
                    VaultFactCreate(
                        entry_id=entry_id,
                        kind=kind,
                        value_text=value_text,
                        quote_text=verified_quote,
                    ),
                )
                return AppliedMutation(
                    action=action,
                    target_id=created_fact.id,
                    summary=f"Added {kind}: {value_text}",
                )

            if action == "replace_fact":
                fact_id = _require_non_empty_str(mutation.get("fact_id"), "fact_id")
                value_text = _require_non_empty_str(mutation.get("value_text"), "value_text")
                if _contains_forbidden_url(value_text):
                    return None
                existing_fact = self.vault_repo.get_fact(user_id, fact_id)
                if existing_fact is None:
                    return None
                allowed_numbers = set(user_numbers)
                for alt in existing_fact.alternatives:
                    allowed_numbers.update(_extract_numbers(alt.value_text))
                if not _numbers_grounded(value_text, allowed_numbers):
                    return None
                updated_fact = self.vault_repo.update_manual_fact(
                    user_id,
                    fact_id,
                    VaultFactUpdate(value_text=value_text, quote_text=verified_quote),
                )
                if updated_fact is None:
                    return None
                return AppliedMutation(
                    action=action,
                    target_id=updated_fact.id,
                    summary=f"Updated {updated_fact.kind}: {value_text}",
                )

            if action == "rename_entry":
                entry_id = _require_non_empty_str(mutation.get("entry_id"), "entry_id")
                existing_entry = self.vault_repo.get_entry(user_id, entry_id)
                if existing_entry is None:
                    return None
                update_kwargs: Dict[str, Any] = {}
                if "title" in mutation and mutation["title"] is not None:
                    cleaned_title = _optional_str(mutation["title"], "title")
                    if not cleaned_title or not _tokens_grounded(cleaned_title, user_tokens):
                        return None
                    update_kwargs["title"] = cleaned_title
                for field_name in ("organization", "location", "start_date", "end_date", "project_url"):
                    if field_name in mutation and mutation[field_name] is not None:
                        cleaned = _optional_str(mutation[field_name], field_name)
                        if not cleaned:
                            continue
                        if field_name in ("organization", "location") and not _tokens_grounded(cleaned, user_tokens):
                            return None
                        if field_name in ("start_date", "end_date") and (
                            not _tokens_grounded(cleaned, user_tokens)
                            or not _numbers_grounded(cleaned, user_numbers)
                        ):
                            return None
                        if field_name == "project_url":
                            if existing_entry.kind != "project":
                                return None
                            safe_url = normalize_safe_http_url(cleaned)
                            if not safe_url or not _url_grounded(safe_url, normalized_utterances):
                                return None
                            cleaned = safe_url
                        update_kwargs[field_name] = cleaned
                if "is_current" in mutation and mutation["is_current"] is not None:
                    if not isinstance(mutation["is_current"], bool):
                        return None
                    update_kwargs["is_current"] = mutation["is_current"]
                if not update_kwargs:
                    return None
                updated_entry = self.vault_repo.update_entry(
                    user_id,
                    entry_id,
                    VaultEntryUpdate(**update_kwargs),
                )
                if updated_entry is None:
                    return None
                return AppliedMutation(
                    action=action,
                    target_id=updated_entry.id,
                    summary=f"Updated entry: {updated_entry.title}",
                )

            if action == "exclude_fact":
                fact_id = _require_non_empty_str(mutation.get("fact_id"), "fact_id")
                raw_note = mutation.get("exclusion_note")
                if raw_note is None:
                    note = verified_quote
                elif isinstance(raw_note, str):
                    note = raw_note.strip() or verified_quote
                else:
                    return None
                excluded_fact = self.vault_repo.apply_decision(
                    user_id,
                    fact_id,
                    VaultDecisionRequest(action="exclude", exclusion_note=note),
                )
                if excluded_fact is None:
                    return None
                return AppliedMutation(
                    action=action,
                    target_id=excluded_fact.id,
                    summary=f"Excluded {excluded_fact.kind} fact",
                )
        except ValueError:
            return None

        return None

    def handle_message(
        self,
        user_id: str,
        req: VaultAssistantRequest,
        ai_engine: AIEngine,
    ) -> VaultAssistantResponse:
        view = self.vault_repo.get_vault_view(user_id)
        payload = {
            "vault": _build_non_pii_vault_summary(view),
            "history": [{"role": msg.role, "content": msg.content} for msg in req.history],
            "message": req.message,
        }

        result = ai_engine.run_vault_assistant(payload)
        if not isinstance(result, dict):
            raise ValueError("Vault assistant result must be a JSON object.")

        reply = sanitize_dashes(str(result.get("reply") or "")).strip()
        raw_clarify = result.get("needs_clarification", False)
        needs_clarification = parse_needs_clarification(raw_clarify)

        if needs_clarification:
            return VaultAssistantResponse(
                reply=reply,
                applied_changes=[],
                rejected_count=0,
                needs_clarification=True,
                vault_hash=view.vault_hash,
            )

        raw_mutations = result.get("mutations", [])
        if raw_mutations is None:
            raw_mutations = []
        if not isinstance(raw_mutations, list):
            raise ValueError("Vault assistant result field 'mutations' must be a list.")

        normalized_utterances = [
            norm
            for norm in (
                [normalize_text(msg.content) for msg in req.history if msg.role == "user"]
                + [normalize_text(req.message)]
            )
            if norm
        ]

        applied_changes: List[AppliedMutation] = []
        rejected_count = 0
        for mutation in raw_mutations:
            applied = self._apply_mutation(user_id, mutation, normalized_utterances)
            if applied is None:
                rejected_count += 1
            else:
                applied_changes.append(applied)

        vault_hash = (
            self.vault_repo.get_vault_view(user_id).vault_hash
            if applied_changes
            else view.vault_hash
        )
        return VaultAssistantResponse(
            reply=reply,
            applied_changes=applied_changes,
            rejected_count=rejected_count,
            needs_clarification=False,
            vault_hash=vault_hash,
        )
