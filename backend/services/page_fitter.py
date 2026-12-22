from dataclasses import dataclass
import math
from typing import Callable, List, Optional, Sequence, Set, Tuple

from backend.models_tailor import (
    DraftBullet,
    DraftSectionEntry,
    DraftSections,
    ExportReadiness,
    TailoredDraft,
    TemplateId,
)
from backend.models_vault import ApprovedVaultSnapshot, VaultContactProfile
from backend.services.bulletcraft import check_export_readiness
from backend.services.docx_builder import (
    _clean_text,
    _format_date_range,
    _prepare_safe_hyperlink_url,
    _visible_bullets,
    build_resume_docx,
)
from backend.services.pdf_renderer import (
    LibreOfficeUnavailableError,
    PdfLayoutMetrics,
    PdfRenderResult,
    render_docx_to_pdf,
)
from backend.services.resume_templates import (
    LayoutParams,
    TemplateSpec,
    get_template_spec,
)

TARGET_MIN_FILL_RATIO = 0.85
EXPAND_HINT_THRESHOLD = 0.82
MAX_FIT_PASSES = 6

_US_LETTER_HEIGHT_PT = 792.0
_LINE_HEIGHT_MULTIPLIER = 1.15
_BULLET_INDENT_PT = 0.18 * 72.0
_SERIF_FONT_FAMILIES = frozenset(
    {
        "georgia",
        "times new roman",
        "liberation serif",
        "garamond",
        "cambria",
        "palatino",
    }
)
_EXPANDABLE_VAULT_KINDS = frozenset({"project", "work", "internship"})


class ExportBlockedError(ValueError):
    """Raised when a TailoredDraft fails the BulletCraft export readiness gate."""

    def __init__(self, readiness: ExportReadiness) -> None:
        self.readiness = readiness
        reasons = readiness.reasons or ["Draft failed export readiness checks."]
        summary = "; ".join(reasons)
        super().__init__(f"Export blocked by BulletCraft readiness gate: {summary}")


@dataclass(frozen=True)
class FitRenderResult:
    docx_bytes: bytes
    pdf_bytes: Optional[bytes]
    template_id: TemplateId
    page_count: int
    fill_ratio: float
    pdf_available: bool
    estimated_only: bool
    layout_params: LayoutParams
    adjustments: List[str]
    trimmed_bullet_ids: List[str]
    can_expand_from_vault: bool
    suggested_vault_entry_ids: List[str]


@dataclass(frozen=True)
class _PassSnapshot:
    docx_bytes: bytes
    pdf_bytes: Optional[bytes]
    metrics: PdfLayoutMetrics
    layout: LayoutParams


def has_renderable_content(sections: DraftSections) -> bool:
    """Return True if sections contain at least one renderable skill group or entry."""
    for group in sections.skills:
        if any(_clean_text(skill) for skill in group.skills):
            return True

    for entries in (sections.work, sections.projects):
        for entry in entries:
            has_visible_bullet = any(_clean_text(bullet.text) for bullet in entry.bullets)
            if entry.bullets and not has_visible_bullet:
                continue
            if _clean_text(entry.title) or _clean_text(entry.organization) or has_visible_bullet:
                return True

    for entry in sections.education:
        has_visible_bullet = any(_clean_text(bullet.text) for bullet in entry.bullets)
        if _clean_text(entry.title) or _clean_text(entry.organization) or has_visible_bullet:
            return True

    return False


def _glyph_width_factor(spec: TemplateSpec) -> float:
    if (
        spec.font_family.strip().lower() in _SERIF_FONT_FAMILIES
        or "serif" in spec.linux_fallback_font.strip().lower()
    ):
        return 0.50
    return 0.48


def _estimate_wrapped_lines(
    text: str,
    font_pt: float,
    avail_width_pt: float,
    glyph_factor: float,
) -> int:
    cleaned = _clean_text(text)
    if not cleaned:
        return 0

    avg_char_width = max(1.0, glyph_factor * font_pt)
    chars_per_line = max(1, int(avail_width_pt / avg_char_width))
    words = cleaned.split()
    if not words:
        return 0

    lines = 1
    current_len = 0
    for word in words:
        word_len = len(word)
        if current_len == 0:
            if word_len > chars_per_line:
                lines += math.ceil(word_len / chars_per_line) - 1
                rem = word_len % chars_per_line
                current_len = rem if rem else chars_per_line
            else:
                current_len = word_len
        elif current_len + 1 + word_len <= chars_per_line:
            current_len += 1 + word_len
        else:
            lines += 1
            if word_len > chars_per_line:
                lines += math.ceil(word_len / chars_per_line) - 1
                rem = word_len % chars_per_line
                current_len = rem if rem else chars_per_line
            else:
                current_len = word_len
    return lines


def _count_non_ws(text: str) -> int:
    return sum(1 for ch in text if not ch.isspace())


def _paragraph_height_pt(
    lines: int,
    *,
    font_pt: float,
    line_spacing: float,
    space_before_pt: float,
    space_after_pt: float,
    border_extra_pt: float = 0.0,
) -> float:
    if lines <= 0:
        return 0.0
    return (
        space_before_pt
        + (lines * font_pt * _LINE_HEIGHT_MULTIPLIER * line_spacing)
        + space_after_pt
        + border_extra_pt
    )


def estimate_layout_metrics(
    draft_sections: DraftSections,
    contact_profile: VaultContactProfile,
    spec: TemplateSpec,
    layout: LayoutParams,
    hidden_bullet_ids: Optional[Set[str]] = None,
) -> PdfLayoutMetrics:
    """Deterministic US Letter layout height estimator calibrated to docx_builder."""
    hidden_ids = set(hidden_bullet_ids) if hidden_bullet_ids else set()
    glyph_factor = _glyph_width_factor(spec)
    content_width_pt = max(72.0, layout.content_width_in * 72.0)
    bullet_width_pt = max(72.0, content_width_pt - _BULLET_INDENT_PT)

    total_pt = 0.0
    text_char_count = 0

    # Header block (name + contact bar)
    full_name = _clean_text(contact_profile.full_name)
    contact_parts: List[str] = []
    for text_val in (
        _clean_text(contact_profile.phone),
        _clean_text(contact_profile.email),
        _clean_text(contact_profile.location),
    ):
        if text_val:
            contact_parts.append(text_val)

    for label, raw_url in (
        ("LinkedIn", contact_profile.linkedin_url),
        ("GitHub", contact_profile.github_url),
        ("Portfolio", contact_profile.portfolio_url),
    ):
        if _prepare_safe_hyperlink_url(raw_url):
            contact_parts.append(label)

    header_border_pt = (3.0 + spec.heading_border_sz / 8.0) if spec.header_bottom_rule else 0.0
    if full_name:
        name_lines = _estimate_wrapped_lines(
            full_name, layout.name_font_pt, content_width_pt, glyph_factor
        )
        text_char_count += _count_non_ws(full_name)
        total_pt += _paragraph_height_pt(
            name_lines,
            font_pt=layout.name_font_pt,
            line_spacing=1.0,
            space_before_pt=0.0,
            space_after_pt=2.0,
            border_extra_pt=header_border_pt if not contact_parts else 0.0,
        )

    if contact_parts:
        contact_line = " | ".join(contact_parts)
        contact_lines = _estimate_wrapped_lines(
            contact_line, layout.contact_font_pt, content_width_pt, glyph_factor
        )
        text_char_count += _count_non_ws(contact_line)
        total_pt += _paragraph_height_pt(
            contact_lines,
            font_pt=layout.contact_font_pt,
            line_spacing=1.05,
            space_before_pt=0.0,
            space_after_pt=4.0 if spec.header_bottom_rule else 2.0,
            border_extra_pt=header_border_pt,
        )

    heading_border_pt = 2.0 + (spec.heading_border_sz / 8.0)

    def _add_heading(section_key: str) -> None:
        nonlocal total_pt, text_char_count
        title = _clean_text(spec.section_titles.get(section_key, section_key.title()))
        if spec.heading_uppercase:
            title = title.upper()
        lines = _estimate_wrapped_lines(
            title, layout.heading_font_pt, content_width_pt, glyph_factor
        )
        text_char_count += _count_non_ws(title)
        total_pt += _paragraph_height_pt(
            lines,
            font_pt=layout.heading_font_pt,
            line_spacing=1.0,
            space_before_pt=layout.section_space_before_pt,
            space_after_pt=layout.section_space_after_pt,
            border_extra_pt=heading_border_pt,
        )

    def _add_bullets(bullets: Sequence[DraftBullet]) -> None:
        nonlocal total_pt, text_char_count
        for bullet in bullets:
            clean_bullet = _clean_text(bullet.text)
            if not clean_bullet:
                continue
            lines = _estimate_wrapped_lines(
                clean_bullet, layout.body_font_pt, bullet_width_pt, glyph_factor
            )
            text_char_count += _count_non_ws(clean_bullet)
            total_pt += _paragraph_height_pt(
                lines,
                font_pt=layout.body_font_pt,
                line_spacing=layout.line_spacing,
                space_before_pt=0.0,
                space_after_pt=layout.bullet_space_after_pt,
            )

    org_sep = " | " if spec.header_alignment == "left" else ", "

    for section_key in spec.section_order:
        if section_key == "skills":
            visible_groups: List[Tuple[str, List[str]]] = []
            for group in draft_sections.skills:
                category = _clean_text(group.category)
                skills = [_clean_text(s) for s in group.skills if _clean_text(s)]
                if skills:
                    visible_groups.append((category, skills))
            if not visible_groups:
                continue
            _add_heading("skills")
            for category, skills in visible_groups:
                skill_line = f"{category}: {', '.join(skills)}" if category else ", ".join(skills)
                lines = _estimate_wrapped_lines(
                    skill_line, layout.body_font_pt, content_width_pt, glyph_factor
                )
                text_char_count += _count_non_ws(skill_line)
                total_pt += _paragraph_height_pt(
                    lines,
                    font_pt=layout.body_font_pt,
                    line_spacing=layout.line_spacing,
                    space_before_pt=0.0,
                    space_after_pt=layout.bullet_space_after_pt,
                )

        elif section_key == "work":
            visible_work: List[Tuple[DraftSectionEntry, List[DraftBullet]]] = []
            for entry in draft_sections.work:
                bullets = _visible_bullets(entry, hidden_ids)
                if entry.bullets and not bullets:
                    continue
                if not (_clean_text(entry.title) or _clean_text(entry.organization) or bullets):
                    continue
                visible_work.append((entry, bullets))
            if not visible_work:
                continue
            _add_heading("work")
            for entry, bullets in visible_work:
                title = _clean_text(entry.title)
                organization = _clean_text(entry.organization)
                location = _clean_text(entry.location)
                date_str = _format_date_range(entry.start_date, entry.end_date, entry.is_current)

                left_parts: List[str] = []
                if title:
                    left_parts.append(title)
                if organization:
                    left_parts.append(f"{org_sep if title else ''}{organization}")
                if location:
                    left_parts.append(f"{', ' if (title or organization) else ''}{location}")
                header_text = "".join(left_parts)
                if date_str:
                    header_text = f"{header_text}    {date_str}".strip()
                lines = max(
                    1,
                    _estimate_wrapped_lines(
                        header_text, layout.body_font_pt, content_width_pt, glyph_factor
                    ),
                )
                text_char_count += _count_non_ws(header_text)
                total_pt += _paragraph_height_pt(
                    lines,
                    font_pt=layout.body_font_pt,
                    line_spacing=layout.line_spacing,
                    space_before_pt=layout.entry_space_before_pt,
                    space_after_pt=layout.entry_space_after_pt,
                )
                _add_bullets(bullets)

        elif section_key == "education":
            visible_edu: List[Tuple[DraftSectionEntry, List[DraftBullet]]] = []
            for entry in draft_sections.education:
                bullets = _visible_bullets(entry, hidden_ids)
                if not (_clean_text(entry.title) or _clean_text(entry.organization) or bullets):
                    continue
                visible_edu.append((entry, bullets))
            if not visible_edu:
                continue
            _add_heading("education")
            for entry, bullets in visible_edu:
                organization = _clean_text(entry.organization)
                title = _clean_text(entry.title)
                location = _clean_text(entry.location)
                date_str = _format_date_range(entry.start_date, entry.end_date, entry.is_current)

                primary = organization or title
                secondary = title if organization else ""
                left_parts = []
                if primary:
                    left_parts.append(primary)
                if secondary:
                    left_parts.append(f", {secondary}")
                if location:
                    left_parts.append(f"{', ' if (primary or secondary) else ''}{location}")
                header_text = "".join(left_parts)
                if date_str:
                    header_text = f"{header_text}    {date_str}".strip()
                lines = max(
                    1,
                    _estimate_wrapped_lines(
                        header_text, layout.body_font_pt, content_width_pt, glyph_factor
                    ),
                )
                text_char_count += _count_non_ws(header_text)
                total_pt += _paragraph_height_pt(
                    lines,
                    font_pt=layout.body_font_pt,
                    line_spacing=layout.line_spacing,
                    space_before_pt=layout.entry_space_before_pt,
                    space_after_pt=layout.entry_space_after_pt,
                )
                _add_bullets(bullets)

        elif section_key == "projects":
            visible_projects: List[Tuple[DraftSectionEntry, List[DraftBullet]]] = []
            for entry in draft_sections.projects:
                bullets = _visible_bullets(entry, hidden_ids)
                if entry.bullets and not bullets:
                    continue
                if not (_clean_text(entry.title) or _clean_text(entry.organization) or bullets):
                    continue
                visible_projects.append((entry, bullets))
            if not visible_projects:
                continue
            _add_heading("projects")
            for entry, bullets in visible_projects:
                # Project dates are never rendered.
                title = _clean_text(entry.title)
                organization = _clean_text(entry.organization)
                left_parts = []
                if title:
                    left_parts.append(title)
                if organization:
                    left_parts.append(f"{', ' if title else ''}{organization}")
                if _prepare_safe_hyperlink_url(entry.project_url):
                    left_parts.append(f"{' | ' if (title or organization) else ''}Link")
                header_text = "".join(left_parts)
                lines = max(
                    1,
                    _estimate_wrapped_lines(
                        header_text, layout.body_font_pt, content_width_pt, glyph_factor
                    ),
                )
                text_char_count += _count_non_ws(header_text)
                total_pt += _paragraph_height_pt(
                    lines,
                    font_pt=layout.body_font_pt,
                    line_spacing=layout.line_spacing,
                    space_before_pt=layout.entry_space_before_pt,
                    space_after_pt=layout.entry_space_after_pt,
                )
                _add_bullets(bullets)

    top_edge = _US_LETTER_HEIGHT_PT - (layout.margin_top_in * 72.0)
    bottom_edge = layout.margin_bottom_in * 72.0
    printable_height = max(1.0, top_edge - bottom_edge)

    if total_pt <= 0.0:
        return PdfLayoutMetrics(
            page_count=1,
            fill_ratio=0.0,
            min_y_pt=round(top_edge, 4),
            max_y_pt=round(top_edge, 4),
            page_height_pt=_US_LETTER_HEIGHT_PT,
            text_char_count=text_char_count,
        )

    page_count = max(1, math.ceil(total_pt / printable_height))
    fill_ratio = 1.0 if page_count > 1 else round(min(1.0, total_pt / printable_height), 4)
    min_y_pt = round(max(bottom_edge, top_edge - min(total_pt, printable_height)), 4)

    return PdfLayoutMetrics(
        page_count=page_count,
        fill_ratio=fill_ratio,
        min_y_pt=min_y_pt,
        max_y_pt=round(top_edge, 4),
        page_height_pt=_US_LETTER_HEIGHT_PT,
        text_char_count=text_char_count,
    )


def _pick_next_trimmable_bullet(
    sections: DraftSections,
    already_hidden: Set[str],
) -> Optional[str]:
    """Select the lowest-priority bullet ID safe to hide without mutating sections.

    Rules:
    - Never trims a bullet with is_summary == True.
    - Never reduces an entry below 1 visible bullet.
    - Section priority: projects -> work -> education.
    - Within a section, prefers entries with the most visible bullets, breaking ties
      toward later (older) entries, and trims that entry's last non-summary bullet.
    """
    for entries in (sections.projects, sections.work, sections.education):
        best_rank: Optional[Tuple[int, int]] = None
        best_bullet_id: Optional[str] = None

        for entry_idx, entry in enumerate(entries):
            visible = _visible_bullets(entry, already_hidden)
            if len(visible) < 2:
                continue

            candidate_id: Optional[str] = None
            for bullet in reversed(visible):
                if bullet.is_summary:
                    continue
                if sum(1 for other in visible if other.id != bullet.id) >= 1:
                    candidate_id = bullet.id
                    break

            if candidate_id is None:
                continue

            rank = (len(visible), entry_idx)
            if best_rank is None or rank > best_rank:
                best_rank = rank
                best_bullet_id = candidate_id

        if best_bullet_id is not None:
            return best_bullet_id

    return None


def _find_unused_vault_entries(
    sections: DraftSections,
    vault_snapshot: Optional[ApprovedVaultSnapshot],
) -> List[str]:
    """Return approved project/work/internship entry IDs with >=1 fact not in the draft."""
    if vault_snapshot is None:
        return []

    included_ids: Set[str] = {entry.entry_id for entry in sections.work} | {
        entry.entry_id for entry in sections.projects
    }
    entry_ids_with_facts: Set[str] = {
        fact.entry_id
        for fact in vault_snapshot.facts
        if fact.entry_id and _clean_text(fact.value_text)
    }

    unused: List[str] = []
    seen: Set[str] = set()
    for entry in vault_snapshot.entries:
        if entry.kind not in _EXPANDABLE_VAULT_KINDS:
            continue
        if entry.id in included_ids or entry.id in seen:
            continue
        if entry.id not in entry_ids_with_facts:
            continue
        seen.add(entry.id)
        unused.append(entry.id)

    return unused


def _default_pdf_renderer(
    docx_bytes: bytes,
    margin_top_in: float,
    margin_bottom_in: float,
) -> PdfRenderResult:
    return render_docx_to_pdf(
        docx_bytes,
        margin_top_in=margin_top_in,
        margin_bottom_in=margin_bottom_in,
    )


def fit_and_render_resume(
    draft: TailoredDraft,
    contact_profile: VaultContactProfile,
    *,
    template_id: Optional[TemplateId] = None,
    vault_snapshot: Optional[ApprovedVaultSnapshot] = None,
    pdf_renderer: Optional[Callable[[bytes, float, float], PdfRenderResult]] = None,
) -> FitRenderResult:
    """Enforce BulletCraft Export Gate and adaptively fit a resume onto 1 US Letter page."""
    # 1. Hard BulletCraft Export Gate
    readiness = check_export_readiness(draft)
    if not readiness.ready:
        raise ExportBlockedError(readiness)

    if not has_renderable_content(draft.sections):
        raise ValueError("Draft has no renderable resume content to export.")

    # 2. Resolve template specification
    effective_template_id: TemplateId = template_id or draft.template_id
    spec = get_template_spec(effective_template_id)

    # 3. Renderer / measurement state (falls back ONLY on LibreOfficeUnavailableError)
    renderer = pdf_renderer if pdf_renderer is not None else _default_pdf_renderer
    estimated_only = False
    pdf_available = True

    def _build_and_measure(
        layout: LayoutParams,
        hidden_ids: Set[str],
    ) -> _PassSnapshot:
        nonlocal estimated_only, pdf_available
        docx_bytes = build_resume_docx(
            draft.sections,
            contact_profile,
            template_id=effective_template_id,
            layout_override=layout,
            hidden_bullet_ids=hidden_ids if hidden_ids else None,
        )
        if not estimated_only:
            try:
                rendered = renderer(docx_bytes, layout.margin_top_in, layout.margin_bottom_in)
                return _PassSnapshot(
                    docx_bytes=docx_bytes,
                    pdf_bytes=rendered.pdf_bytes,
                    metrics=rendered.metrics,
                    layout=layout,
                )
            except LibreOfficeUnavailableError:
                estimated_only = True
                pdf_available = False

        metrics = estimate_layout_metrics(
            draft.sections,
            contact_profile,
            spec,
            layout,
            hidden_bullet_ids=hidden_ids if hidden_ids else None,
        )
        return _PassSnapshot(
            docx_bytes=docx_bytes,
            pdf_bytes=None,
            metrics=metrics,
            layout=layout,
        )

    hidden_bullet_ids: Set[str] = set()
    trimmed_bullet_ids: List[str] = []
    adjustments: List[str] = []
    passes_used = 0

    # 4. Pass 0: Baseline render at template defaults
    layout = spec.default_layout
    current = _build_and_measure(layout, hidden_bullet_ids)

    # 5. Overflow Loop (page_count > 1, bounded by MAX_FIT_PASSES)
    if current.metrics.page_count > 1 and passes_used < MAX_FIT_PASSES:
        # Pass 1: Tighten spacing + top/bottom margins
        tightened_layout = layout.with_updates(
            bullet_space_after_pt=min(layout.bullet_space_after_pt, 1.0),
            section_space_before_pt=min(layout.section_space_before_pt, 4.0),
            section_space_after_pt=min(layout.section_space_after_pt, 1.5),
            entry_space_before_pt=min(layout.entry_space_before_pt, 2.0),
            entry_space_after_pt=min(layout.entry_space_after_pt, 0.5),
            line_spacing=min(layout.line_spacing, 1.03),
            margin_top_in=min(layout.margin_top_in, 0.24),
            margin_bottom_in=min(layout.margin_bottom_in, 0.24),
        )
        layout = tightened_layout
        current = _build_and_measure(layout, hidden_bullet_ids)
        passes_used += 1
        adjustments.append("tightened_spacing")

        # Pass 2 & Pass 3: Step font sizes down gently (floor 9.2pt body)
        font_steps = 0
        while (
            current.metrics.page_count > 1
            and font_steps < 2
            and passes_used < MAX_FIT_PASSES
        ):
            new_body = round(max(9.2, layout.body_font_pt - 0.4), 2)
            new_heading = round(max(new_body, layout.heading_font_pt - 0.3), 2)
            new_contact = round(max(8.8, layout.contact_font_pt - 0.3), 2)
            new_name = round(max(13.5, layout.name_font_pt - 0.5), 2)

            next_layout = layout.with_updates(
                body_font_pt=new_body,
                heading_font_pt=new_heading,
                contact_font_pt=new_contact,
                name_font_pt=new_name,
            )
            if next_layout == layout:
                break

            layout = next_layout
            current = _build_and_measure(layout, hidden_bullet_ids)
            passes_used += 1
            font_steps += 1
            adjustments.append(f"font_step_down:{new_body:.1f}pt")

        # Pass 4..N: Trim lowest-priority non-summary bullets without mutating draft
        trim_pass_idx = 0
        while current.metrics.page_count > 1 and passes_used < MAX_FIT_PASSES:
            batch_limit = 2 if (current.metrics.page_count >= 3 or trim_pass_idx >= 1) else 1
            newly_trimmed: List[str] = []
            for _ in range(batch_limit):
                next_bullet_id = _pick_next_trimmable_bullet(
                    draft.sections, hidden_bullet_ids
                )
                if next_bullet_id is None:
                    break
                hidden_bullet_ids.add(next_bullet_id)
                trimmed_bullet_ids.append(next_bullet_id)
                newly_trimmed.append(next_bullet_id)
                adjustments.append(f"trimmed_bullet:{next_bullet_id}")

            if not newly_trimmed:
                break

            current = _build_and_measure(layout, hidden_bullet_ids)
            passes_used += 1
            trim_pass_idx += 1

    # 6. Underfill Loop (page_count == 1 and fill_ratio < TARGET_MIN_FILL_RATIO)
    if (
        current.metrics.page_count == 1
        and current.metrics.fill_ratio < TARGET_MIN_FILL_RATIO
        and passes_used < MAX_FIT_PASSES
    ):
        best = current

        # Step E1: Moderate breathing room
        e1_layout = best.layout.with_updates(
            margin_top_in=round(min(0.40, best.layout.margin_top_in + 0.08), 4),
            margin_bottom_in=round(min(0.40, best.layout.margin_bottom_in + 0.08), 4),
            section_space_before_pt=round(
                min(8.5, best.layout.section_space_before_pt + 2.0), 2
            ),
            entry_space_before_pt=round(
                min(5.0, best.layout.entry_space_before_pt + 1.5), 2
            ),
            bullet_space_after_pt=round(
                min(3.5, best.layout.bullet_space_after_pt + 1.0), 2
            ),
            line_spacing=round(min(1.13, best.layout.line_spacing + 0.04), 3),
        )
        if e1_layout != best.layout:
            candidate_e1 = _build_and_measure(e1_layout, hidden_bullet_ids)
            passes_used += 1
            if candidate_e1.metrics.page_count == 1:
                best = candidate_e1
                adjustments.append("expanded_whitespace")

                # Step E2: Further breathing room + slight body font lift if still underfilled
                if (
                    best.metrics.fill_ratio < TARGET_MIN_FILL_RATIO
                    and passes_used < MAX_FIT_PASSES
                ):
                    new_body_pt = round(
                        min(11.0, spec.default_layout.body_font_pt + 0.5), 2
                    )
                    e2_layout = best.layout.with_updates(
                        margin_top_in=round(
                            min(0.48, best.layout.margin_top_in + 0.08), 4
                        ),
                        margin_bottom_in=round(
                            min(0.48, best.layout.margin_bottom_in + 0.08), 4
                        ),
                        section_space_before_pt=round(
                            min(10.0, best.layout.section_space_before_pt + 1.5), 2
                        ),
                        entry_space_before_pt=round(
                            min(6.0, best.layout.entry_space_before_pt + 1.0), 2
                        ),
                        bullet_space_after_pt=round(
                            min(4.5, best.layout.bullet_space_after_pt + 1.0), 2
                        ),
                        line_spacing=round(
                            min(1.16, best.layout.line_spacing + 0.03), 3
                        ),
                        body_font_pt=new_body_pt,
                        heading_font_pt=round(
                            max(best.layout.heading_font_pt, new_body_pt), 2
                        ),
                    )
                    if e2_layout != best.layout:
                        candidate_e2 = _build_and_measure(e2_layout, hidden_bullet_ids)
                        passes_used += 1
                        if candidate_e2.metrics.page_count == 1:
                            best = candidate_e2
                            adjustments.append("expanded_whitespace_step2")
                        else:
                            # CRITICAL safety guard: revert immediately to last 1-page layout
                            adjustments.append("reverted_expansion_overflow")
            else:
                # CRITICAL safety guard: revert immediately to Pass 0 / best 1-page layout
                adjustments.append("reverted_expansion_overflow")

        current = best

    # 7. Vault expansion hint when underfilled and unused approved entries exist
    suggested_vault_entry_ids = _find_unused_vault_entries(
        draft.sections, vault_snapshot
    )
    can_expand_from_vault = (
        current.metrics.page_count == 1
        and current.metrics.fill_ratio < EXPAND_HINT_THRESHOLD
        and len(suggested_vault_entry_ids) > 0
    )

    return FitRenderResult(
        docx_bytes=current.docx_bytes,
        pdf_bytes=current.pdf_bytes,
        template_id=effective_template_id,
        page_count=current.metrics.page_count,
        fill_ratio=current.metrics.fill_ratio,
        pdf_available=pdf_available,
        estimated_only=estimated_only,
        layout_params=current.layout,
        adjustments=adjustments,
        trimmed_bullet_ids=trimmed_bullet_ids,
        can_expand_from_vault=can_expand_from_vault,
        suggested_vault_entry_ids=suggested_vault_entry_ids,
    )
