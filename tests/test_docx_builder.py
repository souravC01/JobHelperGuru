import io
import zipfile
from typing import get_args

import docx
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.opc.constants import RELATIONSHIP_TYPE
import pytest

from backend.models_tailor import (
    DraftBullet,
    DraftSectionEntry,
    DraftSections,
    SkillGroup,
    TemplateId,
)
from backend.models_vault import VaultContactProfile
from backend.repositories.tailor import VALID_TEMPLATE_IDS
from backend.services.document_parser import extract_structured_blocks
from backend.services.docx_builder import (
    build_resume_docx,
    split_text_with_bold_spans,
)
from backend.services.resume_templates import (
    TEMPLATE_REGISTRY,
    LayoutParams,
    get_template_spec,
    list_template_metadata,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _sample_contact(
    *,
    linkedin_url: str = "https://www.linkedin.com/in/sourav-chandhok",
    github_url: str = "https://github.com/souravchandhok",
    portfolio_url: str = "https://sourav.dev",
) -> VaultContactProfile:
    return VaultContactProfile(
        full_name="Sourav Chandhok",
        phone="555-123-4567",
        email="sourav@example.com",
        location="Toronto, ON",
        linkedin_url=linkedin_url,
        github_url=github_url,
        portfolio_url=portfolio_url,
    )


def _sample_sections(
    *,
    project_url: str = "https://github.com/souravchandhok/jobhelper",
    include_dirty_project_dates: bool = False,
    include_unicode_dashes: bool = False,
) -> DraftSections:
    dash = "\u2014" if include_unicode_dashes else "-"
    en_dash = "\u2013" if include_unicode_dashes else "-"

    return DraftSections(
        education=[
            DraftSectionEntry(
                entry_id="edu-1",
                kind="education",
                title="B.Sc. Computer Science",
                organization="University of Waterloo",
                location="Waterloo, ON",
                start_date="Sep 2020",
                end_date="Apr 2024",
                is_current=False,
                bullets=[
                    DraftBullet(
                        id="edu-b1",
                        text=f"Relevant Coursework: Distributed Systems, Databases {en_dash} GPA 3.9/4.0",
                        bold_spans=["Distributed Systems"],
                    )
                ],
            )
        ],
        skills=[
            SkillGroup(
                category="Languages",
                skills=["Python", "TypeScript", "SQL", "Java"],
            ),
            SkillGroup(
                category="Frameworks & Cloud",
                skills=["FastAPI", "React", "PostgreSQL", "Docker", "AWS"],
            ),
        ],
        work=[
            DraftSectionEntry(
                entry_id="work-1",
                kind="work",
                title="Software Engineer",
                organization="CloudScale Systems",
                location="Toronto, ON",
                start_date="May 2024",
                end_date="",
                is_current=True,
                bullets=[
                    DraftBullet(
                        id="work-b1",
                        text=(
                            f"Architected FastAPI microservices backed by PostgreSQL {dash} "
                            "reducing p95 latency by 42% across 120k daily requests."
                        ),
                        bold_spans=["FastAPI microservices", "42%"],
                    ),
                    DraftBullet(
                        id="work-b2",
                        text="Automated CI/CD pipelines with Docker and GitHub Actions, cutting release times by 3x.",
                        bold_spans=["CI/CD pipelines", "3x"],
                    ),
                ],
            ),
            DraftSectionEntry(
                entry_id="work-2",
                kind="internship",
                title="Backend Engineering Intern",
                organization="FinStream Inc.",
                location="Vancouver, BC",
                start_date="May 2023",
                end_date="Aug 2023",
                is_current=False,
                bullets=[
                    DraftBullet(
                        id="work-b3",
                        text="Built idempotent payment webhooks processing 50k events/day with zero double-charges.",
                        bold_spans=["50k events/day"],
                    )
                ],
            ),
        ],
        projects=[
            DraftSectionEntry(
                entry_id="proj-1",
                kind="project",
                title="JobHelperGuru AI Copilot",
                organization="Python, FastAPI, React",
                location="",
                start_date="Jan 2024" if include_dirty_project_dates else "",
                end_date="Dec 2024" if include_dirty_project_dates else "",
                is_current=include_dirty_project_dates,
                project_url=project_url,
                bullets=[
                    DraftBullet(
                        id="proj-b1",
                        text=(
                            f"Engineered a grounded resume tailoring engine {en_dash} "
                            "enforcing 100% vault provenance on every exported bullet."
                        ),
                        bold_spans=["100% vault provenance"],
                    )
                ],
            )
        ],
    )


def _read_all_zip_xml(docx_bytes: bytes) -> str:
    parts = []
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        for name in zf.namelist():
            if name.endswith(".xml") or name.endswith(".rels"):
                parts.append(zf.read(name).decode("utf-8", errors="ignore"))
    return "\n".join(parts)


def _collect_hyperlinks(doc: docx.document.Document) -> list[tuple[str, str]]:
    rels = doc.part.rels
    results = []
    for p in doc.paragraphs:
        for hl in p._p.findall(f".//{{{W_NS}}}hyperlink"):
            r_id = hl.get(f"{{{R_NS}}}id")
            text = "".join(t.text or "" for t in hl.findall(f".//{{{W_NS}}}t"))
            target = ""
            if r_id and r_id in rels:
                rel = rels[r_id]
                if rel.reltype == RELATIONSHIP_TYPE.HYPERLINK and rel.is_external:
                    target = rel.target_ref
            results.append((text, target))
    return results


def test_template_registry_and_metadata():
    expected_ids = set(VALID_TEMPLATE_IDS)
    assert expected_ids == set(get_args(TemplateId))
    assert set(TEMPLATE_REGISTRY.keys()) == expected_ids
    assert len(TEMPLATE_REGISTRY) == 5

    defaults = [spec for spec in TEMPLATE_REGISTRY.values() if spec.is_default]
    assert len(defaults) == 1
    assert defaults[0].id == "classic_ats"

    spec = get_template_spec("classic_ats")
    assert spec.font_family == "Arial"
    assert spec.linux_fallback_font == "Liberation Sans"
    assert spec.default_layout.content_width_in == pytest.approx(7.50, abs=1e-4)

    with pytest.raises(ValueError):
        get_template_spec("nonexistent_template")

    meta = list_template_metadata()
    assert len(meta) == 5
    required_keys = {
        "id",
        "name",
        "description",
        "font_family",
        "is_default",
        "section_order",
        "accent_color_hex",
        "header_alignment",
    }
    for item in meta:
        assert required_keys.issubset(item.keys())
        assert isinstance(item["section_order"], list)
        assert "\u2014" not in item["description"]
        assert "\u2013" not in item["description"]


def test_classic_ats_calibrated_to_reference_resume():
    docx_bytes = build_resume_docx(
        _sample_sections(),
        _sample_contact(),
        template_id="classic_ats",
    )
    doc = docx.Document(io.BytesIO(docx_bytes))

    # 0 tables and 0 text boxes
    assert len(doc.tables) == 0
    xml_blob = _read_all_zip_xml(docx_bytes)
    assert "txbxContent" not in xml_blob
    assert "wps:txbx" not in xml_blob

    # US Letter 8.5 x 11.0 and margins 0.28 T/B, 0.50 L/R
    sec = doc.sections[0]
    assert sec.page_width.inches == pytest.approx(8.5, abs=0.01)
    assert sec.page_height.inches == pytest.approx(11.0, abs=0.01)
    assert sec.top_margin.inches == pytest.approx(0.28, abs=0.01)
    assert sec.bottom_margin.inches == pytest.approx(0.28, abs=0.01)
    assert sec.left_margin.inches == pytest.approx(0.50, abs=0.01)
    assert sec.right_margin.inches == pytest.approx(0.50, abs=0.01)

    # Normal style font Arial 10.5pt
    normal_style = doc.styles["Normal"]
    assert normal_style.font.name == "Arial"
    assert normal_style.font.size.pt == pytest.approx(10.5, abs=0.05)

    # First paragraph is centered 16pt bold name
    name_p = doc.paragraphs[0]
    assert name_p.text.strip() == "Sourav Chandhok"
    assert name_p.alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert name_p.runs[0].bold is True
    assert name_p.runs[0].font.size.pt == pytest.approx(16.0, abs=0.05)
    assert name_p.runs[0].font.name == "Arial"
    rFonts = name_p.runs[0]._r.find(f".//{{{W_NS}}}rFonts")
    assert rFonts is not None
    assert rFonts.get(f"{{{W_NS}}}ascii") == "Arial"
    assert rFonts.get(f"{{{W_NS}}}hAnsi") == "Arial"
    assert rFonts.get(f"{{{W_NS}}}cs") == "Arial"

    # Section headings match calibrated titles, have w:pBdr/w:bottom (sz=4) and keep_with_next
    expected_headings = [
        "Education & Certificates",
        "Technical Skills and Tools",
        "Work History",
        "Projects",
    ]
    heading_paras = [p for p in doc.paragraphs if p.text.strip() in expected_headings]
    assert [p.text.strip() for p in heading_paras] == expected_headings

    for hp in heading_paras:
        assert hp.paragraph_format.keep_with_next is True
        pPr = hp._p.find(f"{{{W_NS}}}pPr")
        assert pPr is not None
        pBdr = pPr.find(f"{{{W_NS}}}pBdr")
        assert pBdr is not None
        bottom = pBdr.find(f"{{{W_NS}}}bottom")
        assert bottom is not None
        assert bottom.get(f"{{{W_NS}}}sz") == "4"
        assert bottom.get(f"{{{W_NS}}}color") == "000000"

    # Work entry has right-aligned tab stop at 7.50" and keep_with_next
    work_header_paras = [
        p for p in doc.paragraphs if "Software Engineer" in p.text and "CloudScale Systems" in p.text
    ]
    assert len(work_header_paras) == 1
    wh = work_header_paras[0]
    assert wh.paragraph_format.keep_with_next is True
    assert "May 2024 - Present" in wh.text
    tabs = list(wh.paragraph_format.tab_stops)
    assert len(tabs) >= 1
    assert any(
        t.alignment == WD_TAB_ALIGNMENT.RIGHT and t.position.inches == pytest.approx(7.50, abs=0.02)
        for t in tabs
    )


def test_all_five_templates_render_valid_ats_docx():
    seen_fonts = set()
    seen_margins = set()
    seen_orders = set()

    for template_id in VALID_TEMPLATE_IDS:
        spec = get_template_spec(template_id)
        docx_bytes = build_resume_docx(
            _sample_sections(include_unicode_dashes=True),
            _sample_contact(),
            template_id=template_id,
        )
        doc = docx.Document(io.BytesIO(docx_bytes))
        assert len(doc.tables) == 0

        xml_blob = _read_all_zip_xml(docx_bytes)
        assert "\u2014" not in xml_blob, f"Found em-dash in {template_id}"
        assert "\u2013" not in xml_blob, f"Found en-dash in {template_id}"
        assert "txbxContent" not in xml_blob

        sec = doc.sections[0]
        assert sec.page_width.inches == pytest.approx(8.5, abs=0.01)
        assert sec.page_height.inches == pytest.approx(11.0, abs=0.01)

        seen_fonts.add(doc.styles["Normal"].font.name)
        seen_margins.add((round(sec.top_margin.inches, 2), round(sec.left_margin.inches, 2)))

        # Verify section ordering matches spec.section_order
        expected_titles = [
            spec.section_titles[k].upper() if spec.heading_uppercase else spec.section_titles[k]
            for k in spec.section_order
        ]
        found_titles = [p.text.strip() for p in doc.paragraphs if p.text.strip() in expected_titles]
        assert found_titles == expected_titles
        seen_orders.add(tuple(spec.section_order))

    assert seen_fonts == {"Arial", "Calibri", "Georgia"}
    assert len(seen_margins) == 5
    assert len(seen_orders) >= 3


def test_selective_bold_spans_preserve_exact_text():
    text = (
        "Architected FastAPI microservices backed by PostgreSQL 16, "
        "cutting p95 latency by 42% across 120k daily requests."
    )
    # Include overlapping spans, duplicate spans, missing spans, whitespace/empty spans, and >4 spans
    spans = [
        "",
        "   ",
        "PostgreSQL",
        "PostgreSQL 16",
        "FastAPI microservices",
        "FastAPI microservices",
        "42%",
        "120k daily requests",
        "p95 latency",
        "nonexistent phrase",
    ]
    segments = split_text_with_bold_spans(text, spans)

    # Reconstruct 100% verbatim
    assert "".join(seg for seg, _ in segments) == text
    assert all(len(seg) > 0 for seg, _ in segments)

    bolded = [seg for seg, is_bold in segments if is_bold]
    # Max 4 bold spans, longest overlapping wins ("PostgreSQL 16" over "PostgreSQL")
    assert len(bolded) == 4
    assert "PostgreSQL 16" in bolded
    assert "PostgreSQL" not in bolded
    assert "FastAPI microservices" in bolded
    assert "120k daily requests" in bolded
    assert "p95 latency" in bolded

    # Verify in generated DOCX bullet runs
    docx_bytes = build_resume_docx(
        _sample_sections(),
        _sample_contact(),
        template_id="classic_ats",
    )
    doc = docx.Document(io.BytesIO(docx_bytes))
    bullet_paras = [p for p in doc.paragraphs if "Architected FastAPI microservices" in p.text]
    assert len(bullet_paras) == 1
    bp = bullet_paras[0]
    bold_runs = [r.text for r in bp.runs if r.bold]
    assert "FastAPI microservices" in bold_runs
    assert "42%" in bold_runs
    # Full text preserves exact content after bullet glyph
    assert bp.text.startswith("\u2022 ")
    assert (
        bp.text
        == "\u2022 Architected FastAPI microservices backed by PostgreSQL - "
        "reducing p95 latency by 42% across 120k daily requests."
    )


def test_hyperlinks_valid_http_only_and_rejects_unsafe_schemes():
    # Valid HTTPS links
    valid_bytes = build_resume_docx(
        _sample_sections(project_url="https://github.com/souravchandhok/jobhelper"),
        _sample_contact(
            linkedin_url="https://www.linkedin.com/in/sourav-chandhok",
            github_url="https://github.com/souravchandhok",
            portfolio_url="https://sourav.dev",
        ),
        template_id="modern_minimal",
    )
    valid_doc = docx.Document(io.BytesIO(valid_bytes))
    links = _collect_hyperlinks(valid_doc)
    link_map = dict(links)
    assert link_map["LinkedIn"] == "https://www.linkedin.com/in/sourav-chandhok"
    assert link_map["GitHub"] == "https://github.com/souravchandhok"
    assert link_map["Portfolio"] == "https://sourav.dev"
    assert "https://github.com/souravchandhok/jobhelper" in link_map.values()

    # Verify round-trip extraction via document_parser preserves all valid links
    blocks = extract_structured_blocks(valid_bytes, "resume.docx")
    extracted_urls = {link.url for b in blocks for link in b.links}
    assert "https://www.linkedin.com/in/sourav-chandhok" in extracted_urls
    assert "https://github.com/souravchandhok" in extracted_urls
    assert "https://sourav.dev" in extracted_urls
    assert "https://github.com/souravchandhok/jobhelper" in extracted_urls

    # Blank contact fields omit stray separators
    sparse_bytes = build_resume_docx(
        _sample_sections(),
        VaultContactProfile(full_name="Sourav Chandhok", email="sourav@example.com"),
        template_id="classic_ats",
    )
    sparse_doc = docx.Document(io.BytesIO(sparse_bytes))
    assert sparse_doc.paragraphs[1].text.strip() == "sourav@example.com"

    # Unsafe schemes must NEVER produce hyperlink relationships
    unsafe_bytes = build_resume_docx(
        _sample_sections(project_url="javascript:alert(1)"),
        _sample_contact(
            linkedin_url="javascript:alert('xss')",
            github_url="file:///etc/passwd",
            portfolio_url="data:text/html,<script>alert(1)</script>",
        ),
        template_id="classic_ats",
    )
    unsafe_doc = docx.Document(io.BytesIO(unsafe_bytes))
    unsafe_links = _collect_hyperlinks(unsafe_doc)
    assert unsafe_links == []
    hyperlink_rels = [
        rel
        for rel in unsafe_doc.part.rels.values()
        if rel.reltype == RELATIONSHIP_TYPE.HYPERLINK
    ]
    assert hyperlink_rels == []
    xml_blob = _read_all_zip_xml(unsafe_bytes)
    assert "javascript:" not in xml_blob
    assert "file:///" not in xml_blob
    assert "data:text/html" not in xml_blob


def test_project_dates_never_rendered_and_hidden_bullets_omitted():
    sections = _sample_sections(include_dirty_project_dates=True)
    # Hide one work bullet and all education bullets -> education still renders if it has no bullets?
    # Wait: if all bullets in an entry are hidden, skip that entry; also test empty projects skipping.
    docx_bytes = build_resume_docx(
        sections,
        _sample_contact(),
        template_id="classic_ats",
        hidden_bullet_ids={"work-b2"},
    )
    doc = docx.Document(io.BytesIO(docx_bytes))
    all_text = "\n".join(p.text for p in doc.paragraphs)

    # Hidden bullet omitted
    assert "Automated CI/CD pipelines" not in all_text
    assert "Architected FastAPI microservices" in all_text

    # Project entry header must NOT contain dirty dates or Present
    proj_paras = [p for p in doc.paragraphs if "JobHelperGuru AI Copilot" in p.text]
    assert len(proj_paras) == 1
    assert "Jan 2024" not in proj_paras[0].text
    assert "Dec 2024" not in proj_paras[0].text
    assert "Present" not in proj_paras[0].text
    assert list(proj_paras[0].paragraph_format.tab_stops) == []

    # Empty section skipped cleanly (projects empty AND all bullets in work hidden)
    empty_sections = _sample_sections()
    empty_sections.projects = []
    docx_bytes_empty = build_resume_docx(
        empty_sections,
        _sample_contact(),
        template_id="classic_ats",
        hidden_bullet_ids={"work-b1", "work-b2", "work-b3"},
    )
    doc_empty = docx.Document(io.BytesIO(docx_bytes_empty))
    headings_empty = [p.text.strip() for p in doc_empty.paragraphs]
    assert "Projects" not in headings_empty
    assert "Work History" not in headings_empty
    assert "Education & Certificates" in headings_empty
    assert "Technical Skills and Tools" in headings_empty


def test_layout_override_applies_margins_font_and_spacing():
    base_layout = get_template_spec("classic_ats").default_layout
    custom_layout = base_layout.with_updates(
        margin_top_in=0.40,
        margin_bottom_in=0.42,
        margin_left_in=0.60,
        margin_right_in=0.60,
        body_font_pt=9.5,
        heading_font_pt=11.0,
        name_font_pt=18.0,
        section_space_before_pt=8.5,
        bullet_space_after_pt=3.5,
        line_spacing=1.15,
    )
    assert custom_layout.content_width_in == pytest.approx(7.30, abs=1e-4)

    docx_bytes = build_resume_docx(
        _sample_sections(),
        _sample_contact(),
        template_id="classic_ats",
        layout_override=custom_layout,
    )
    doc = docx.Document(io.BytesIO(docx_bytes))

    sec = doc.sections[0]
    assert sec.top_margin.inches == pytest.approx(0.40, abs=0.01)
    assert sec.bottom_margin.inches == pytest.approx(0.42, abs=0.01)
    assert sec.left_margin.inches == pytest.approx(0.60, abs=0.01)
    assert sec.right_margin.inches == pytest.approx(0.60, abs=0.01)

    assert doc.styles["Normal"].font.size.pt == pytest.approx(9.5, abs=0.05)
    assert doc.paragraphs[0].runs[0].font.size.pt == pytest.approx(18.0, abs=0.05)

    heading_p = next(p for p in doc.paragraphs if p.text.strip() == "Work History")
    assert heading_p.paragraph_format.space_before.pt == pytest.approx(8.5, abs=0.05)
    assert heading_p.runs[0].font.size.pt == pytest.approx(11.0, abs=0.05)

    bullet_p = next(p for p in doc.paragraphs if "Architected FastAPI microservices" in p.text)
    assert bullet_p.paragraph_format.space_after.pt == pytest.approx(3.5, abs=0.05)
    assert bullet_p.paragraph_format.line_spacing == pytest.approx(1.15, abs=0.01)
    assert bullet_p.runs[0].font.size.pt == pytest.approx(9.5, abs=0.05)

    work_header = next(p for p in doc.paragraphs if "Software Engineer" in p.text)
    tabs = list(work_header.paragraph_format.tab_stops)
    assert any(
        t.alignment == WD_TAB_ALIGNMENT.RIGHT and t.position.inches == pytest.approx(7.30, abs=0.02)
        for t in tabs
    )


def test_xml_control_chars_stray_tabs_and_unicode_url_sanitized():
    dirty_contact = VaultContactProfile(
        full_name="Sourav\x00\tChandhok\x0b",
        phone="555-123-4567\x0c",
        email="sourav@example.com",
        location="Toronto,\tON\x1f",
        portfolio_url="https://sourav.dev/posts/resume\u2014builder?v=1\u20132#top\u20141",
    )
    dirty_sections = DraftSections(
        work=[
            DraftSectionEntry(
                entry_id="w-dirty",
                kind="work",
                title="Senior\tEngineer\x00",
                organization="Cloud\x0bScale\tInc\x0c",
                location="Toronto\tON\x7f",
                start_date="May\t2024",
                end_date="",
                is_current=True,
                bullets=[
                    DraftBullet(
                        id="b-dirty",
                        text="Built\x00 resilient\x0b APIs\x0c\tusing FastAPI \u2014 cutting latency by 40%.",
                        bold_spans=["FastAPI", "40%"],
                    )
                ],
            )
        ],
        projects=[
            DraftSectionEntry(
                entry_id="p-dirty",
                kind="project",
                title="Resume\x00Engine",
                project_url="https://github.com/sourav/resume\u2014engine",
                bullets=[
                    DraftBullet(
                        id="pb-dirty",
                        text="Rendered ATS\x0c DOCX files cleanly.",
                    )
                ],
            )
        ],
    )

    docx_bytes = build_resume_docx(dirty_sections, dirty_contact, template_id="classic_ats")
    doc = docx.Document(io.BytesIO(docx_bytes))

    # Zero literal em-dash or en-dash across ALL XML and .rels parts in the zip archive
    xml_blob = _read_all_zip_xml(docx_bytes)
    assert "\u2014" not in xml_blob
    assert "\u2013" not in xml_blob

    # Control characters stripped cleanly without crashing python-docx
    name_p = doc.paragraphs[0]
    assert name_p.text == "Sourav Chandhok"
    # Styled run emits both w:sz and w:szCs (16pt -> 32 half-points)
    name_rPr = name_p.runs[0]._r.find(f"{{{W_NS}}}rPr")
    assert name_rPr is not None
    assert name_rPr.find(f"{{{W_NS}}}sz").get(f"{{{W_NS}}}val") == "32"
    assert name_rPr.find(f"{{{W_NS}}}szCs").get(f"{{{W_NS}}}val") == "32"

    # Embedded tabs in title/organization/location replaced with spaces so ONLY the date tab stop exists
    work_header = next(p for p in doc.paragraphs if "Senior Engineer" in p.text)
    assert work_header.text.count("\t") == 1
    assert work_header.text.endswith("\tMay 2024 - Present")
    tabs = list(work_header.paragraph_format.tab_stops)
    assert any(
        t.alignment == WD_TAB_ALIGNMENT.RIGHT and t.position.inches == pytest.approx(7.50, abs=0.02)
        for t in tabs
    )

    # Bullet text cleaned of control chars and tabs while preserving bold spans
    bullet_p = next(p for p in doc.paragraphs if "Built resilient APIs" in p.text)
    assert "\x00" not in bullet_p.text
    assert "\x0b" not in bullet_p.text
    assert "\x0c" not in bullet_p.text
    assert "\t" not in bullet_p.text
    assert "FastAPI" in [r.text for r in bullet_p.runs if r.bold]

    # Non-ASCII URL characters percent-encoded in hyperlink relationships
    links = dict(_collect_hyperlinks(doc))
    assert links["Portfolio"] == "https://sourav.dev/posts/resume%E2%80%94builder?v=1%E2%80%932#top%E2%80%941"
    assert links["Link"] == "https://github.com/sourav/resume%E2%80%94engine"

