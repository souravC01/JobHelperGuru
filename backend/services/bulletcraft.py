from collections import Counter
import re
from typing import Dict, List, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field

from backend.models_tailor import ClaimStatus, ExportReadiness, TailoredDraft
from backend.models_vault import ApprovedVaultFact, ApprovedVaultSnapshot
from backend.services.heuristic_parser import SKILL_TAXONOMY
from backend.services.skill_matching import contains_skill

MAX_BULLET_CHARS = 300
MAX_BOLD_SPANS = 4

_SOFT_SKILL_TERMS = frozenset(
    {
        "Cross-functional communication",
        "Technical leadership",
        "Mentorship",
        "Problem-solving",
        "Code reviews",
        "Stakeholder management",
    }
)

_EXPANDED_TECH_TERMS = (
    "Spring Security",
    "Spring Boot",
    "FastAPI",
    "Flask",
    "Django",
    "Express",
    "Next.js",
    "Node.js",
    "React",
    "Vue.js",
    "Angular",
    "TypeScript",
    "JavaScript",
    "Python",
    "Java",
    "Go",
    "Rust",
    "C++",
    "C#",
    ".NET",
    "SQL",
    "PostgreSQL",
    "MySQL",
    "MongoDB",
    "Oracle",
    "Redis",
    "Kafka",
    "RabbitMQ",
    "Docker",
    "Kubernetes",
    "AWS",
    "Azure",
    "GCP",
    "Terraform",
    "Jenkins",
    "GitHub Actions",
    "JUnit",
    "TestNG",
    "Pytest",
    "Playwright",
    "Selenium",
    "Postman",
    "GraphQL",
    "REST",
    "gRPC",
    "Microservices",
    "CI/CD",
    "Linux",
    "Git",
    "Maven",
    "Gradle",
    "Tailwind",
    "Vite",
    "PyTorch",
    "TensorFlow",
    "LangChain",
    "Pandas",
    "NumPy",
    "Spark",
    "Airflow",
    "Snowflake",
    "BigQuery",
    "Cloudflare",
    "Vercel",
    "Neon",
    "OAuth",
    "JWT",
    "BCrypt",
    "OOP",
)

# Canonical family -> all aliases that map to this canonical technology.
# Aliases of an already-evidenced tool will never be false-flagged as unverified.
TECH_ALIAS_FAMILIES: Dict[str, Tuple[str, ...]] = {
    "PostgreSQL": ("PostgreSQL", "Postgres", "PSQL"),
    "Kubernetes": ("Kubernetes", "K8s"),
    "JavaScript": ("JavaScript", "JS", "ECMAScript"),
    "TypeScript": ("TypeScript", "TS"),
    "Node.js": ("Node.js", "NodeJS", "Node"),
    "REST": (
        "REST",
        "RESTful",
        "REST API",
        "REST APIs",
        "RESTful API",
        "RESTful APIs",
    ),
    "OOP": ("OOP", "OOPS", "Object-Oriented Programming"),
    "Microservices": (
        "Microservices",
        "Microservice",
        "Microservices Architecture",
        "Microservice Architecture",
    ),
    "Go": ("Go", "Golang"),
    "AWS": ("AWS", "Amazon Web Services"),
    "GCP": ("GCP", "Google Cloud", "Google Cloud Platform"),
    "Vue.js": ("Vue.js", "Vue", "VueJS"),
    "React": ("React", "React.js", "ReactJS"),
    "Next.js": ("Next.js", "NextJS"),
    "Express": ("Express", "Express.js", "ExpressJS"),
    "Tailwind": ("Tailwind", "Tailwind CSS"),
    "Spark": ("Spark", "Apache Spark"),
    "CI/CD": ("CI/CD", "CICD"),
    "OAuth": ("OAuth", "OAuth2", "OAuth 2.0"),
    "JWT": ("JWT", "JSON Web Token", "JSON Web Tokens"),
    "Docker": ("Docker", "Dockerfile", "Docker Compose"),
    "MongoDB": ("MongoDB", "Mongo"),
    "Scikit-Learn": ("Scikit-Learn", "sklearn", "scikit learn"),
    "LLMs": ("LLMs", "LLM"),
}

# One-way parent implications when the more specific framework is in evidence.
_EVIDENCE_IMPLIES: Dict[str, Tuple[str, ...]] = {
    "Spring Boot": ("Spring",),
    "Spring Security": ("Spring",),
    "ASP.NET": (".NET",),
    "GitHub Actions": ("GitHub",),
}

# Terms that collide with common English words require exact case matching.
_CASE_SENSITIVE_TECH_TERMS = frozenset(
    {
        "Go",
        "R",
        "Express",
        "Spring",
        "REST",
        "Spark",
        "Swift",
        "Neon",
        "Node",
    }
)
_R_AND_D_FOLLOW_RE = re.compile(r"\s*&\s*D\b", re.IGNORECASE)


def _build_canonical_tech_catalog() -> Tuple[
    Tuple[str, ...], Dict[str, str], Tuple[Tuple[str, str], ...]
]:
    alias_to_canonical: Dict[str, str] = {}
    for canonical, aliases in TECH_ALIAS_FAMILIES.items():
        for alias in aliases:
            alias_to_canonical[alias.casefold()] = canonical

    canonical_set: Set[str] = set()
    for term in tuple(SKILL_TAXONOMY) + _EXPANDED_TECH_TERMS:
        clean = term.strip()
        if not clean or clean in _SOFT_SKILL_TERMS:
            continue
        mapped = alias_to_canonical.get(clean.casefold(), clean)
        canonical_set.add(mapped)

    for canonical in TECH_ALIAS_FAMILIES:
        canonical_set.add(canonical)

    canonical_terms = tuple(sorted(canonical_set))

    # Build deduplicated (pattern_term, canonical_name) pairs ordered longest-first
    # for clean span subsumption.
    term_pairs: List[Tuple[str, str]] = []
    seen_terms: Set[str] = set()
    for canonical in canonical_terms:
        aliases = TECH_ALIAS_FAMILIES.get(canonical, (canonical,))
        for alias in aliases:
            key = alias.casefold()
            if key not in seen_terms:
                seen_terms.add(key)
                term_pairs.append((alias, canonical))
                alias_to_canonical[key] = canonical

    term_pairs.sort(key=lambda item: (-len(item[0]), item[0].casefold()))
    return canonical_terms, alias_to_canonical, tuple(term_pairs)


(
    CANONICAL_TECH_TERMS,
    _ALIAS_TO_CANONICAL,
    _SCAN_TECH_PAIRS,
) = _build_canonical_tech_catalog()


PLACEHOLDER_METRIC_RE = re.compile(
    r"(?<!\w)\[\s*(?:"
    r"[XYZN](?:\s*[-/]\s*[XYZN])?(?:[%+x])?(?:\s+[^\]]{1,20})?"
    r"|\?[%+x]?(?:\s+[^\]]{1,16})?"
    r"|(?:number|num|metric|percent|percentage|count|amount|value|tbd|todo)(?:\s+[^\]]{1,16})?"
    r"|(?:insert|add|your|fill)\s+[^\]]{1,20}"
    r"|\d+(?:\.\d+)?%?\?"
    r")\s*\]",
    re.IGNORECASE,
)

QUALIFIER_PHRASES = (
    "no",
    "not",
    "never",
    "without",
    "only",
    "up to",
    "at least",
    "at most",
    "approximately",
    "nearly",
    "over",
    "under",
    "less than",
    "more than",
)

_POLARITY_QUALIFIERS = ("no", "not", "never", "without", "only")
_OPPOSITE_BOUND_PAIRS = (
    ("under", "over"),
    ("less than", "more than"),
    ("at most", "at least"),
)

NUMBER_RE = re.compile(
    r"(?<!\w)\d+(?:[.,]\d+)*(?:%|\+|x|ms|s|m|k|b|gb|mb|tb)?(?!\w)",
    re.IGNORECASE,
)

_WORD_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9]*")
_CLAUSE_SPLIT_RE = re.compile(
    r"[,;/|:()\[\]]|\b(?:and|while|whereas|plus|but|then|yet)\b",
    re.IGNORECASE,
)

_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "across",
        "after",
        "all",
        "also",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "during",
        "each",
        "for",
        "from",
        "had",
        "has",
        "have",
        "in",
        "into",
        "is",
        "it",
        "its",
        "more",
        "most",
        "of",
        "on",
        "or",
        "our",
        "out",
        "over",
        "per",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "through",
        "to",
        "under",
        "up",
        "using",
        "via",
        "was",
        "we",
        "were",
        "which",
        "while",
        "with",
        "within",
        "without",
    }
)

_IRREGULAR_STEMS: Dict[str, str] = {
    "built": "build",
    "cut": "cut",
    "drove": "drive",
    "driven": "drive",
    "grew": "grow",
    "grown": "grow",
    "held": "hold",
    "kept": "keep",
    "led": "lead",
    "made": "make",
    "ran": "run",
    "sent": "send",
    "wrote": "write",
    "written": "write",
}

_DOTTED_TECH_RE = re.compile(
    r"(?<!\w)(?:ASP\.NET|\.NET|[A-Za-z][A-Za-z0-9]*\.(?:js|ts|io|net|py|ai|ml|sh|go|rs))\b",
    re.IGNORECASE,
)
_DOTTED_ABBREV_RE = re.compile(
    r"\b(?:e\.g\.|i\.e\.|u\.s\.|u\.k\.|ph\.d\.|b\.s\.|m\.s\.|b\.a\.|m\.a\.|vs\.|etc\.|inc\.|jr\.|sr\.|dr\.|mr\.|ms\.)",
    re.IGNORECASE,
)
_DOTTED_INITIALS_RE = re.compile(r"\b(?:[A-Za-z]\.){2,}")
_VERSION_RE = re.compile(r"\bv\d+(?:\.\d+)+\b", re.IGNORECASE)
_DECIMAL_RE = re.compile(r"\d+(?:\.\d+)+")
_MULTI_SENTENCE_RE = re.compile(r"[.!?][\"')\]]*\s+\S")


class BulletVerificationResult(BaseModel):
    accepted: bool
    text: str
    claim_status: ClaimStatus
    bold_spans: List[str] = Field(default_factory=list)
    unverified_tools: List[str] = Field(default_factory=list)
    violations: List[str] = Field(default_factory=list)
    warning: Optional[str] = None


def _sanitize_bullet_text(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"\s*\u2014\s*", ", ", text)
    cleaned = cleaned.replace("\u2013", "-")
    return " ".join(cleaned.split())


def _is_multi_sentence(text: str) -> bool:
    masked = _DOTTED_TECH_RE.sub(lambda m: m.group(0).replace(".", "_"), text)
    masked = _VERSION_RE.sub(lambda m: m.group(0).replace(".", "_"), masked)
    masked = _DECIMAL_RE.sub(lambda m: m.group(0).replace(".", "_"), masked)
    masked = _DOTTED_ABBREV_RE.sub(lambda m: m.group(0).replace(".", ""), masked)
    masked = _DOTTED_INITIALS_RE.sub(lambda m: m.group(0).replace(".", ""), masked)
    return bool(_MULTI_SENTENCE_RE.search(masked))


def _find_tech_spans(text: str, term: str) -> List[Tuple[int, int]]:
    if not text or not term:
        return []
    if not contains_skill(text, term):
        return []
    escaped = re.escape(term)
    prefix = r"(?<![\w+#.])" if term.startswith(".") else r"(?<![\w+#])"
    suffix = r"(?![\w+#&])" if term == "R" else r"(?![\w+#])"
    flags = 0 if term in _CASE_SENSITIVE_TECH_TERMS else re.IGNORECASE
    spans: List[Tuple[int, int]] = []
    for match in re.finditer(rf"{prefix}{escaped}{suffix}", text, flags):
        if term == "R" and _R_AND_D_FOLLOW_RE.match(text[match.end() :]):
            continue
        spans.append((match.start(), match.end()))
    return spans


def _extract_canonical_techs(text: str) -> Set[str]:
    if not text:
        return set()
    matched_entries: List[Tuple[str, List[Tuple[int, int]]]] = []
    all_spans: List[Tuple[int, int]] = []

    for alias, canonical in _SCAN_TECH_PAIRS:
        spans = _find_tech_spans(text, alias)
        if spans:
            matched_entries.append((canonical, spans))
            all_spans.extend(spans)

    found: Set[str] = set()
    for canonical, spans in matched_entries:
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
            found.add(canonical)
    return found


def detect_unverified_technologies(
    bullet_text: str, evidence_texts: List[str]
) -> List[str]:
    """Return sorted canonical technologies present in bullet_text but not in evidence_texts."""
    bullet_techs = _extract_canonical_techs(bullet_text or "")
    if not bullet_techs:
        return []

    evidence_combined = "\n".join(text for text in evidence_texts if text)
    evidenced_techs = _extract_canonical_techs(evidence_combined)

    # Expand one-way parent implications from evidenced tools (e.g. Spring Boot -> Spring)
    expanded_evidence = set(evidenced_techs)
    for tech in evidenced_techs:
        for implied in _EVIDENCE_IMPLIES.get(tech, ()):
            expanded_evidence.add(implied)

    return sorted(bullet_techs - expanded_evidence)


def has_unfilled_placeholder(text: str) -> bool:
    """Return True if text still contains an unfilled bracketed metric placeholder."""
    if not text:
        return False
    return bool(PLACEHOLDER_METRIC_RE.search(text))


def _normalize_number(token: str) -> str:
    low = token.strip().lower()
    return re.sub(r",(?=\d{3}(?:\D|$))", "", low)


def _inflections(word: str) -> Set[str]:
    low = word.lower()
    if not low:
        return set()
    forms = {low}
    if low in _IRREGULAR_STEMS:
        forms.add(_IRREGULAR_STEMS[low])
    for ending in ("tion", "sion", "ing", "ed", "es", "s"):
        if len(low) > len(ending) + 2 and low.endswith(ending):
            root = low[: -len(ending)]
            forms.add(root)
            forms.add(root + "e")
            if len(root) > 2 and root[-1] == root[-2]:
                forms.add(root[:-1])
    if len(low) > 5 and low.endswith(("ied", "ies")):
        forms.add(low[:-3] + "y")
    return forms


def _extract_number_context(
    text: str,
    match: re.Match,
    all_matches: Sequence[re.Match],
    match_index: int,
) -> Set[str]:
    """Extract inflected non-stopword context tokens adjacent to a number within its clause."""
    left_limit = 0
    prev_num_end: Optional[int] = None
    if match_index > 0:
        prev_num_end = all_matches[match_index - 1].end()
        left_limit = prev_num_end

    right_limit = len(text)
    next_num_start: Optional[int] = None
    if match_index + 1 < len(all_matches):
        next_num_start = all_matches[match_index + 1].start()
        right_limit = next_num_start

    left_segment = text[left_limit : match.start()]
    left_parts = _CLAUSE_SPLIT_RE.split(left_segment)
    left_clause = left_parts[-1]
    left_hit_prev_num = prev_num_end is not None and len(left_parts) == 1

    right_segment = text[match.end() : right_limit]
    right_parts = _CLAUSE_SPLIT_RE.split(right_segment)
    right_clause = right_parts[0]
    right_hit_next_num = next_num_start is not None and len(right_parts) == 1

    left_words = [
        w.lower() for w in _WORD_RE.findall(left_clause) if w.lower() not in _STOPWORDS
    ]
    right_words = [
        w.lower() for w in _WORD_RE.findall(right_clause) if w.lower() not in _STOPWORDS
    ]

    if left_hit_prev_num and left_words:
        # Take only the portion closer to this number so adjacent numbers do not share middle words.
        take_left = max(1, len(left_words) // 2) if len(left_words) >= 2 else 1
        selected_left = left_words[-min(2, take_left) :]
    else:
        selected_left = left_words[-2:]

    if right_hit_next_num and right_words:
        take_right = max(1, (len(right_words) + 1) // 2) if len(right_words) >= 2 else 1
        selected_right = right_words[: min(2, take_right)]
    else:
        selected_right = right_words[:2]

    context: Set[str] = set()
    for word in selected_left + selected_right:
        context.update(_inflections(word))
    return context


def _figures_stay_with_claims(
    bullet_text: str,
    bullet_matches: Sequence[re.Match],
    source_texts: Sequence[str],
    verified_numbers: Set[str],
) -> bool:
    """Verify each verified figure keeps overlapping adjacent context with a source fact occurrence."""
    source_contexts: Dict[str, List[Set[str]]] = {}
    for src in source_texts:
        src_matches = list(NUMBER_RE.finditer(src))
        for idx, src_match in enumerate(src_matches):
            norm = _normalize_number(src_match.group(0))
            if norm not in verified_numbers:
                continue
            ctx = _extract_number_context(src, src_match, src_matches, idx)
            source_contexts.setdefault(norm, []).append(ctx)

    for idx, b_match in enumerate(bullet_matches):
        norm = _normalize_number(b_match.group(0))
        if norm not in verified_numbers:
            continue
        candidate_contexts = source_contexts.get(norm, [])
        if not candidate_contexts:
            return False
        bullet_ctx = _extract_number_context(bullet_text, b_match, bullet_matches, idx)
        # If source has no context words at all (bare number fact), do not false-reject.
        if any(not src_ctx for src_ctx in candidate_contexts):
            continue
        if not any(bullet_ctx & src_ctx for src_ctx in candidate_contexts):
            return False

    return True


def _qualifier_present(text: str, phrase: str) -> bool:
    pattern = r"(?<!\w)" + re.escape(phrase) + r"(?!\w)"
    return bool(re.search(pattern, text, re.IGNORECASE))


def _qualifier_polarity_changed(evidence_text: str, bullet_text: str) -> bool:
    evidence_presence = {
        phrase: _qualifier_present(evidence_text, phrase) for phrase in QUALIFIER_PHRASES
    }
    bullet_presence = {
        phrase: _qualifier_present(bullet_text, phrase) for phrase in QUALIFIER_PHRASES
    }

    for phrase in _POLARITY_QUALIFIERS:
        if evidence_presence[phrase] != bullet_presence[phrase]:
            return True

    for low_bound, high_bound in _OPPOSITE_BOUND_PAIRS:
        if (
            evidence_presence[low_bound]
            and not bullet_presence[low_bound]
            and bullet_presence[high_bound]
            and not evidence_presence[high_bound]
        ):
            return True
        if (
            evidence_presence[high_bound]
            and not bullet_presence[high_bound]
            and bullet_presence[low_bound]
            and not evidence_presence[low_bound]
        ):
            return True

    return False


def _filter_bold_spans(text: str, bold_spans: Sequence[str]) -> List[str]:
    result: List[str] = []
    seen: Set[str] = set()
    for raw_span in bold_spans:
        if not isinstance(raw_span, str):
            continue
        span = _sanitize_bullet_text(raw_span)
        if not span or span in seen:
            continue
        if span in text:
            seen.add(span)
            result.append(span)
            if len(result) >= MAX_BOLD_SPANS:
                break
    return result


def verify_draft_bullet(
    text: str,
    *,
    fact_ids: List[str],
    entry_id: Optional[str],
    snapshot: ApprovedVaultSnapshot,
    is_summary: bool = False,
    requested_status: Optional[ClaimStatus] = None,
    bold_spans: Sequence[str] = (),
) -> BulletVerificationResult:
    """Deterministically verify a drafted resume bullet against approved vault facts."""
    _ = is_summary  # Preserved in signature for caller parity; ownership rules still apply.
    clean_text = _sanitize_bullet_text(text or "")
    violations: List[str] = []
    warnings: List[str] = []

    # Rule A: Empty, length <= 300, and single-sentence check
    if not clean_text:
        violations.append("Bullet text cannot be empty.")
    else:
        if len(clean_text) > MAX_BULLET_CHARS:
            violations.append(
                f"Bullet exceeds maximum length of {MAX_BULLET_CHARS} characters."
            )
        if _is_multi_sentence(clean_text):
            violations.append("Bullet must be a single sentence.")

    # Rule B: Fact ownership lock
    dedup_fact_ids = list(
        dict.fromkeys(fid.strip() for fid in fact_ids if isinstance(fid, str) and fid.strip())
    )
    facts_by_id: Dict[str, ApprovedVaultFact] = {
        fact.fact_id: fact for fact in snapshot.facts
    }
    cited_facts: List[ApprovedVaultFact] = []
    ownership_ok = True

    if not dedup_fact_ids:
        ownership_ok = False
        violations.append("Bullet must cite at least one approved vault fact.")
    else:
        for fid in dedup_fact_ids:
            fact = facts_by_id.get(fid)
            if fact is None:
                ownership_ok = False
                violations.append("Cited fact does not belong to this entry.")
                break
            allowed = fact.entry_id == entry_id or (
                fact.entry_id is None and fact.kind in {"skill", "tool"}
            )
            if not allowed:
                ownership_ok = False
                violations.append("Cited fact does not belong to this entry.")
                break
            cited_facts.append(fact)

    filtered_bold = _filter_bold_spans(clean_text, bold_spans)

    if violations or not ownership_ok:
        return BulletVerificationResult(
            accepted=False,
            text=clean_text,
            claim_status="UNVERIFIED_SKILL",
            bold_spans=filtered_bold,
            unverified_tools=[],
            violations=violations,
            warning=None,
        )

    cited_texts = [_sanitize_bullet_text(fact.value_text) for fact in cited_facts]
    evidence_combined = "\n".join(cited_texts)

    # Rule C: Qualifier polarity lock
    if _qualifier_polarity_changed(evidence_combined, clean_text):
        violations.append("Qualifier polarity changed from cited vault facts.")

    # Rule D: Placeholders, concrete numbers, and metric-swap adjacency check
    has_placeholder = has_unfilled_placeholder(clean_text)
    if has_placeholder:
        warnings.append("Replace placeholder metrics with verified numbers before export.")

    text_without_placeholders = PLACEHOLDER_METRIC_RE.sub(" ", clean_text)
    bullet_num_matches = list(NUMBER_RE.finditer(text_without_placeholders))
    bullet_nums = Counter(
        _normalize_number(match.group(0)) for match in bullet_num_matches
    )
    evidence_nums = Counter(
        _normalize_number(match.group(0))
        for match in NUMBER_RE.finditer(evidence_combined)
    )

    has_unverified_metric = bool(bullet_nums - evidence_nums)
    if has_unverified_metric:
        warnings.append("Unverified metric not found in cited vault facts.")

    verified_num_set = set(bullet_nums.keys()) & set(evidence_nums.keys())
    metric_swapped = False
    if len(verified_num_set) >= 2:
        if not _figures_stay_with_claims(
            text_without_placeholders,
            bullet_num_matches,
            cited_texts,
            verified_num_set,
        ):
            metric_swapped = True
            violations.append("Metric figure was swapped away from its source claim.")

    # Rule E: Tool/technology hallucination detector scoped to cited + same-entry evidence
    entry_evidence: List[str] = list(cited_texts)
    if entry_id is not None:
        for fact in snapshot.facts:
            if fact.entry_id == entry_id:
                entry_evidence.append(fact.value_text)
        for entry in snapshot.entries:
            if entry.id == entry_id:
                if entry.title:
                    entry_evidence.append(entry.title)
                if entry.organization:
                    entry_evidence.append(entry.organization)

    unverified_tools = detect_unverified_technologies(clean_text, entry_evidence)
    if unverified_tools:
        warnings.append(
            f"Unverified technologies not evidenced in this entry: {', '.join(unverified_tools)}."
        )

    accepted = len(violations) == 0

    # Rule F: Final calibrated claim status
    claim_status: ClaimStatus
    if unverified_tools:
        claim_status = "UNVERIFIED_SKILL"
    elif has_placeholder or has_unverified_metric or metric_swapped:
        claim_status = "UNVERIFIED_METRIC"
    elif not accepted:
        claim_status = "UNVERIFIED_SKILL"
    elif requested_status in {"VERIFIED", "VERIFIED_DERIVED_METRIC"}:
        claim_status = requested_status
    else:
        claim_status = "VERIFIED"

    warning_text = " ".join(warnings) if warnings else None

    return BulletVerificationResult(
        accepted=accepted,
        text=clean_text,
        claim_status=claim_status,
        bold_spans=filtered_bold,
        unverified_tools=unverified_tools,
        violations=violations,
        warning=warning_text,
    )


def check_export_readiness(draft: TailoredDraft) -> ExportReadiness:
    """Enforce the BulletCraft export gate across all work, project, and education bullets."""
    blocking_bullet_ids: List[str] = []
    seen_blocking: Set[str] = set()
    reasons: List[str] = []

    section_entries = (
        ("work", draft.sections.work),
        ("projects", draft.sections.projects),
        ("education", draft.sections.education),
    )

    for section_name, entries in section_entries:
        for entry in entries:
            if section_name == "projects":
                if (entry.start_date or "").strip() or (entry.end_date or "").strip():
                    label = (entry.title or entry.entry_id or "Project").strip()
                    reasons.append(f"Project '{label}' must not include dates.")

            for bullet in entry.bullets:
                if has_unfilled_placeholder(bullet.text):
                    if bullet.id not in seen_blocking:
                        seen_blocking.add(bullet.id)
                        blocking_bullet_ids.append(bullet.id)
                    reasons.append(
                        f"Bullet '{bullet.id}' contains an unfilled metric placeholder."
                    )

                if (
                    bullet.claim_status in {"UNVERIFIED_SKILL", "UNVERIFIED_METRIC"}
                    and not bullet.user_confirmed
                ):
                    if bullet.id not in seen_blocking:
                        seen_blocking.add(bullet.id)
                        blocking_bullet_ids.append(bullet.id)
                    reasons.append(
                        f"Bullet '{bullet.id}' has unconfirmed {bullet.claim_status} claim."
                    )

    return ExportReadiness(
        ready=len(reasons) == 0,
        blocking_bullet_ids=blocking_bullet_ids,
        reasons=reasons,
    )
