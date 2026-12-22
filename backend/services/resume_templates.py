from dataclasses import dataclass, replace
from typing import Any, Dict, List, Literal, Tuple, get_args

from backend.models_tailor import TemplateId

SectionKey = Literal["education", "skills", "work", "projects"]
VALID_TEMPLATE_IDS: Tuple[TemplateId, ...] = get_args(TemplateId)


@dataclass(frozen=True)
class LayoutParams:
    margin_top_in: float
    margin_bottom_in: float
    margin_left_in: float
    margin_right_in: float
    body_font_pt: float
    heading_font_pt: float
    name_font_pt: float
    contact_font_pt: float
    section_space_before_pt: float
    section_space_after_pt: float
    entry_space_before_pt: float
    entry_space_after_pt: float
    bullet_space_after_pt: float
    line_spacing: float

    def with_updates(self, **kwargs: Any) -> "LayoutParams":
        return replace(self, **kwargs)

    @property
    def content_width_in(self) -> float:
        return round(8.5 - self.margin_left_in - self.margin_right_in, 6)


@dataclass(frozen=True)
class TemplateSpec:
    id: TemplateId
    name: str
    description: str
    font_family: str
    linux_fallback_font: str
    header_alignment: Literal["center", "left"]
    header_bottom_rule: bool
    heading_uppercase: bool
    heading_border_sz: int
    accent_color_hex: str
    body_color_hex: str
    muted_color_hex: str
    link_color_hex: str
    section_order: Tuple[SectionKey, ...]
    section_titles: Dict[str, str]
    bullet_glyph: str
    default_layout: LayoutParams
    is_default: bool = False


TEMPLATE_REGISTRY: Dict[TemplateId, TemplateSpec] = {
    "classic_ats": TemplateSpec(
        id="classic_ats",
        name="Classic ATS",
        description=(
            "Single-column ATS-calibrated resume in Arial with centered header, "
            "crisp hairline section rules, and balanced spacing."
        ),
        font_family="Arial",
        linux_fallback_font="Liberation Sans",
        is_default=True,
        header_alignment="center",
        header_bottom_rule=False,
        heading_uppercase=False,
        heading_border_sz=4,
        accent_color_hex="000000",
        body_color_hex="000000",
        muted_color_hex="000000",
        link_color_hex="0563C1",
        section_order=("education", "skills", "work", "projects"),
        section_titles={
            "education": "Education & Certificates",
            "skills": "Technical Skills and Tools",
            "work": "Work History",
            "projects": "Projects",
        },
        bullet_glyph="\u2022",
        default_layout=LayoutParams(
            margin_top_in=0.28,
            margin_bottom_in=0.28,
            margin_left_in=0.50,
            margin_right_in=0.50,
            body_font_pt=10.5,
            heading_font_pt=10.5,
            name_font_pt=16.0,
            contact_font_pt=10.5,
            section_space_before_pt=6.0,
            section_space_after_pt=2.5,
            entry_space_before_pt=3.0,
            entry_space_after_pt=1.0,
            bullet_space_after_pt=2.0,
            line_spacing=1.08,
        ),
    ),
    "modern_minimal": TemplateSpec(
        id="modern_minimal",
        name="Modern Minimal",
        description=(
            "Clean left-aligned layout in Calibri with navy section accents "
            "and a subtle header rule."
        ),
        font_family="Calibri",
        linux_fallback_font="Liberation Sans",
        is_default=False,
        header_alignment="left",
        header_bottom_rule=True,
        heading_uppercase=False,
        heading_border_sz=4,
        accent_color_hex="1E3A5F",
        body_color_hex="1F2937",
        muted_color_hex="334155",
        link_color_hex="0563C1",
        section_order=("education", "skills", "work", "projects"),
        section_titles={
            "education": "Education",
            "skills": "Technical Skills",
            "work": "Experience",
            "projects": "Projects",
        },
        bullet_glyph="\u2022",
        default_layout=LayoutParams(
            margin_top_in=0.34,
            margin_bottom_in=0.34,
            margin_left_in=0.55,
            margin_right_in=0.55,
            body_font_pt=10.0,
            heading_font_pt=10.5,
            name_font_pt=17.0,
            contact_font_pt=10.0,
            section_space_before_pt=7.0,
            section_space_after_pt=2.5,
            entry_space_before_pt=3.5,
            entry_space_after_pt=1.0,
            bullet_space_after_pt=2.0,
            line_spacing=1.10,
        ),
    ),
    "compact_1page": TemplateSpec(
        id="compact_1page",
        name="Compact 1-Page",
        description=(
            "High-density single-page layout in Arial with tighter margins, "
            "uppercase headings, and skills-first ordering."
        ),
        font_family="Arial",
        linux_fallback_font="Liberation Sans",
        is_default=False,
        header_alignment="center",
        header_bottom_rule=False,
        heading_uppercase=True,
        heading_border_sz=4,
        accent_color_hex="111827",
        body_color_hex="111827",
        muted_color_hex="334155",
        link_color_hex="0563C1",
        section_order=("skills", "work", "projects", "education"),
        section_titles={
            "education": "Education",
            "skills": "Technical Skills",
            "work": "Work Experience",
            "projects": "Projects",
        },
        bullet_glyph="\u2022",
        default_layout=LayoutParams(
            margin_top_in=0.25,
            margin_bottom_in=0.25,
            margin_left_in=0.42,
            margin_right_in=0.42,
            body_font_pt=9.8,
            heading_font_pt=10.0,
            name_font_pt=14.5,
            contact_font_pt=9.5,
            section_space_before_pt=5.0,
            section_space_after_pt=2.0,
            entry_space_before_pt=2.5,
            entry_space_after_pt=0.5,
            bullet_space_after_pt=1.5,
            line_spacing=1.05,
        ),
    ),
    "executive_serif": TemplateSpec(
        id="executive_serif",
        name="Executive Serif",
        description=(
            "Editorial serif layout in Georgia with experience-first hierarchy "
            "and prominent uppercase section rules."
        ),
        font_family="Georgia",
        linux_fallback_font="Liberation Serif",
        is_default=False,
        header_alignment="center",
        header_bottom_rule=False,
        heading_uppercase=True,
        heading_border_sz=6,
        accent_color_hex="1F2937",
        body_color_hex="1F2937",
        muted_color_hex="334155",
        link_color_hex="0563C1",
        section_order=("work", "education", "projects", "skills"),
        section_titles={
            "education": "Education",
            "skills": "Technical Skills",
            "work": "Professional Experience",
            "projects": "Selected Projects",
        },
        bullet_glyph="\u2022",
        default_layout=LayoutParams(
            margin_top_in=0.36,
            margin_bottom_in=0.36,
            margin_left_in=0.55,
            margin_right_in=0.55,
            body_font_pt=10.0,
            heading_font_pt=10.5,
            name_font_pt=16.5,
            contact_font_pt=10.0,
            section_space_before_pt=7.0,
            section_space_after_pt=3.0,
            entry_space_before_pt=3.5,
            entry_space_after_pt=1.0,
            bullet_space_after_pt=2.0,
            line_spacing=1.10,
        ),
    ),
    "tech_structured": TemplateSpec(
        id="tech_structured",
        name="Tech Structured",
        description=(
            "Structured engineering layout in Arial with left-aligned header, "
            "blue section accents, and skills-first ordering."
        ),
        font_family="Arial",
        linux_fallback_font="Liberation Sans",
        is_default=False,
        header_alignment="left",
        header_bottom_rule=True,
        heading_uppercase=True,
        heading_border_sz=6,
        accent_color_hex="0A66C2",
        body_color_hex="111827",
        muted_color_hex="334155",
        link_color_hex="0A66C2",
        section_order=("skills", "work", "projects", "education"),
        section_titles={
            "education": "Education",
            "skills": "Technical Skills",
            "work": "Work Experience",
            "projects": "Technical Projects",
        },
        bullet_glyph="\u2022",
        default_layout=LayoutParams(
            margin_top_in=0.30,
            margin_bottom_in=0.30,
            margin_left_in=0.48,
            margin_right_in=0.48,
            body_font_pt=10.0,
            heading_font_pt=10.5,
            name_font_pt=16.0,
            contact_font_pt=10.0,
            section_space_before_pt=6.0,
            section_space_after_pt=2.5,
            entry_space_before_pt=3.0,
            entry_space_after_pt=1.0,
            bullet_space_after_pt=1.8,
            line_spacing=1.08,
        ),
    ),
}


def get_template_spec(template_id: str) -> TemplateSpec:
    spec = TEMPLATE_REGISTRY.get(template_id)  # type: ignore[arg-type]
    if spec is None:
        raise ValueError(f"Unknown template_id: {template_id}")
    return spec


def list_template_metadata() -> List[Dict[str, Any]]:
    return [
        {
            "id": spec.id,
            "name": spec.name,
            "description": spec.description,
            "font_family": spec.font_family,
            "is_default": spec.is_default,
            "section_order": list(spec.section_order),
            "accent_color_hex": spec.accent_color_hex,
            "header_alignment": spec.header_alignment,
        }
        for spec in TEMPLATE_REGISTRY.values()
    ]
