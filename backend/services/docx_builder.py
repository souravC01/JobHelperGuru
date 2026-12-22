import io
import re
from typing import List, Optional, Sequence, Set, Tuple
from urllib.parse import quote, urlsplit, urlunsplit

import docx
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

from backend.models_tailor import (
    DraftBullet,
    DraftSectionEntry,
    DraftSections,
    SkillGroup,
    TemplateId,
)
from backend.models_vault import VaultContactProfile
from backend.services.ai_engine import sanitize_dashes
from backend.services.document_parser import normalize_safe_http_url
from backend.services.resume_templates import (
    LayoutParams,
    TemplateSpec,
    get_template_spec,
)

MAX_BOLD_SPANS_PER_BULLET = 4
_XML_ILLEGAL_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean_text(value: Optional[str]) -> str:
    if not value:
        return ""
    cleaned = sanitize_dashes(str(value))
    cleaned = _XML_ILLEGAL_CONTROL_RE.sub("", cleaned)
    cleaned = (
        cleaned.replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\t", " ")
    )
    return cleaned.strip()


def _hex_to_rgb(hex_color: str) -> RGBColor:
    cleaned = hex_color.lstrip("#").strip()
    return RGBColor(
        int(cleaned[0:2], 16),
        int(cleaned[2:4], 16),
        int(cleaned[4:6], 16),
    )


def _set_rfonts(rPr, font_family: str) -> None:
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    rFonts.set(qn("w:ascii"), font_family)
    rFonts.set(qn("w:hAnsi"), font_family)
    rFonts.set(qn("w:cs"), font_family)


def _add_styled_run(
    paragraph,
    text: str,
    *,
    font_family: str,
    size_pt: float,
    color_hex: str,
    bold: bool = False,
    italic: bool = False,
    underline: bool = False,
):
    run = paragraph.add_run(text)
    run.font.name = font_family
    run.font.size = Pt(size_pt)
    run.font.color.rgb = _hex_to_rgb(color_hex)
    run.bold = bold
    run.italic = italic
    run.underline = underline
    rPr = run._r.get_or_add_rPr()
    _set_rfonts(rPr, font_family)
    sz_half_pt = str(int(round(size_pt * 2)))
    szCs = rPr.find(qn("w:szCs"))
    if szCs is None:
        szCs = OxmlElement("w:szCs")
        sz_elem = rPr.find(qn("w:sz"))
        if sz_elem is not None:
            rPr.insert(list(rPr).index(sz_elem) + 1, szCs)
        else:
            rPr.append(szCs)
    szCs.set(qn("w:val"), sz_half_pt)
    return run


_PPR_AFTER_PBDR = frozenset({
    qn("w:shd"),
    qn("w:tabs"),
    qn("w:spacing"),
    qn("w:ind"),
    qn("w:jc"),
})


def _add_bottom_border(
    paragraph,
    *,
    color_hex: str,
    border_sz: int,
    space: int = 2,
) -> None:
    pPr = paragraph._p.get_or_add_pPr()
    existing = pPr.find(qn("w:pBdr"))
    if existing is not None:
        pPr.remove(existing)

    pBdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), str(border_sz))
    bottom.set(qn("w:space"), str(space))
    bottom.set(qn("w:color"), color_hex.lstrip("#").upper())
    pBdr.append(bottom)

    insert_idx = len(pPr)
    for idx, child in enumerate(pPr):
        if child.tag in _PPR_AFTER_PBDR:
            insert_idx = idx
            break
    pPr.insert(insert_idx, pBdr)


def _prepare_safe_hyperlink_url(raw_url: Optional[str]) -> Optional[str]:
    safe_url = normalize_safe_http_url(raw_url)
    if not safe_url:
        return None
    parsed = urlsplit(safe_url)
    safe_netloc = parsed.netloc
    try:
        safe_netloc.encode("ascii")
    except UnicodeEncodeError:
        host = parsed.hostname or ""
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None
        userinfo = ""
        if parsed.username is not None:
            userinfo = quote(parsed.username, safe="!$&'()*+,;=%")
            if parsed.password is not None:
                userinfo += ":" + quote(parsed.password, safe="!$&'()*+,;=%")
            userinfo += "@"
        port = f":{parsed.port}" if parsed.port is not None else ""
        safe_netloc = f"{userinfo}{ascii_host}{port}"

    encoded_path = quote(parsed.path, safe="/:@!$&'()*+,;=-._~%")
    encoded_query = quote(parsed.query, safe="/?:@!$&'()*+,;=-._~%")
    encoded_fragment = quote(parsed.fragment, safe="/?:@!$&'()*+,;=-._~%")
    return urlunsplit((parsed.scheme, safe_netloc, encoded_path, encoded_query, encoded_fragment))


def _add_hyperlink(
    paragraph,
    display_text: str,
    raw_url: str,
    *,
    font_family: str,
    size_pt: float,
    color_hex: str,
    bold: bool = False,
) -> bool:
    encoded_url = _prepare_safe_hyperlink_url(raw_url)
    if not encoded_url:
        return False

    clean_label = _clean_text(display_text)
    if not clean_label:
        return False

    r_id = paragraph.part.relate_to(
        encoded_url,
        RELATIONSHIP_TYPE.HYPERLINK,
        is_external=True,
    )
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    hyperlink.set(qn("w:history"), "1")

    new_run = OxmlElement("w:r")
    rPr = OxmlElement("w:rPr")

    rFonts = OxmlElement("w:rFonts")
    rFonts.set(qn("w:ascii"), font_family)
    rFonts.set(qn("w:hAnsi"), font_family)
    rFonts.set(qn("w:cs"), font_family)
    rPr.append(rFonts)

    if bold:
        rPr.append(OxmlElement("w:b"))

    color = OxmlElement("w:color")
    color.set(qn("w:val"), color_hex.lstrip("#").upper())
    rPr.append(color)

    sz_half_pt = str(int(round(size_pt * 2)))
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), sz_half_pt)
    rPr.append(sz)
    szCs = OxmlElement("w:szCs")
    szCs.set(qn("w:val"), sz_half_pt)
    rPr.append(szCs)

    u = OxmlElement("w:u")
    u.set(qn("w:val"), "single")
    rPr.append(u)

    new_run.append(rPr)

    t = OxmlElement("w:t")
    if clean_label.startswith(" ") or clean_label.endswith(" "):
        t.set(qn("xml:space"), "preserve")
    t.text = clean_label
    new_run.append(t)

    hyperlink.append(new_run)
    paragraph._p.append(hyperlink)
    return True


def _format_date_range(start_date: str, end_date: str, is_current: bool) -> str:
    start = _clean_text(start_date)
    end = "Present" if is_current else _clean_text(end_date)
    if start and end:
        return f"{start} - {end}"
    return start or end


def split_text_with_bold_spans(
    text: str,
    bold_spans: Sequence[str],
    *,
    max_spans: int = MAX_BOLD_SPANS_PER_BULLET,
) -> List[Tuple[str, bool]]:
    """Split text into (segment, is_bold) tuples preserving 100% of text verbatim."""
    if not text:
        return []

    unique_spans: List[Tuple[int, str]] = []
    seen: Set[str] = set()
    for idx, raw_span in enumerate(bold_spans or ()):
        if not isinstance(raw_span, str):
            continue
        candidate = raw_span.strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        unique_spans.append((idx, candidate))

    if not unique_spans or max_spans <= 0:
        return [(text, False)]

    # Prefer longer phrases first so specific spans beat shorter substrings.
    sorted_spans = sorted(unique_spans, key=lambda item: (-len(item[1]), item[0]))

    intervals: List[Tuple[int, int]] = []
    for _, span in sorted_spans:
        if len(intervals) >= max_spans:
            break
        search_from = 0
        while True:
            start = text.find(span, search_from)
            if start == -1:
                break
            end = start + len(span)
            overlaps = any(start < existing_end and existing_start < end for existing_start, existing_end in intervals)
            if not overlaps:
                intervals.append((start, end))
                break
            search_from = start + 1

    if not intervals:
        return [(text, False)]

    intervals.sort(key=lambda pair: pair[0])

    segments: List[Tuple[str, bool]] = []
    cursor = 0
    for start, end in intervals:
        if start > cursor:
            segments.append((text[cursor:start], False))
        segments.append((text[start:end], True))
        cursor = end
    if cursor < len(text):
        segments.append((text[cursor:], False))
    return segments


def _visible_bullets(entry: DraftSectionEntry, hidden_ids: Set[str]) -> List[DraftBullet]:
    return [
        bullet
        for bullet in entry.bullets
        if bullet.id not in hidden_ids and _clean_text(bullet.text)
    ]


def _render_header(
    doc: docx.document.Document,
    contact: VaultContactProfile,
    spec: TemplateSpec,
    layout: LayoutParams,
) -> None:
    alignment = (
        WD_ALIGN_PARAGRAPH.CENTER
        if spec.header_alignment == "center"
        else WD_ALIGN_PARAGRAPH.LEFT
    )

    full_name = _clean_text(contact.full_name)
    name_p = None
    if full_name:
        name_p = doc.add_paragraph()
        name_p.alignment = alignment
        name_p.paragraph_format.space_before = Pt(0)
        name_p.paragraph_format.space_after = Pt(2.0)
        name_p.paragraph_format.line_spacing = 1.0
        name_p.paragraph_format.keep_with_next = True
        _add_styled_run(
            name_p,
            full_name,
            font_family=spec.font_family,
            size_pt=layout.name_font_pt,
            color_hex=spec.accent_color_hex,
            bold=True,
        )

    contact_items: List[Tuple[str, str, Optional[str]]] = []
    for text_val in (
        _clean_text(contact.phone),
        _clean_text(contact.email),
        _clean_text(contact.location),
    ):
        if text_val:
            contact_items.append(("text", text_val, None))

    for label, raw_url in (
        ("LinkedIn", contact.linkedin_url),
        ("GitHub", contact.github_url),
        ("Portfolio", contact.portfolio_url),
    ):
        safe_url = _prepare_safe_hyperlink_url(raw_url)
        if safe_url:
            contact_items.append(("link", label, safe_url))

    if contact_items:
        contact_p = doc.add_paragraph()
        contact_p.alignment = alignment
        contact_p.paragraph_format.space_before = Pt(0)
        contact_p.paragraph_format.space_after = Pt(4.0 if spec.header_bottom_rule else 2.0)
        contact_p.paragraph_format.line_spacing = 1.05

        for idx, (kind, label, url) in enumerate(contact_items):
            if idx > 0:
                _add_styled_run(
                    contact_p,
                    " | ",
                    font_family=spec.font_family,
                    size_pt=layout.contact_font_pt,
                    color_hex=spec.muted_color_hex,
                )
            if kind == "link" and url:
                _add_hyperlink(
                    contact_p,
                    label,
                    url,
                    font_family=spec.font_family,
                    size_pt=layout.contact_font_pt,
                    color_hex=spec.link_color_hex,
                )
            else:
                _add_styled_run(
                    contact_p,
                    label,
                    font_family=spec.font_family,
                    size_pt=layout.contact_font_pt,
                    color_hex=spec.muted_color_hex,
                )

        if spec.header_bottom_rule:
            _add_bottom_border(
                contact_p,
                color_hex=spec.accent_color_hex,
                border_sz=spec.heading_border_sz,
                space=3,
            )
    elif name_p is not None and spec.header_bottom_rule:
        _add_bottom_border(
            name_p,
            color_hex=spec.accent_color_hex,
            border_sz=spec.heading_border_sz,
            space=3,
        )


def _add_section_heading(
    doc: docx.document.Document,
    section_key: str,
    spec: TemplateSpec,
    layout: LayoutParams,
) -> None:
    title = _clean_text(spec.section_titles.get(section_key, section_key.title()))
    if spec.heading_uppercase:
        title = title.upper()

    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(layout.section_space_before_pt)
    p.paragraph_format.space_after = Pt(layout.section_space_after_pt)
    p.paragraph_format.line_spacing = 1.0
    p.paragraph_format.keep_with_next = True

    _add_bottom_border(
        p,
        color_hex=spec.accent_color_hex,
        border_sz=spec.heading_border_sz,
        space=2,
    )
    _add_styled_run(
        p,
        title,
        font_family=spec.font_family,
        size_pt=layout.heading_font_pt,
        color_hex=spec.accent_color_hex,
        bold=True,
    )


def _render_bullets(
    doc: docx.document.Document,
    bullets: Sequence[DraftBullet],
    spec: TemplateSpec,
    layout: LayoutParams,
) -> None:
    for bullet in bullets:
        clean_text = _clean_text(bullet.text)
        if not clean_text:
            continue

        p = doc.add_paragraph()
        p.paragraph_format.left_indent = Inches(0.18)
        p.paragraph_format.first_line_indent = Inches(-0.14)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(layout.bullet_space_after_pt)
        p.paragraph_format.line_spacing = layout.line_spacing

        _add_styled_run(
            p,
            f"{spec.bullet_glyph} ",
            font_family=spec.font_family,
            size_pt=layout.body_font_pt,
            color_hex=spec.body_color_hex,
        )

        clean_spans = [_clean_text(span) for span in (bullet.bold_spans or []) if _clean_text(span)]
        for segment_text, is_bold in split_text_with_bold_spans(clean_text, clean_spans):
            _add_styled_run(
                p,
                segment_text,
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.body_color_hex,
                bold=is_bold,
            )


def _render_skills_section(
    doc: docx.document.Document,
    skill_groups: Sequence[SkillGroup],
    spec: TemplateSpec,
    layout: LayoutParams,
) -> None:
    visible_groups: List[Tuple[str, List[str]]] = []
    for group in skill_groups:
        category = _clean_text(group.category)
        skills = [_clean_text(skill) for skill in group.skills if _clean_text(skill)]
        if skills:
            visible_groups.append((category, skills))

    if not visible_groups:
        return

    _add_section_heading(doc, "skills", spec, layout)
    for category, skills in visible_groups:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(layout.bullet_space_after_pt)
        p.paragraph_format.line_spacing = layout.line_spacing

        if category:
            _add_styled_run(
                p,
                f"{category}: ",
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.body_color_hex,
                bold=True,
            )
        _add_styled_run(
            p,
            ", ".join(skills),
            font_family=spec.font_family,
            size_pt=layout.body_font_pt,
            color_hex=spec.body_color_hex,
        )


def _render_work_section(
    doc: docx.document.Document,
    entries: Sequence[DraftSectionEntry],
    hidden_ids: Set[str],
    spec: TemplateSpec,
    layout: LayoutParams,
) -> None:
    visible_entries: List[Tuple[DraftSectionEntry, List[DraftBullet]]] = []
    for entry in entries:
        bullets = _visible_bullets(entry, hidden_ids)
        if entry.bullets and not bullets:
            continue
        if not (_clean_text(entry.title) or _clean_text(entry.organization) or bullets):
            continue
        visible_entries.append((entry, bullets))

    if not visible_entries:
        return

    _add_section_heading(doc, "work", spec, layout)
    org_sep = " | " if spec.header_alignment == "left" else ", "

    for entry, bullets in visible_entries:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(layout.entry_space_before_pt)
        p.paragraph_format.space_after = Pt(layout.entry_space_after_pt)
        p.paragraph_format.line_spacing = layout.line_spacing
        p.paragraph_format.keep_with_next = True

        title = _clean_text(entry.title)
        organization = _clean_text(entry.organization)
        location = _clean_text(entry.location)
        date_str = _format_date_range(entry.start_date, entry.end_date, entry.is_current)

        if date_str:
            p.paragraph_format.tab_stops.add_tab_stop(
                Inches(layout.content_width_in),
                WD_TAB_ALIGNMENT.RIGHT,
            )

        if title:
            _add_styled_run(
                p,
                title,
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.body_color_hex,
                bold=True,
            )
        if organization:
            prefix = org_sep if title else ""
            _add_styled_run(
                p,
                f"{prefix}{organization}",
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.body_color_hex,
                bold=not title,
            )
        if location:
            prefix = ", " if (title or organization) else ""
            _add_styled_run(
                p,
                f"{prefix}{location}",
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.muted_color_hex,
            )
        if date_str:
            _add_styled_run(
                p,
                f"\t{date_str}",
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.muted_color_hex,
            )

        _render_bullets(doc, bullets, spec, layout)


def _render_education_section(
    doc: docx.document.Document,
    entries: Sequence[DraftSectionEntry],
    hidden_ids: Set[str],
    spec: TemplateSpec,
    layout: LayoutParams,
) -> None:
    visible_entries: List[Tuple[DraftSectionEntry, List[DraftBullet]]] = []
    for entry in entries:
        bullets = _visible_bullets(entry, hidden_ids)
        if not (_clean_text(entry.title) or _clean_text(entry.organization) or bullets):
            continue
        visible_entries.append((entry, bullets))

    if not visible_entries:
        return

    _add_section_heading(doc, "education", spec, layout)

    for entry, bullets in visible_entries:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(layout.entry_space_before_pt)
        p.paragraph_format.space_after = Pt(layout.entry_space_after_pt)
        p.paragraph_format.line_spacing = layout.line_spacing
        p.paragraph_format.keep_with_next = True

        organization = _clean_text(entry.organization)
        title = _clean_text(entry.title)
        location = _clean_text(entry.location)
        date_str = _format_date_range(entry.start_date, entry.end_date, entry.is_current)

        if date_str:
            p.paragraph_format.tab_stops.add_tab_stop(
                Inches(layout.content_width_in),
                WD_TAB_ALIGNMENT.RIGHT,
            )

        primary = organization or title
        secondary = title if organization else ""

        if primary:
            _add_styled_run(
                p,
                primary,
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.body_color_hex,
                bold=True,
            )
        if secondary:
            _add_styled_run(
                p,
                f", {secondary}",
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.body_color_hex,
            )
        if location:
            prefix = ", " if (primary or secondary) else ""
            _add_styled_run(
                p,
                f"{prefix}{location}",
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.muted_color_hex,
            )
        if date_str:
            _add_styled_run(
                p,
                f"\t{date_str}",
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.muted_color_hex,
            )

        _render_bullets(doc, bullets, spec, layout)


def _render_projects_section(
    doc: docx.document.Document,
    entries: Sequence[DraftSectionEntry],
    hidden_ids: Set[str],
    spec: TemplateSpec,
    layout: LayoutParams,
) -> None:
    visible_entries: List[Tuple[DraftSectionEntry, List[DraftBullet]]] = []
    for entry in entries:
        bullets = _visible_bullets(entry, hidden_ids)
        if entry.bullets and not bullets:
            continue
        if not (_clean_text(entry.title) or _clean_text(entry.organization) or bullets):
            continue
        visible_entries.append((entry, bullets))

    if not visible_entries:
        return

    _add_section_heading(doc, "projects", spec, layout)

    for entry, bullets in visible_entries:
        # Project dates (start_date, end_date, is_current) are intentionally never rendered.
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(layout.entry_space_before_pt)
        p.paragraph_format.space_after = Pt(layout.entry_space_after_pt)
        p.paragraph_format.line_spacing = layout.line_spacing
        p.paragraph_format.keep_with_next = True

        title = _clean_text(entry.title)
        organization = _clean_text(entry.organization)

        if title:
            _add_styled_run(
                p,
                title,
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.body_color_hex,
                bold=True,
            )
        if organization:
            prefix = ", " if title else ""
            _add_styled_run(
                p,
                f"{prefix}{organization}",
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.muted_color_hex,
                bold=not title,
            )

        safe_project_url = _prepare_safe_hyperlink_url(entry.project_url)
        if safe_project_url:
            if title or organization:
                _add_styled_run(
                    p,
                    " | ",
                    font_family=spec.font_family,
                    size_pt=layout.body_font_pt,
                    color_hex=spec.muted_color_hex,
                )
            _add_hyperlink(
                p,
                "Link",
                safe_project_url,
                font_family=spec.font_family,
                size_pt=layout.body_font_pt,
                color_hex=spec.link_color_hex,
            )

        _render_bullets(doc, bullets, spec, layout)


def build_resume_docx(
    draft_sections: DraftSections,
    contact_profile: VaultContactProfile,
    template_id: TemplateId = "classic_ats",
    *,
    layout_override: Optional[LayoutParams] = None,
    hidden_bullet_ids: Optional[Set[str]] = None,
) -> bytes:
    """Build an ATS-clean, single-column US Letter DOCX resume from a tailored draft."""
    spec = get_template_spec(template_id)
    layout = layout_override if layout_override is not None else spec.default_layout
    hidden_ids = set(hidden_bullet_ids) if hidden_bullet_ids else set()

    doc = docx.Document()

    # Configure US Letter dimensions and margins across sections
    for section in doc.sections:
        section.page_width = Inches(8.5)
        section.page_height = Inches(11.0)
        section.top_margin = Inches(layout.margin_top_in)
        section.bottom_margin = Inches(layout.margin_bottom_in)
        section.left_margin = Inches(layout.margin_left_in)
        section.right_margin = Inches(layout.margin_right_in)
        section.header_distance = Inches(0.0)
        section.footer_distance = Inches(0.0)

    # Configure base Normal style with explicit rFonts for LibreOffice consistency
    normal_style = doc.styles["Normal"]
    normal_style.font.name = spec.font_family
    normal_style.font.size = Pt(layout.body_font_pt)
    normal_style.font.color.rgb = _hex_to_rgb(spec.body_color_hex)
    normal_rPr = normal_style.element.find(qn("w:rPr"))
    if normal_rPr is None:
        normal_rPr = OxmlElement("w:rPr")
        normal_style.element.append(normal_rPr)
    _set_rfonts(normal_rPr, spec.font_family)

    _render_header(doc, contact_profile, spec, layout)

    for section_key in spec.section_order:
        if section_key == "skills":
            _render_skills_section(doc, draft_sections.skills, spec, layout)
        elif section_key == "work":
            _render_work_section(doc, draft_sections.work, hidden_ids, spec, layout)
        elif section_key == "education":
            _render_education_section(doc, draft_sections.education, hidden_ids, spec, layout)
        elif section_key == "projects":
            _render_projects_section(doc, draft_sections.projects, hidden_ids, spec, layout)

    bio = io.BytesIO()
    doc.save(bio)
    return bio.getvalue()
