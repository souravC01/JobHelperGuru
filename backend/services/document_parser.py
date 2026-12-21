import io
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple
from urllib.parse import urlsplit

MAX_PDF_PAGES = 100
MAX_EXTRACTED_CHARS = 100_000
MAX_DOCX_DECOMPRESSED_BYTES = 50 * 1024 * 1024  # 50 MB

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_HEADING_TITLES = frozenset({
    "summary",
    "objective",
    "profile",
    "experience",
    "work experience",
    "professional experience",
    "employment",
    "work history",
    "relevant experience",
    "internships",
    "projects",
    "selected projects",
    "technical projects",
    "education",
    "skills",
    "technical skills",
    "core competencies",
    "certifications",
    "certificates",
    "awards",
    "honors",
    "publications",
    "leadership",
    "activities",
    "coursework",
})


@dataclass
class BlockLink:
    text: str
    url: str


@dataclass
class BlockRef:
    index: int
    text: str
    links: List[BlockLink] = field(default_factory=list)
    is_heading: bool = False


def normalize_safe_http_url(raw_url: Optional[str]) -> Optional[str]:
    """Return a trimmed http/https URL with a valid host, or None."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    candidate = raw_url.strip()
    if not candidate or any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        return None
    try:
        parsed = urlsplit(candidate)
    except Exception:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    return candidate


def _is_heading_text(text: str) -> bool:
    cleaned = re.sub(r"^#+\s*", "", text.strip()).rstrip(":").strip().lower()
    return cleaned in _HEADING_TITLES


def _decode_text_bytes(file_bytes: bytes) -> str:
    try:
        return file_bytes.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return file_bytes.decode("latin-1")
        except Exception:
            return file_bytes.decode("utf-8", errors="ignore")


def _check_char_limit(total_chars: int) -> None:
    if total_chars > MAX_EXTRACTED_CHARS:
        raise ValueError(
            f"Extracted document text exceeds maximum limit of {MAX_EXTRACTED_CHARS:,} characters."
        )


def _open_docx_document(file_bytes: bytes, ext: str):
    """Validate decompressed zip size before opening a DOCX archive."""
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            total_uncompressed = sum(info.file_size for info in zf.infolist())
            if total_uncompressed > MAX_DOCX_DECOMPRESSED_BYTES:
                raise ValueError(
                    f"Document exceeds maximum decompressed size limit of 50 MB (got {total_uncompressed // (1024*1024)} MB)."
                )
    except zipfile.BadZipFile:
        if ext == ".doc":
            raise ValueError(
                "Legacy .doc binary format is not supported. Please convert and save your resume as .docx or .pdf."
            )

    try:
        import docx
        return docx.Document(io.BytesIO(file_bytes))
    except ValueError:
        raise
    except Exception as e:
        if ext == ".doc":
            raise ValueError(
                "Legacy .doc binary format is not supported. Please convert and save your resume as .docx or .pdf."
            )
        raise ValueError(f"Failed to read Word document: {str(e)}. Please save as .docx or .pdf.")


def _append_unique_link(links: List[BlockLink], seen: set, text: str, url: str) -> None:
    key = (text, url)
    if key not in seen:
        seen.add(key)
        links.append(BlockLink(text=text, url=url))


def _collect_element_text_and_links(
    element,
    rels,
    parts: List[str],
    links: List[BlockLink],
    seen_links: set,
    txbx_paragraphs: List,
) -> None:
    t_tag = f"{{{_W_NS}}}t"
    tab_tag = f"{{{_W_NS}}}tab"
    br_tag = f"{{{_W_NS}}}br"
    cr_tag = f"{{{_W_NS}}}cr"
    hyperlink_tag = f"{{{_W_NS}}}hyperlink"
    txbx_tag = f"{{{_W_NS}}}txbxContent"
    del_tag = f"{{{_W_NS}}}del"
    p_tag = f"{{{_W_NS}}}p"
    mc_alt_tag = f"{{{_MC_NS}}}AlternateContent"
    mc_choice_tag = f"{{{_MC_NS}}}Choice"
    mc_fallback_tag = f"{{{_MC_NS}}}Fallback"
    r_id_attr = f"{{{_R_NS}}}id"

    for child in element:
        tag = child.tag
        if tag == del_tag:
            continue
        if tag == mc_alt_tag:
            choice = child.find(mc_choice_tag)
            branch = choice if choice is not None else child.find(mc_fallback_tag)
            if branch is not None:
                _collect_element_text_and_links(
                    branch, rels, parts, links, seen_links, txbx_paragraphs
                )
            continue
        if tag == txbx_tag:
            for inner_p in child.findall(f".//{p_tag}"):
                txbx_paragraphs.append(inner_p)
            continue
        if tag == t_tag:
            if child.text:
                parts.append(child.text)
            continue
        if tag == tab_tag:
            parts.append(" ")
            continue
        if tag in (br_tag, cr_tag):
            parts.append("\n")
            continue
        if tag == hyperlink_tag:
            link_parts: List[str] = []
            _collect_element_text_and_links(
                child, rels, link_parts, links, seen_links, txbx_paragraphs
            )
            link_text = "".join(link_parts).strip()
            if link_text:
                parts.append("".join(link_parts))
            r_id = child.get(r_id_attr)
            if r_id and rels is not None:
                rel = rels.get(r_id)
                if rel is not None and getattr(rel, "is_external", True):
                    safe_url = normalize_safe_http_url(getattr(rel, "target_ref", None))
                    if safe_url:
                        _append_unique_link(links, seen_links, link_text or safe_url, safe_url)
            continue
        _collect_element_text_and_links(
            child, rels, parts, links, seen_links, txbx_paragraphs
        )


def _extract_docx_paragraph_lines(p_elem, rels) -> Tuple[List[Tuple[str, List[BlockLink]]], List]:
    parts: List[str] = []
    links: List[BlockLink] = []
    seen_links: set = set()
    txbx_paragraphs: List = []
    _collect_element_text_and_links(p_elem, rels, parts, links, seen_links, txbx_paragraphs)
    raw_text = "".join(parts)
    raw_lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not raw_lines:
        return [], txbx_paragraphs
    if len(raw_lines) == 1:
        return [(raw_lines[0], links)], txbx_paragraphs

    assigned: List[List[BlockLink]] = [[] for _ in raw_lines]
    for link in links:
        target_idx = 0
        link_hint = link.text.strip().lower()
        for idx, line in enumerate(raw_lines):
            if link_hint and link_hint in line.lower():
                target_idx = idx
                break
        assigned[target_idx].append(link)
    return list(zip(raw_lines, assigned)), txbx_paragraphs


def _paragraph_style_is_heading(p_elem, doc) -> bool:
    p_pr = p_elem.find(f"{{{_W_NS}}}pPr")
    if p_pr is None:
        return False
    p_style = p_pr.find(f"{{{_W_NS}}}pStyle")
    if p_style is not None:
        style_val = (p_style.get(f"{{{_W_NS}}}val") or "").strip().lower()
        if style_val.startswith(("heading", "title")):
            return True
        if style_val and hasattr(doc, "styles"):
            try:
                for style in doc.styles:
                    if getattr(style, "style_id", "").lower() == style_val:
                        style_name = (getattr(style, "name", "") or "").strip().lower()
                        if style_name.startswith(("heading", "title")):
                            return True
                        break
            except Exception:
                pass
    outline_lvl = p_pr.find(f"{{{_W_NS}}}outlineLvl")
    if outline_lvl is not None:
        return True
    return False


def _extract_docx_blocks(file_bytes: bytes, ext: str) -> List[BlockRef]:
    from docx.table import Table

    doc = _open_docx_document(file_bytes, ext)
    rels = getattr(getattr(doc, "part", None), "rels", {})
    p_tag = f"{{{_W_NS}}}p"
    tbl_tag = f"{{{_W_NS}}}tbl"
    sdt_tag = f"{{{_W_NS}}}sdt"
    sdt_content_tag = f"{{{_W_NS}}}sdtContent"
    mc_alt_tag = f"{{{_MC_NS}}}AlternateContent"
    mc_choice_tag = f"{{{_MC_NS}}}Choice"
    mc_fallback_tag = f"{{{_MC_NS}}}Fallback"

    blocks: List[BlockRef] = []
    total_chars = 0

    def emit_block(text: str, links: List[BlockLink], is_heading: bool = False) -> None:
        nonlocal total_chars
        cleaned = text.strip()
        if not cleaned:
            return
        total_chars += len(cleaned)
        _check_char_limit(total_chars)
        blocks.append(
            BlockRef(
                index=len(blocks),
                text=cleaned,
                links=list(links),
                is_heading=is_heading or _is_heading_text(cleaned),
            )
        )

    def handle_paragraph(p_elem) -> None:
        style_heading = _paragraph_style_is_heading(p_elem, doc)
        para_lines, txbx_paragraphs = _extract_docx_paragraph_lines(p_elem, rels)
        for line_idx, (line_text, line_links) in enumerate(para_lines):
            emit_block(line_text, line_links, is_heading=style_heading and line_idx == 0)
        for inner_p in txbx_paragraphs:
            handle_paragraph(inner_p)

    def handle_table(tbl_elem) -> None:
        table = Table(tbl_elem, doc)
        for row in table.rows:
            cell_texts: List[str] = []
            row_links: List[BlockLink] = []
            seen_links: set = set()
            seen_tcs: set = set()
            deferred_items: List[Tuple[str, object]] = []
            for cell in row.cells:
                tc_id = id(cell._tc)
                if tc_id in seen_tcs:
                    continue
                seen_tcs.add(tc_id)
                cell_lines: List[str] = []

                def walk_cell(container) -> None:
                    for child in container:
                        if child.tag == p_tag:
                            para_lines, txbx_paragraphs = _extract_docx_paragraph_lines(child, rels)
                            for inner_p in txbx_paragraphs:
                                deferred_items.append(("p", inner_p))
                            for line_text, line_links in para_lines:
                                cell_lines.append(line_text)
                                for link in line_links:
                                    _append_unique_link(row_links, seen_links, link.text, link.url)
                        elif child.tag == tbl_tag:
                            deferred_items.append(("tbl", child))
                        elif child.tag == sdt_tag:
                            sdt_content = child.find(sdt_content_tag)
                            if sdt_content is not None:
                                walk_cell(sdt_content)
                        elif child.tag == mc_alt_tag:
                            choice = child.find(mc_choice_tag)
                            branch = choice if choice is not None else child.find(mc_fallback_tag)
                            if branch is not None:
                                walk_cell(branch)

                walk_cell(cell._tc)
                joined_cell = " ".join(cell_lines).strip()
                if joined_cell:
                    cell_texts.append(joined_cell)
            if cell_texts:
                emit_block(" | ".join(cell_texts), row_links, is_heading=False)
            for item_kind, item_elem in deferred_items:
                if item_kind == "tbl":
                    handle_table(item_elem)
                else:
                    handle_paragraph(item_elem)

    def walk_container(container) -> None:
        for child in container:
            if child.tag == p_tag:
                handle_paragraph(child)
            elif child.tag == tbl_tag:
                handle_table(child)
            elif child.tag == sdt_tag:
                sdt_content = child.find(sdt_content_tag)
                if sdt_content is not None:
                    walk_container(sdt_content)
            elif child.tag == mc_alt_tag:
                choice = child.find(mc_choice_tag)
                branch = choice if choice is not None else child.find(mc_fallback_tag)
                if branch is not None:
                    walk_container(branch)

    walk_container(doc.element.body)
    return blocks


def _extract_pdf_page_links(page) -> List[BlockLink]:
    annots = page.get("/Annots")
    if not annots:
        return []
    links: List[BlockLink] = []
    seen: set = set()
    try:
        annot_list = annots.get_object() if hasattr(annots, "get_object") else annots
        for annot_ref in annot_list:
            try:
                annot = annot_ref.get_object() if hasattr(annot_ref, "get_object") else annot_ref
                if not hasattr(annot, "get") or annot.get("/Subtype") != "/Link":
                    continue
                action = annot.get("/A")
                if action is None:
                    continue
                action_obj = action.get_object() if hasattr(action, "get_object") else action
                if not hasattr(action_obj, "get") or action_obj.get("/S") != "/URI":
                    continue
                raw_uri = action_obj.get("/URI")
                safe_url = normalize_safe_http_url(str(raw_uri) if raw_uri is not None else None)
                if safe_url:
                    _append_unique_link(links, seen, safe_url, safe_url)
            except Exception:
                continue
    except Exception:
        return []
    return links


def _extract_pdf_blocks(file_bytes: bytes) -> List[BlockRef]:
    try:
        import pypdf
        reader = pypdf.PdfReader(io.BytesIO(file_bytes))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ValueError(f"PDF exceeds maximum allowed page count of {MAX_PDF_PAGES} pages.")
        blocks: List[BlockRef] = []
        total_chars = 0
        for page in reader.pages:
            raw_text = page.extract_text() or ""
            page_lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
            page_links = _extract_pdf_page_links(page)
            if not page_lines:
                continue
            page_start_idx = len(blocks)
            for line in page_lines:
                total_chars += len(line)
                _check_char_limit(total_chars)
                blocks.append(
                    BlockRef(
                        index=len(blocks),
                        text=line,
                        links=[],
                        is_heading=_is_heading_text(line),
                    )
                )
            for link in page_links:
                target_idx = page_start_idx
                parsed = urlsplit(link.url)
                host_hint = parsed.netloc.lower()
                url_lower = link.url.lower()
                for idx in range(page_start_idx, len(blocks)):
                    line_lower = blocks[idx].text.lower()
                    if url_lower in line_lower or (host_hint and host_hint in line_lower):
                        target_idx = idx
                        break
                blocks[target_idx].links.append(link)
        return blocks
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Failed to read PDF file: {str(e)}")


def extract_structured_blocks(file_bytes: bytes, filename: str) -> List[BlockRef]:
    """Extract indexed text blocks, heading flags, and safe http/https links from a document."""
    ext = Path(filename).suffix.lower()

    if ext == ".pdf":
        return _extract_pdf_blocks(file_bytes)

    if ext in {".docx", ".doc"}:
        return _extract_docx_blocks(file_bytes, ext)

    if ext == ".rtf":
        cleaned = extract_text_from_rtf(_decode_text_bytes(file_bytes))
        lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
        return [
            BlockRef(index=idx, text=line, links=[], is_heading=_is_heading_text(line))
            for idx, line in enumerate(lines)
        ]

    text = _decode_text_bytes(file_bytes)
    _check_char_limit(len(text))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    blocks: List[BlockRef] = []
    for idx, line in enumerate(lines):
        is_md_heading = ext in {".md", ".markdown"} and line.startswith("#")
        blocks.append(
            BlockRef(
                index=idx,
                text=line,
                links=[],
                is_heading=is_md_heading or _is_heading_text(line),
            )
        )
    return blocks


def extract_text_from_rtf(rtf_content: str) -> str:
    """
    Extracts readable text from an RTF document string.
    Removes RTF control words, font tables, color tables, and binary groups.
    """
    destinations_to_ignore = {
        "fonttbl", "colortbl", "stylesheet", "info", "pict", "header", "footer",
        "headerl", "headerr", "headerf", "footerl", "footerr", "footerf",
        "xmlnstbl", "object", "generator", "author", "operator", "title",
        "subject", "keywords", "doccomm", "creatim", "revtim", "printim", "buptim",
    }

    tokens = re.findall(
        r"\\\\|\\\{|\\\}|\\\'[0-9a-fA-F]{2}|\\u-?\d+\??|\\\*|\\[a-zA-Z]+-?\d* ?|[{}]|[^{}\\\\]+",
        rtf_content,
    )

    output = []
    ignoring_stack = []

    for token in tokens:
        if token == "{":
            ignoring_stack.append(False)
        elif token == "}":
            if ignoring_stack:
                ignoring_stack.pop()
        elif token == r"\\":
            if not any(ignoring_stack):
                output.append("\\")
        elif token == r"\{":
            if not any(ignoring_stack):
                output.append("{")
        elif token == r"\}":
            if not any(ignoring_stack):
                output.append("}")
        elif token == r"\*":
            if ignoring_stack:
                ignoring_stack[-1] = True
        elif token.startswith("\\u"):
            if not any(ignoring_stack):
                m = re.match(r"\\u(-?\d+)", token)
                if m:
                    codepoint = int(m.group(1))
                    if codepoint < 0:
                        codepoint += 65536
                    try:
                        output.append(chr(codepoint))
                    except Exception:
                        pass
        elif token.startswith(r"\'"):
            if not any(ignoring_stack):
                hex_val = token[2:4]
                try:
                    output.append(bytes.fromhex(hex_val).decode("latin-1"))
                except Exception:
                    pass
        elif token.startswith("\\"):
            m = re.match(r"\\([a-zA-Z]+)", token)
            if m:
                word = m.group(1)
                if word in destinations_to_ignore:
                    if ignoring_stack:
                        ignoring_stack[-1] = True
                elif not any(ignoring_stack):
                    if word in ("par", "line"):
                        output.append("\n")
                    elif word == "tab":
                        output.append("\t")
        else:
            if not any(ignoring_stack):
                output.append(token)

    result = "".join(output)
    lines = [line.strip() for line in result.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    if len(cleaned) > MAX_EXTRACTED_CHARS:
        raise ValueError(
            f"Extracted document text exceeds maximum limit of {MAX_EXTRACTED_CHARS:,} characters."
        )
    return cleaned


def extract_text_from_file(file_bytes: bytes, filename: str) -> str:
    """
    Extracts plain text from PDF, Word (.docx), RTF, Markdown (.md), or plain text files.
    Enforces resource bounds to prevent parsing denial of service.
    """
    ext = Path(filename).suffix.lower()

    # 1. PDF
    if ext == ".pdf":
        try:
            import pypdf
            reader = pypdf.PdfReader(io.BytesIO(file_bytes))
            if len(reader.pages) > MAX_PDF_PAGES:
                raise ValueError(f"PDF exceeds maximum allowed page count of {MAX_PDF_PAGES} pages.")
            extracted_pages = []
            total_chars = 0
            for page in reader.pages:
                text = page.extract_text() or ""
                if text.strip():
                    total_chars += len(text)
                    if total_chars > MAX_EXTRACTED_CHARS:
                        raise ValueError(
                            f"Extracted document text exceeds maximum limit of {MAX_EXTRACTED_CHARS:,} characters."
                        )
                    extracted_pages.append(text.strip())
            return "\n\n".join(extracted_pages)
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"Failed to read PDF file: {str(e)}")

    # 2. Word (.docx, .doc)
    if ext in [".docx", ".doc"]:
        # Guard against decompression bombs in zip-based docx and doc files
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
                total_uncompressed = sum(info.file_size for info in zf.infolist())
                if total_uncompressed > MAX_DOCX_DECOMPRESSED_BYTES:
                    raise ValueError(
                        f"Document exceeds maximum decompressed size limit of 50 MB (got {total_uncompressed // (1024*1024)} MB)."
                    )
        except zipfile.BadZipFile:
            if ext == ".doc":
                raise ValueError("Legacy .doc binary format is not supported. Please convert and save your resume as .docx or .pdf.")

        try:
            import docx
            doc = docx.Document(io.BytesIO(file_bytes))
        except ValueError:
            raise
        except Exception as e:
            if ext == ".doc":
                raise ValueError("Legacy .doc binary format is not supported. Please convert and save your resume as .docx or .pdf.")
            raise ValueError(f"Failed to read Word document: {str(e)}. Please save as .docx or .pdf.")

        lines = []
        total_chars = 0
        for para in doc.paragraphs:
            if para.text.strip():
                total_chars += len(para.text)
                if total_chars > MAX_EXTRACTED_CHARS:
                    raise ValueError(
                        f"Extracted document text exceeds maximum limit of {MAX_EXTRACTED_CHARS:,} characters."
                    )
                lines.append(para.text.strip())
        # Also extract text from any tables in the resume
        for table in doc.tables:
            for row in table.rows:
                row_text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
                if row_text:
                    total_chars += len(row_text)
                    if total_chars > MAX_EXTRACTED_CHARS:
                        raise ValueError(
                            f"Extracted document text exceeds maximum limit of {MAX_EXTRACTED_CHARS:,} characters."
                        )
                    lines.append(row_text)
        return "\n\n".join(lines)

    # 3. RTF
    if ext == ".rtf":
        try:
            rtf_raw = file_bytes.decode("utf-8")
        except UnicodeDecodeError:
            try:
                rtf_raw = file_bytes.decode("latin-1")
            except Exception:
                rtf_raw = file_bytes.decode("utf-8", errors="ignore")
        return extract_text_from_rtf(rtf_raw)

    # 4. Markdown / Plain Text / Other
    try:
        text = file_bytes.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = file_bytes.decode("latin-1")
        except Exception:
            text = file_bytes.decode("utf-8", errors="ignore")

    if len(text) > MAX_EXTRACTED_CHARS:
        raise ValueError(
            f"Extracted document text exceeds maximum limit of {MAX_EXTRACTED_CHARS:,} characters."
        )
    return text
