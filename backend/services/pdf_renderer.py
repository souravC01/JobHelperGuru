import io
import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import pypdf
from pypdf.errors import PdfReadError


class LibreOfficeUnavailableError(RuntimeError):
    """Raised when headless LibreOffice (soffice) cannot be found."""


class PdfConversionError(RuntimeError):
    """Raised when DOCX-to-PDF conversion or PDF parsing fails."""


@dataclass(frozen=True)
class PdfLayoutMetrics:
    page_count: int
    fill_ratio: float
    min_y_pt: float
    max_y_pt: float
    page_height_pt: float
    text_char_count: int


@dataclass(frozen=True)
class PdfRenderResult:
    pdf_bytes: bytes
    metrics: PdfLayoutMetrics


# Serialize LibreOffice invocations to prevent profile/IPC deadlocks in containers.
_LIBREOFFICE_LOCK = threading.Lock()

_FALLBACK_BINARY_PATHS: Tuple[str, ...] = (
    "/usr/bin/soffice",
    "/usr/bin/libreoffice",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
)


def find_libreoffice_binary() -> Optional[str]:
    """Locate the LibreOffice soffice executable, preferring LIBREOFFICE_PATH."""
    env_path = (os.getenv("LIBREOFFICE_PATH") or "").strip()
    if env_path:
        candidate = Path(env_path)
        if candidate.is_file():
            return str(candidate)

    for name in ("soffice", "libreoffice"):
        resolved = shutil.which(name)
        if resolved and Path(resolved).is_file():
            return resolved

    for fallback in _FALLBACK_BINARY_PATHS:
        candidate = Path(fallback)
        if candidate.is_file():
            return str(candidate)

    return None


def is_libreoffice_available() -> bool:
    """Return True if a usable LibreOffice binary is available."""
    return find_libreoffice_binary() is not None


def _kill_process(proc: subprocess.Popen) -> None:
    """Terminate the LibreOffice process and its child process tree if applicable."""
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        elif hasattr(os, "killpg"):
            try:
                if os.getpgid(pid) == pid:
                    os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


def convert_docx_to_pdf(
    docx_bytes: bytes,
    *,
    timeout_seconds: float = 30.0,
    binary_path: Optional[str] = None,
) -> bytes:
    """Convert DOCX bytes into PDF bytes using isolated headless LibreOffice."""
    if not docx_bytes:
        raise ValueError("DOCX input bytes must not be empty.")
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be a finite number greater than 0.")

    explicit_binary = (binary_path or "").strip()
    binary = explicit_binary or find_libreoffice_binary()
    if not binary:
        raise LibreOfficeUnavailableError(
            "Headless LibreOffice (soffice) is not installed or not found on PATH."
        )

    with _LIBREOFFICE_LOCK:
        with tempfile.TemporaryDirectory(
            prefix="jhg-lo-",
            ignore_cleanup_errors=True,
        ) as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_docx = tmp_path / "input.docx"
            input_docx.write_bytes(docx_bytes)

            profile_dir = tmp_path / "profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            profile_uri = profile_dir.resolve().as_uri()

            env = os.environ.copy()
            env["HOME"] = str(tmp_path)
            env["TMPDIR"] = str(tmp_path)
            if os.name == "nt":
                env["USERPROFILE"] = str(tmp_path)
                env["TEMP"] = str(tmp_path)
                env["TMP"] = str(tmp_path)
            else:
                env["XDG_CONFIG_HOME"] = str(tmp_path / ".config")
                env["XDG_CACHE_HOME"] = str(tmp_path / ".cache")

            cmd = [
                binary,
                "--headless",
                "--nologo",
                "--nodefault",
                "--nofirststartwizard",
                "--norestore",
                f"-env:UserInstallation={profile_uri}",
                "--convert-to",
                "pdf:writer_pdf_Export",
                "--outdir",
                str(tmp_path),
                str(input_docx),
            ]

            popen_kwargs: Dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "env": env,
            }
            if os.name == "nt":
                create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if create_no_window:
                    popen_kwargs["creationflags"] = create_no_window
            else:
                popen_kwargs["start_new_session"] = True

            try:
                proc = subprocess.Popen(cmd, **popen_kwargs)
            except OSError as exc:
                raise PdfConversionError(
                    f"Failed to launch LibreOffice binary: {exc}"
                ) from exc

            try:
                _, stderr_bytes = proc.communicate(timeout=timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                _kill_process(proc)
                try:
                    proc.communicate(timeout=5)
                except Exception:
                    for stream in (
                        getattr(proc, "stdout", None),
                        getattr(proc, "stderr", None),
                    ):
                        if stream is not None:
                            try:
                                stream.close()
                            except OSError:
                                pass
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass
                raise PdfConversionError(
                    f"LibreOffice PDF conversion timed out after {timeout_seconds}s."
                ) from exc

            stderr_text = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
            stderr_snippet = stderr_text[:400] if stderr_text else ""

            if proc.returncode != 0:
                detail = f": {stderr_snippet}" if stderr_snippet else ""
                raise PdfConversionError(
                    f"LibreOffice PDF conversion failed with exit code {proc.returncode}{detail}"
                )

            output_pdf = tmp_path / "input.pdf"
            if not output_pdf.is_file():
                detail = f" Stderr: {stderr_snippet}" if stderr_snippet else ""
                raise PdfConversionError(
                    f"LibreOffice did not produce expected PDF output.{detail}"
                )

            pdf_bytes = output_pdf.read_bytes()
            if not pdf_bytes or not pdf_bytes.startswith(b"%PDF-"):
                raise PdfConversionError(
                    "LibreOffice produced invalid or corrupt PDF output."
                )
            return pdf_bytes


def _compute_page_y_pt(cm: Any, tm: Any) -> Optional[float]:
    """Compute exact page-space Y coordinate via 2D affine composition of CTM and Tm."""
    try:
        cm_ok = isinstance(cm, Sequence) and len(cm) >= 6
        tm_ok = isinstance(tm, Sequence) and len(tm) >= 6
        if cm_ok and tm_ok:
            y_val = float(cm[1]) * float(tm[4]) + float(cm[3]) * float(tm[5]) + float(cm[5])
        elif tm_ok:
            y_val = float(tm[5])
        elif cm_ok:
            y_val = float(cm[5])
        else:
            return None
        return y_val if math.isfinite(y_val) else None
    except (TypeError, ValueError):
        return None


def _open_pdf_reader(pdf_bytes: bytes) -> pypdf.PdfReader:
    if not pdf_bytes:
        raise PdfConversionError("PDF input bytes must not be empty.")
    try:
        return pypdf.PdfReader(io.BytesIO(pdf_bytes))
    except (PdfReadError, ValueError, OSError) as exc:
        raise PdfConversionError(f"Failed to read PDF document: {exc}") from exc
    except Exception as exc:
        raise PdfConversionError(f"Failed to read PDF document: {exc}") from exc


def measure_pdf_layout(
    pdf_bytes: bytes,
    *,
    margin_top_in: float = 0.28,
    margin_bottom_in: float = 0.28,
) -> PdfLayoutMetrics:
    """Measure PDF page count, page-1 vertical fill ratio, and text Y bounds."""
    reader = _open_pdf_reader(pdf_bytes)
    try:
        page_count = len(reader.pages)
    except Exception as exc:
        raise PdfConversionError(f"Failed to read PDF pages: {exc}") from exc
    if page_count == 0:
        raise PdfConversionError("Rendered PDF has 0 pages.")

    try:
        page = reader.pages[0]
    except Exception as exc:
        raise PdfConversionError(f"Failed to read PDF page 1: {exc}") from exc

    try:
        raw_bottom = float(page.mediabox.bottom)
        raw_top = float(page.mediabox.top)
        raw_height = float(page.mediabox.height)
        if (
            math.isfinite(raw_bottom)
            and math.isfinite(raw_top)
            and math.isfinite(raw_height)
            and raw_height > 0
            and raw_top > raw_bottom
        ):
            page_bottom_pt = raw_bottom
            page_top_pt = raw_top
            page_height_pt = raw_height
        else:
            page_bottom_pt = 0.0
            page_top_pt = 792.0
            page_height_pt = 792.0
    except Exception:
        page_bottom_pt = 0.0
        page_top_pt = 792.0
        page_height_pt = 792.0

    found_text = False
    min_y_pt = float("inf")
    max_y_pt = float("-inf")
    text_char_count = 0

    def visitor_text(text: str, cm: Any, tm: Any, _font_dict: Any, _font_size: Any) -> None:
        nonlocal found_text, min_y_pt, max_y_pt, text_char_count
        if not text:
            return
        non_ws_count = sum(1 for ch in text if not ch.isspace())
        if non_ws_count == 0:
            return
        text_char_count += non_ws_count
        y_pt = _compute_page_y_pt(cm, tm)
        if y_pt is not None:
            found_text = True
            if y_pt < min_y_pt:
                min_y_pt = y_pt
            if y_pt > max_y_pt:
                max_y_pt = y_pt

    try:
        page.extract_text(visitor_text=visitor_text)
    except (PdfReadError, ValueError, OSError) as exc:
        raise PdfConversionError(f"Failed to inspect PDF layout: {exc}") from exc
    except Exception as exc:
        raise PdfConversionError(f"Failed to inspect PDF layout: {exc}") from exc

    top_edge = page_top_pt - (margin_top_in * 72.0)
    bottom_edge = page_bottom_pt + (margin_bottom_in * 72.0)
    printable_height = max(1.0, top_edge - bottom_edge)

    if found_text:
        used_height = top_edge - min_y_pt
        fill_ratio = round(max(0.0, min(1.0, used_height / printable_height)), 4)
    else:
        fill_ratio = 0.0
        min_y_pt = top_edge
        max_y_pt = top_edge

    return PdfLayoutMetrics(
        page_count=page_count,
        fill_ratio=fill_ratio,
        min_y_pt=min_y_pt,
        max_y_pt=max_y_pt,
        page_height_pt=page_height_pt,
        text_char_count=text_char_count,
    )


def render_docx_to_pdf(
    docx_bytes: bytes,
    *,
    margin_top_in: float = 0.28,
    margin_bottom_in: float = 0.28,
    timeout_seconds: float = 30.0,
    binary_path: Optional[str] = None,
) -> PdfRenderResult:
    """Convert DOCX bytes to PDF and measure exact page count and page-1 fill ratio."""
    pdf_bytes = convert_docx_to_pdf(
        docx_bytes,
        timeout_seconds=timeout_seconds,
        binary_path=binary_path,
    )
    metrics = measure_pdf_layout(
        pdf_bytes,
        margin_top_in=margin_top_in,
        margin_bottom_in=margin_bottom_in,
    )
    return PdfRenderResult(pdf_bytes=pdf_bytes, metrics=metrics)


def extract_pdf_links_and_text(pdf_bytes: bytes) -> Tuple[str, List[str]]:
    """Extract concatenated selectable text across all pages and deduplicated /URI links."""
    reader = _open_pdf_reader(pdf_bytes)
    page_texts: List[str] = []
    links: List[str] = []
    seen_links: Set[str] = set()

    try:
        for page in reader.pages:
            try:
                raw_text = (page.extract_text() or "").strip()
            except Exception as exc:
                raise PdfConversionError(
                    f"Failed to extract text from PDF: {exc}"
                ) from exc
            if raw_text:
                page_texts.append(raw_text)

            annots = page.get("/Annots")
            if not annots:
                continue
            try:
                annot_list = annots.get_object() if hasattr(annots, "get_object") else annots
                if not isinstance(annot_list, Sequence) or isinstance(annot_list, (str, bytes)):
                    continue
                for annot_ref in annot_list:
                    try:
                        annot = (
                            annot_ref.get_object()
                            if hasattr(annot_ref, "get_object")
                            else annot_ref
                        )
                        if not hasattr(annot, "get") or annot.get("/Subtype") != "/Link":
                            continue
                        action = annot.get("/A")
                        if action is None:
                            continue
                        action_obj = (
                            action.get_object() if hasattr(action, "get_object") else action
                        )
                        if not hasattr(action_obj, "get") or action_obj.get("/S") != "/URI":
                            continue
                        raw_uri = action_obj.get("/URI")
                        if raw_uri is None:
                            continue
                        if hasattr(raw_uri, "get_object"):
                            raw_uri = raw_uri.get_object()
                        uri = str(raw_uri).strip()
                        if uri and uri not in seen_links:
                            seen_links.add(uri)
                            links.append(uri)
                    except Exception:
                        continue
            except Exception:
                continue
    except PdfConversionError:
        raise
    except Exception as exc:
        raise PdfConversionError(f"Failed to read PDF pages: {exc}") from exc

    return "\n\n".join(page_texts), links
