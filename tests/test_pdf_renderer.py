import io
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import pytest
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    TextStringObject,
)

from backend.services import pdf_renderer
from backend.services.pdf_renderer import (
    LibreOfficeUnavailableError,
    PdfConversionError,
    PdfLayoutMetrics,
    PdfRenderResult,
    convert_docx_to_pdf,
    extract_pdf_links_and_text,
    find_libreoffice_binary,
    is_libreoffice_available,
    measure_pdf_layout,
    render_docx_to_pdf,
)


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_synthetic_pdf(
    pages: Sequence[Sequence[Tuple[float, float, str]]],
    links: Sequence[str] = (),
    *,
    page_width: float = 612.0,
    page_height: float = 792.0,
    ctm: Optional[Tuple[float, float, float, float, float, float]] = None,
) -> bytes:
    """Build a minimal real PDF in memory using pypdf for offline testing."""
    writer = PdfWriter()
    font_ref = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )

    for page_idx, page_items in enumerate(pages):
        page = writer.add_blank_page(width=page_width, height=page_height)
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject(
                    {
                        NameObject("/F1"): font_ref,
                    }
                ),
            }
        )

        ops: List[str] = []
        if ctm is not None:
            a, b, c, d, e, f = ctm
            ops.append(f"q {a} {b} {c} {d} {e} {f} cm")
        for x, y, text in page_items:
            escaped = _pdf_escape(text)
            ops.append(f"BT /F1 10 Tf 1 0 0 1 {x:.2f} {y:.2f} Tm ({escaped}) Tj ET")
        if ctm is not None:
            ops.append("Q")

        if ops:
            stream = DecodedStreamObject()
            stream.set_data("\n".join(ops).encode("latin-1"))
            page[NameObject("/Contents")] = writer._add_object(stream)

        if page_idx == 0 and links:
            annots = ArrayObject()
            for uri in links:
                action_ref = writer._add_object(
                    DictionaryObject(
                        {
                            NameObject("/Type"): NameObject("/Action"),
                            NameObject("/S"): NameObject("/URI"),
                            NameObject("/URI"): TextStringObject(uri),
                        }
                    )
                )
                annot_ref = writer._add_object(
                    DictionaryObject(
                        {
                            NameObject("/Type"): NameObject("/Annot"),
                            NameObject("/Subtype"): NameObject("/Link"),
                            NameObject("/Rect"): ArrayObject(
                                [
                                    FloatObject(50),
                                    FloatObject(700),
                                    FloatObject(220),
                                    FloatObject(712),
                                ]
                            ),
                            NameObject("/A"): action_ref,
                        }
                    )
                )
                annots.append(annot_ref)
            page[NameObject("/Annots")] = writer._add_object(annots)

    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_measure_pdf_layout_single_page_fill_ratios():
    # US Letter = 792 pt tall. Default margins = 0.28 in (20.16 pt) top & bottom.
    # top_edge = 771.84, bottom_edge = 20.16, printable_height = 751.68.
    top_edge = 792.0 - (0.28 * 72.0)
    printable_height = top_edge - (0.28 * 72.0)

    # Half-full page (~0.50 fill)
    y_half = top_edge - (0.50 * printable_height)
    half_pdf = _build_synthetic_pdf(
        [[(36.0, top_edge - 12.0, "Header Name"), (36.0, y_half, "Midpage bullet text")]]
    )
    half_metrics = measure_pdf_layout(half_pdf)
    assert isinstance(half_metrics, PdfLayoutMetrics)
    assert half_metrics.page_count == 1
    assert half_metrics.page_height_pt == pytest.approx(792.0, abs=0.1)
    assert half_metrics.fill_ratio == pytest.approx(0.50, abs=0.02)
    assert half_metrics.min_y_pt == pytest.approx(y_half, abs=0.5)
    assert half_metrics.max_y_pt == pytest.approx(top_edge - 12.0, abs=0.5)
    assert half_metrics.text_char_count > 10

    # Well-filled page (~0.90 fill)
    y_ninety = top_edge - (0.90 * printable_height)
    full_pdf = _build_synthetic_pdf(
        [[(36.0, top_edge - 10.0, "Top Line"), (36.0, y_ninety, "Bottom Education Line")]]
    )
    full_metrics = measure_pdf_layout(full_pdf)
    assert full_metrics.page_count == 1
    assert full_metrics.fill_ratio == pytest.approx(0.90, abs=0.02)

    # Empty page (0.0 fill)
    empty_pdf = _build_synthetic_pdf([[]])
    empty_metrics = measure_pdf_layout(empty_pdf)
    assert empty_metrics.page_count == 1
    assert empty_metrics.fill_ratio == 0.0
    assert empty_metrics.min_y_pt == pytest.approx(top_edge, abs=0.1)
    assert empty_metrics.max_y_pt == pytest.approx(top_edge, abs=0.1)
    assert empty_metrics.text_char_count == 0

    # 2-page PDF
    two_page_pdf = _build_synthetic_pdf(
        [
            [(36.0, 740.0, "Page one top"), (36.0, 40.0, "Page one bottom")],
            [(36.0, 740.0, "Page two overflow line")],
        ]
    )
    two_page_metrics = measure_pdf_layout(two_page_pdf)
    assert two_page_metrics.page_count == 2
    assert two_page_metrics.fill_ratio > 0.90


def test_measure_pdf_layout_handles_affine_ctm_and_corrupt_pdf():
    # Non-identity CTM: scale by 0.5 and translate Y by +200 pt.
    # For tm=(1,0,0,1, 40, 200), page y = 0*40 + 0.5*200 + 200 = 300.0 pt.
    ctm_pdf = _build_synthetic_pdf(
        [[(40.0, 200.0, "Scaled CTM text")]],
        ctm=(0.5, 0.0, 0.0, 0.5, 10.0, 200.0),
    )
    metrics = measure_pdf_layout(ctm_pdf)
    assert metrics.page_count == 1
    assert metrics.min_y_pt == pytest.approx(300.0, abs=0.5)
    assert metrics.max_y_pt == pytest.approx(300.0, abs=0.5)

    with pytest.raises(PdfConversionError):
        measure_pdf_layout(b"not a valid pdf document")

    # 0-page PDF
    empty_writer = PdfWriter()
    buf = io.BytesIO()
    empty_writer.write(buf)
    with pytest.raises(PdfConversionError, match="0 pages"):
        measure_pdf_layout(buf.getvalue())


def test_extract_pdf_links_and_text():
    pdf_bytes = _build_synthetic_pdf(
        [
            [
                (36.0, 750.0, "Jane Doe"),
                (36.0, 730.0, "LinkedIn | GitHub | Portfolio"),
            ],
            [
                (36.0, 750.0, "Second Page Summary"),
            ],
        ],
        links=[
            "https://linkedin.com/in/janedoe",
            "https://github.com/janedoe",
            "https://linkedin.com/in/janedoe",  # duplicate should be deduplicated
            "https://janedoe.dev",
        ],
    )

    text, links = extract_pdf_links_and_text(pdf_bytes)
    assert "Jane Doe" in text
    assert "Second Page Summary" in text
    assert links == [
        "https://linkedin.com/in/janedoe",
        "https://github.com/janedoe",
        "https://janedoe.dev",
    ]

    with pytest.raises(PdfConversionError):
        extract_pdf_links_and_text(b"corrupt-pdf-data")


def test_find_libreoffice_binary_prefers_env_var_and_handles_missing(monkeypatch, tmp_path):
    fake_bin = tmp_path / "custom-soffice"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setenv("LIBREOFFICE_PATH", str(fake_bin))
    monkeypatch.setattr(pdf_renderer.shutil, "which", lambda _name: None)
    monkeypatch.setattr(pdf_renderer, "_FALLBACK_BINARY_PATHS", ())

    assert find_libreoffice_binary() == str(fake_bin)
    assert is_libreoffice_available() is True

    # Non-existent env var + no PATH + no fallbacks -> None
    monkeypatch.setenv("LIBREOFFICE_PATH", str(tmp_path / "does-not-exist"))
    assert find_libreoffice_binary() is None
    assert is_libreoffice_available() is False

    monkeypatch.delenv("LIBREOFFICE_PATH", raising=False)
    assert find_libreoffice_binary() is None
    assert is_libreoffice_available() is False


def test_convert_docx_to_pdf_missing_binary_raises_unavailable(monkeypatch):
    monkeypatch.setattr(pdf_renderer, "find_libreoffice_binary", lambda: None)

    with pytest.raises(LibreOfficeUnavailableError):
        convert_docx_to_pdf(b"PK\x03\x04fake-docx-bytes")

    with pytest.raises(LibreOfficeUnavailableError):
        convert_docx_to_pdf(b"PK\x03\x04fake-docx-bytes", binary_path="   ")

    with pytest.raises(ValueError):
        convert_docx_to_pdf(b"")

    with pytest.raises(ValueError):
        convert_docx_to_pdf(
            b"PK\x03\x04fake-docx-bytes",
            timeout_seconds=float("nan"),
            binary_path="/fake/soffice",
        )

    with pytest.raises(ValueError):
        convert_docx_to_pdf(
            b"PK\x03\x04fake-docx-bytes",
            timeout_seconds=float("inf"),
            binary_path="/fake/soffice",
        )


def test_convert_docx_to_pdf_invokes_isolated_profile_and_returns_pdf(monkeypatch):
    synthetic_pdf = _build_synthetic_pdf([[(36.0, 740.0, "Rendered Resume Content")]])
    captured = {}

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            captured["cmd"] = list(cmd)
            captured["kwargs"] = dict(kwargs)
            self.returncode = 0
            self.pid = 99999

            outdir_idx = cmd.index("--outdir")
            outdir = Path(cmd[outdir_idx + 1])
            captured["outdir"] = outdir
            input_path = Path(cmd[-1])
            captured["input_exists_during_run"] = input_path.is_file()
            (outdir / "input.pdf").write_bytes(synthetic_pdf)

        def communicate(self, timeout=None):
            captured["timeout"] = timeout
            return b"", b""

        def kill(self):
            captured["killed"] = True

    monkeypatch.setattr(pdf_renderer.subprocess, "Popen", FakePopen)

    result = render_docx_to_pdf(
        b"PK\x03\x04fake-docx",
        timeout_seconds=12.5,
        binary_path="/fake/soffice",
    )

    assert isinstance(result, PdfRenderResult)
    assert result.pdf_bytes == synthetic_pdf
    assert result.metrics.page_count == 1
    assert result.metrics.text_char_count > 0

    cmd = captured["cmd"]
    assert cmd[0] == "/fake/soffice"
    assert "--headless" in cmd
    assert "--nologo" in cmd
    assert "--nodefault" in cmd
    assert "--nofirststartwizard" in cmd
    assert "--norestore" in cmd
    conv_idx = cmd.index("--convert-to")
    assert cmd[conv_idx + 1] == "pdf:writer_pdf_Export"

    profile_args = [arg for arg in cmd if arg.startswith("-env:UserInstallation=")]
    assert len(profile_args) == 1
    profile_uri = profile_args[0].split("=", 1)[1]
    assert profile_uri.startswith("file://")

    env = captured["kwargs"]["env"]
    outdir = captured["outdir"]
    assert Path(env["HOME"]) == outdir
    assert Path(env["TMPDIR"]) == outdir
    if os.name == "nt":
        assert Path(env["USERPROFILE"]) == outdir
        assert Path(env["TEMP"]) == outdir
        assert Path(env["TMP"]) == outdir

    assert captured["timeout"] == 12.5
    assert captured["input_exists_during_run"] is True
    # Temp directory must be cleaned up after conversion finishes.
    assert not outdir.exists()


def test_convert_docx_to_pdf_timeout_kills_process_and_raises(monkeypatch):
    state = {"killed": False, "communicate_calls": 0}

    class HangingPopen:
        def __init__(self, cmd, **kwargs):
            self.returncode = None
            self.pid = -1

        def communicate(self, timeout=None):
            state["communicate_calls"] += 1
            if state["communicate_calls"] == 1:
                raise subprocess.TimeoutExpired(cmd=["soffice"], timeout=timeout or 1.0)
            return b"", b""

        def kill(self):
            state["killed"] = True

    monkeypatch.setattr(pdf_renderer.subprocess, "Popen", HangingPopen)

    with pytest.raises(PdfConversionError, match="timed out"):
        convert_docx_to_pdf(
            b"PK\x03\x04fake-docx",
            timeout_seconds=0.25,
            binary_path="/fake/soffice",
        )

    assert state["killed"] is True
    assert state["communicate_calls"] >= 2


def test_convert_docx_to_pdf_rejects_corrupt_non_pdf_output_and_nonzero_exit(monkeypatch):
    # Case 1: non-zero exit code
    class FailingPopen:
        def __init__(self, cmd, **kwargs):
            self.returncode = 1
            self.pid = -1

        def communicate(self, timeout=None):
            return b"", b"Error: source file could not be loaded"

        def kill(self):
            pass

    monkeypatch.setattr(pdf_renderer.subprocess, "Popen", FailingPopen)
    with pytest.raises(PdfConversionError, match="exit code 1"):
        convert_docx_to_pdf(b"PK\x03\x04fake-docx", binary_path="/fake/soffice")

    # Case 2: exit code 0 but corrupt non-%PDF- output
    class CorruptOutputPopen:
        def __init__(self, cmd, **kwargs):
            self.returncode = 0
            self.pid = -1
            outdir = Path(cmd[cmd.index("--outdir") + 1])
            (outdir / "input.pdf").write_bytes(b"<html>not a pdf</html>")

        def communicate(self, timeout=None):
            return b"", b""

        def kill(self):
            pass

    monkeypatch.setattr(pdf_renderer.subprocess, "Popen", CorruptOutputPopen)
    with pytest.raises(PdfConversionError, match="corrupt|invalid"):
        convert_docx_to_pdf(b"PK\x03\x04fake-docx", binary_path="/fake/soffice")


def test_convert_docx_to_pdf_serializes_concurrent_calls(monkeypatch):
    synthetic_pdf = _build_synthetic_pdf([[(36.0, 740.0, "Serialized PDF")]])
    counter_lock = threading.Lock()
    active_count = 0
    max_concurrent = 0
    completed = 0

    class SlowFakePopen:
        def __init__(self, cmd, **kwargs):
            nonlocal active_count, max_concurrent
            with counter_lock:
                active_count += 1
                if active_count > max_concurrent:
                    max_concurrent = active_count
            self.returncode = 0
            self.pid = -1
            self._outdir = Path(cmd[cmd.index("--outdir") + 1])

        def communicate(self, timeout=None):
            nonlocal active_count, completed
            try:
                time.sleep(0.08)
                (self._outdir / "input.pdf").write_bytes(synthetic_pdf)
                with counter_lock:
                    completed += 1
                return b"", b""
            finally:
                with counter_lock:
                    active_count -= 1

        def kill(self):
            pass

    monkeypatch.setattr(pdf_renderer.subprocess, "Popen", SlowFakePopen)

    errors: List[Exception] = []
    results: List[bytes] = []

    def worker():
        try:
            out = convert_docx_to_pdf(b"PK\x03\x04fake-docx", binary_path="/fake/soffice")
            results.append(out)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not errors
    assert completed == 2
    assert len(results) == 2
    assert max_concurrent == 1


def test_encrypted_and_missing_pages_catalog_pdfs_raise_conversion_error():
    # Encrypted PDF (pypdf raises FileNotDecryptedError when accessing reader.pages)
    enc_writer = PdfWriter()
    enc_writer.add_blank_page(width=612.0, height=792.0)
    enc_writer.encrypt("secret-password", algorithm="RC4-40")
    enc_buf = io.BytesIO()
    enc_writer.write(enc_buf)
    encrypted_pdf = enc_buf.getvalue()

    with pytest.raises(PdfConversionError):
        measure_pdf_layout(encrypted_pdf)

    with pytest.raises(PdfConversionError):
        extract_pdf_links_and_text(encrypted_pdf)

    # Structurally minimal PDF with /Catalog root missing /Pages entry
    no_pages_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog >>\nendobj\n"
        b"xref\n0 2\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"trailer\n<< /Size 2 /Root 1 0 R >>\n"
        b"startxref\n46\n"
        b"%%EOF\n"
    )

    with pytest.raises(PdfConversionError):
        measure_pdf_layout(no_pages_pdf)

    with pytest.raises(PdfConversionError):
        extract_pdf_links_and_text(no_pages_pdf)


def test_timeout_secondary_communicate_timeout_closes_pipes_and_raises(monkeypatch):
    class FakePipe:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    state = {
        "killed": False,
        "communicate_calls": 0,
        "wait_calls": 0,
        "stdout": FakePipe(),
        "stderr": FakePipe(),
        "taskkill_cmds": [],
    }

    class StubbornPopen:
        def __init__(self, cmd, **kwargs):
            self.returncode = None
            self.pid = 42424
            self.stdout = state["stdout"]
            self.stderr = state["stderr"]

        def communicate(self, timeout=None):
            state["communicate_calls"] += 1
            raise subprocess.TimeoutExpired(cmd=["soffice"], timeout=timeout or 1.0)

        def wait(self, timeout=None):
            state["wait_calls"] += 1
            raise subprocess.TimeoutExpired(cmd=["soffice"], timeout=timeout or 1.0)

        def kill(self):
            state["killed"] = True

    def fake_run(cmd, **kwargs):
        state["taskkill_cmds"].append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(pdf_renderer.subprocess, "Popen", StubbornPopen)
    monkeypatch.setattr(pdf_renderer.subprocess, "run", fake_run)

    with pytest.raises(PdfConversionError, match="timed out"):
        convert_docx_to_pdf(
            b"PK\x03\x04fake-docx",
            timeout_seconds=0.25,
            binary_path="/fake/soffice",
        )

    assert state["killed"] is True
    assert state["communicate_calls"] == 2
    assert state["wait_calls"] == 1
    assert state["stdout"].closed is True
    assert state["stderr"].closed is True
    if os.name == "nt":
        assert state["taskkill_cmds"] == [["taskkill", "/T", "/F", "/PID", "42424"]]
