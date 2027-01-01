"""Unit and integration tests for strictly-offline OCR and multi-PDF batch extraction."""

from __future__ import annotations

import ast
from io import BytesIO
from pathlib import Path
import socket
import sys
from types import ModuleType
import zlib

from PIL import Image, ImageDraw, ImageFont
import pytest

from src.error_handler import ErrorLogger, explain_error
from src.pdf_extractor import (
    PDFBatchResult,
    PDFExtractionResult,
    _builtin_cv_ocr,
    _extract_images_from_pdf_bytes,
    extract_gst_invoice_from_pdf,
    extract_gst_invoices_batch,
    extract_text_from_pdf,
    parse_gst_invoice_text,
    run_local_ocr,
)


def _render_invoice_image(lines: list[str], *, width: int = 920, height: int = 560) -> Image.Image:
    font = ImageFont.load_default(size=24)
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    y = 24
    for line in lines:
        draw.text((30, y), line, fill="black", font=font)
        y += 38
    return img


def _build_dct_scanned_pdf(img: Image.Image) -> bytes:
    """Create a real image-only PDF with Pillow (`/Filter /DCTDecode`)."""
    buf = BytesIO()
    img.save(buf, format="PDF")
    return buf.getvalue()


def _build_flate_scanned_pdf(img: Image.Image, *, mode: str = "RGB", array_filter: bool = True) -> bytes:
    """Create a minimal valid PDF with a `/Subtype /Image` `/FlateDecode` XObject."""
    converted = img.convert(mode)
    w, h = converted.size
    raw_pixels = converted.tobytes()
    compressed = zlib.compress(raw_pixels)
    cs_name = "/DeviceGray" if mode == "L" else "/DeviceRGB"
    filter_spec = "/Filter [/FlateDecode]" if array_filter else "/Filter /FlateDecode"

    content_stream = f"q {w} 0 0 {h} 0 0 cm /Im0 Do Q\n".encode("ascii")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            f"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] "
            f"/Resources << /XObject << /Im0 5 0 R >> >> /Contents 4 0 R >>\nendobj\n"
        ).encode("ascii"),
        (
            f"4 0 obj\n<< /Length {len(content_stream)} >>\nstream\n".encode("ascii")
            + content_stream
            + b"\nendstream\nendobj\n"
        ),
        (
            f"5 0 obj\n<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
            f"/ColorSpace {cs_name} /BitsPerComponent 8 {filter_spec} /Length {len(compressed)} >>\nstream\n"
        ).encode("ascii")
        + compressed
        + b"\nendstream\nendobj\n",
    ]
    return _assemble_pdf(objects)


def _build_digital_flate_pdf(lines: list[str], *, use_tj_array: bool = True) -> bytes:
    """Build a valid digital PDF with a `/FlateDecode` text content stream."""
    stream_cmds: list[str] = ["BT", "/F1 12 Tf", "50 750 Td"]
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx > 0:
            stream_cmds.append("0 -18 Td")
        if use_tj_array and " " in escaped:
            parts = escaped.split(" ")
            tj_tokens = " -180 ".join(f"({p})" for p in parts)
            stream_cmds.append(f"[{tj_tokens}] TJ")
        else:
            stream_cmds.append(f"({escaped}) Tj")
    stream_cmds.append("ET")
    raw_stream = "\n".join(stream_cmds).encode("latin-1")
    compressed = zlib.compress(raw_stream)

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>\nendobj\n"
        ),
        (
            f"4 0 obj\n<< /Filter [/FlateDecode] /Length {len(compressed)} >>\nstream\n".encode("ascii")
            + compressed
            + b"\nendstream\nendobj\n"
        ),
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    return _assemble_pdf(objects)


def _build_blank_pdf() -> bytes:
    content = b"q Q\n"
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>\nendobj\n",
        f"4 0 obj\n<< /Length {len(content)} >>\nstream\n{content.decode()}endstream\nendobj\n".encode("ascii"),
    ]
    return _assemble_pdf(objects)


def _assemble_pdf(objects: list[bytes]) -> bytes:
    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(buf)


class _OneShotBinaryStream:
    """Custom BinaryIO-like wrapper that exhausts after a single `.read()` call."""

    def __init__(self, payload: bytes) -> None:
        self._buf = BytesIO(payload)
        self.read_calls = 0

    def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        return self._buf.read(size)


class TestOfflineGuarantee:
    def test_pdf_extractor_imports_no_network_libraries(self):
        src_path = Path(__file__).resolve().parent.parent / "src" / "pdf_extractor.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        forbidden = {"requests", "urllib", "httpx", "socket", "http"}
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert imported.isdisjoint(forbidden), f"Forbidden network import(s) found: {imported & forbidden}"

    def test_ocr_and_batch_make_zero_network_calls_when_sockets_blocked(self, monkeypatch):
        def _block_network(*args, **kwargs):
            raise AssertionError("Network access is strictly forbidden during PDF/OCR extraction!")

        monkeypatch.setattr(socket, "socket", _block_network)
        monkeypatch.setattr(socket, "create_connection", _block_network)

        img = _render_invoice_image(
            [
                "TAX INVOICE (SALES)",
                "SELLER / SUPPLIER",
                "Test Company",
                "Invoice No: INV-OFF-01",
                "Invoice Date: 2026-04-01",
                "Ref No: OFF01",
                "BILL TO / BUYER",
                "Local Buyer Pvt Ltd",
                "Taxable Value INR 5,000.00",
                "Output CGST @ 9% INR 450.00",
                "Output SGST @ 9% INR 450.00",
                "Grand Total INR 5,900.00",
            ]
        )
        pdf_bytes = _build_dct_scanned_pdf(img)
        result = extract_gst_invoice_from_pdf(pdf_bytes, company_name="Test Company")
        assert result["ref_no"] == "OFF01"
        assert result["taxable_amount"] == 5000.0

    def test_easyocr_hook_enforces_download_enabled_false(self, monkeypatch):
        captured: dict[str, object] = {}

        class _FakeReader:
            def __init__(self, langs, **kwargs):
                captured["langs"] = langs
                captured["kwargs"] = kwargs

            def readtext(self, arr, detail=0, paragraph=False):
                return ["TAX INVOICE (SALES)", "Invoice No: INV-E1", "Grand Total INR 1,000.00"]

        fake_mod = ModuleType("easyocr")
        fake_mod.Reader = _FakeReader  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "easyocr", fake_mod)

        img = Image.new("RGB", (100, 40), "white")
        text = run_local_ocr([img], ocr_engine="easyocr")
        assert "INV-E1" in text
        assert captured["kwargs"] == {"gpu": False, "download_enabled": False, "verbose": False}


class TestScannedPDFAndLocalOCR:
    def test_builtin_cv_ocr_extracts_dct_jpeg_scanned_pdf(self):
        img = _render_invoice_image(
            [
                "TAX INVOICE (SALES)",
                "SELLER / SUPPLIER",
                "Test Company",
                "Invoice No: INV-2026-001",
                "Invoice Date: 2026-04-01",
                "Ref No: S001",
                "BILL TO / BUYER",
                "Apex Traders",
                "Taxable Value INR 10,000.00",
                "Output CGST @ 9% INR 900.00",
                "Output SGST @ 9% INR 900.00",
                "Grand Total INR 11,800.00",
                "Narration: Intra-state sale of services",
            ]
        )
        pdf_bytes = _build_dct_scanned_pdf(img)
        extracted_images = _extract_images_from_pdf_bytes(pdf_bytes)
        assert len(extracted_images) == 1

        text = extract_text_from_pdf(pdf_bytes, ocr_engine="builtin")
        assert "\n" in text
        row = extract_gst_invoice_from_pdf(pdf_bytes, company_name="Test Company", ocr_engine="builtin")
        assert row["voucher_type"] == "Sales"
        assert row["ref_no"] == "S001"
        assert row["bill_name"] == "INV-2026-001"
        assert row["date"] == "2026-04-01"
        assert row["party_ledger"] == "Apex Traders"
        assert row["taxable_amount"] == 10000.0
        assert row["gst_type"] == "INTRA"
        assert row["gst_rate"] == 18.0

    @pytest.mark.parametrize("mode,array_filter", [("RGB", True), ("L", False), ("RGBA", True)])
    def test_flate_scanned_pdf_image_extraction_and_builtin_ocr(self, mode: str, array_filter: bool):
        img = _render_invoice_image(
            [
                "TAX INVOICE (PURCHASE BILL)",
                "SELLER / SUPPLIER",
                "Cloud Infra Ltd",
                "Invoice No: BILL-505",
                "Invoice Date: 2026-04-02",
                "Ref No: P505",
                "BILL TO / BUYER",
                "Test Company",
                "Taxable Value INR 12,000.00",
                "Input IGST @ 5% INR 600.00",
                "Grand Total INR 12,600.00",
            ]
        )
        pdf_bytes = _build_flate_scanned_pdf(img, mode=mode, array_filter=array_filter)
        imgs = _extract_images_from_pdf_bytes(pdf_bytes)
        assert len(imgs) == 1

        row = extract_gst_invoice_from_pdf(pdf_bytes, company_name="Test Company")
        assert row["voucher_type"] == "Purchase"
        assert row["ref_no"] == "P505"
        assert row["bill_name"] == "BILL-505"
        assert row["date"] == "2026-04-02"
        assert row["party_ledger"] == "Cloud Infra Ltd"
        assert row["taxable_amount"] == 12000.0
        assert row["gst_type"] == "INTER"
        assert row["gst_rate"] == 5.0

    def test_injected_callable_ocr_engine_is_used(self):
        img = Image.new("RGB", (120, 60), "white")
        pdf_bytes = _build_flate_scanned_pdf(img, mode="RGB")
        calls: list[tuple[int, int]] = []

        def _fake_local_ocr(image: Image.Image) -> str:
            calls.append(image.size)
            return "\n".join(
                [
                    "TAX INVOICE (SALES)",
                    "BILL TO / BUYER",
                    "Sunrise Retail",
                    "Invoice No: INV-CALL-9",
                    "Invoice Date: 2026-04-01",
                    "Taxable Value INR 4,000.00",
                    "Output IGST @ 18% INR 720.00",
                    "Grand Total INR 4,720.00",
                ]
            )

        row = extract_gst_invoice_from_pdf(pdf_bytes, ocr_engine=_fake_local_ocr)
        assert calls == [(120, 60)]
        assert row["ref_no"] == "INV-CALL-9"
        assert row["party_ledger"] == "Sunrise Retail"
        assert row["taxable_amount"] == 4000.0
        assert row["gst_type"] == "INTER"
        assert row["gst_rate"] == 18.0

    def test_rapidocr_and_pytesseract_hooks_and_invalid_engine_error(self, monkeypatch):
        class _FakeRapidOCR:
            def __call__(self, arr):
                return [([[0, 0], [10, 0], [10, 10], [0, 10]], "Invoice No: RAP-1", 0.99)], None

        rapid_mod = ModuleType("rapidocr_onnxruntime")
        rapid_mod.RapidOCR = _FakeRapidOCR  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", rapid_mod)

        img = Image.new("RGB", (40, 20), "white")
        assert run_local_ocr([img], ocr_engine="rapidocr") == "Invoice No: RAP-1"

        tess_mod = ModuleType("pytesseract")
        tess_mod.image_to_string = lambda im: "Invoice No: TESS-1"  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "pytesseract", tess_mod)
        assert run_local_ocr([img], ocr_engine="tesseract") == "Invoice No: TESS-1"

        with pytest.raises(ValueError, match="Unsupported OCR engine"):
            run_local_ocr([img], ocr_engine="cloud_openai")


class TestDigitalFallbackAndStreamBuffering:
    def test_digital_flate_stream_fallback_and_binaryio_buffering(self):
        digital_pdf = _build_digital_flate_pdf(
            [
                "TAX INVOICE (PURCHASE)",
                "SELLER / SUPPLIER",
                "Metro Logistics",
                "Invoice No: INV-DIG-77",
                "Invoice Date: 2026-04-01",
                "Ref No: D077",
                "BILL TO / BUYER",
                "Test Company",
                "Taxable Value INR 15,000.00",
                "Input CGST @ 9% INR 1,350.00",
                "Input SGST @ 9% INR 1,350.00",
                "Grand Total INR 17,700.00",
            ]
        )
        stream = _OneShotBinaryStream(digital_pdf)
        row = extract_gst_invoice_from_pdf(stream, company_name="Test Company")
        assert stream.read_calls == 1
        assert row["voucher_type"] == "Purchase"
        assert row["ref_no"] == "D077"
        assert row["party_ledger"] == "Metro Logistics"
        assert row["taxable_amount"] == 15000.0
        assert row["gst_type"] == "INTRA"
        assert row["gst_rate"] == 18.0

    def test_binaryio_buffering_works_for_scanned_pdf_fallback(self):
        img = _render_invoice_image(
            [
                "TAX INVOICE (SALES)",
                "BILL TO / BUYER",
                "Beacon Corp",
                "Invoice No: INV-STR-12",
                "Invoice Date: 2026-04-01",
                "Grand Total INR 2,500.00",
            ]
        )
        stream = _OneShotBinaryStream(_build_dct_scanned_pdf(img))
        row = extract_gst_invoice_from_pdf(stream)
        assert stream.read_calls == 1
        assert row["ref_no"] == "INV-STR-12"
        assert row["taxable_amount"] == 2500.0
        assert row["gst_type"] == "EXEMPT"

    def test_allow_ocr_false_preserves_scanned_pdf_friendly_error(self):
        img = _render_invoice_image(["TAX INVOICE (SALES)", "Invoice No: INV-NOOCR"])
        pdf_bytes = _build_dct_scanned_pdf(img)

        with pytest.raises(ValueError, match="No selectable text found in PDF") as exc_info:
            extract_text_from_pdf(pdf_bytes, allow_ocr=False)

        friendly = explain_error(exc_info.value)
        assert friendly.category == "SCANNED_PDF"

    def test_blank_pdf_raises_scanned_pdf_error_and_corrupt_bytes_fail(self):
        blank_pdf = _build_blank_pdf()
        with pytest.raises(ValueError, match="No selectable text found in PDF"):
            extract_text_from_pdf(blank_pdf)

        with pytest.raises(ValueError, match="Invalid or corrupt PDF"):
            extract_text_from_pdf(b"not a pdf at all")


class TestCreditDebitNotesAndBatchExtraction:
    def test_parse_credit_note_and_debit_note(self):
        cn_text = """
        CREDIT NOTE (SALES RETURN)
        SELLER / SUPPLIER
        Test Company
        BILL TO / BUYER
        Apex Traders
        Credit Note No: CN-2026-01
        Credit Note Date: 2026-04-02
        Ref No: CN001
        Taxable Value INR 2,000.00
        Output CGST @ 9% INR 180.00
        Output SGST @ 9% INR 180.00
        Grand Total INR 2,360.00
        Narration: Goods returned by Apex Traders
        """
        cn = parse_gst_invoice_text(cn_text, company_name="Test Company")
        assert cn["voucher_type"] == "Credit Note"
        assert cn["base_ledger"] == "Sales"
        assert cn["ref_no"] == "CN001"
        assert cn["bill_name"] == "CN-2026-01"
        assert cn["date"] == "2026-04-02"
        assert cn["party_ledger"] == "Apex Traders"
        assert cn["taxable_amount"] == 2000.0
        assert cn["gst_type"] == "INTRA"
        assert cn["gst_rate"] == 18.0

        dn_text = """
        DEBIT NOTE (PURCHASE RETURN)
        SELLER / SUPPLIER
        Cloud Infra Pvt Ltd
        BILL TO / BUYER
        Test Company
        Debit Note No: DN-2026-09
        Debit Note Date: 2026-04-02
        Ref No: DN009
        Taxable Value INR 5,000.00
        Input IGST @ 18% INR 900.00
        Grand Total INR 5,900.00
        """
        dn = parse_gst_invoice_text(dn_text, company_name="Test Company")
        assert dn["voucher_type"] == "Debit Note"
        assert dn["base_ledger"] == "Purchase"
        assert dn["ref_no"] == "DN009"
        assert dn["bill_name"] == "DN-2026-09"
        assert dn["date"] == "2026-04-02"
        assert dn["party_ledger"] == "Cloud Infra Pvt Ltd"
        assert dn["taxable_amount"] == 5000.0
        assert dn["gst_type"] == "INTER"
        assert dn["gst_rate"] == 18.0

    def test_batch_extraction_isolates_failures_and_logs_friendly_errors(self, tmp_path: Path):
        err_logger = ErrorLogger(audit_dir=tmp_path)

        digital_pdf = _build_digital_flate_pdf(
            [
                "TAX INVOICE (SALES)",
                "BILL TO / BUYER",
                "Delta Retail",
                "Invoice No: INV-B1",
                "Invoice Date: 2026-04-01",
                "Taxable Value INR 3,000.00",
                "Output IGST @ 18% INR 540.00",
                "Grand Total INR 3,540.00",
            ]
        )
        scanned_cn_img = _render_invoice_image(
            [
                "CREDIT NOTE",
                "SELLER / SUPPLIER",
                "Test Company",
                "BILL TO / BUYER",
                "Zenith Corp",
                "Credit Note No: CN-B2",
                "Date: 2026-04-02",
                "Taxable Value INR 1,500.00",
                "Output CGST @ 9% INR 135.00",
                "Output SGST @ 9% INR 135.00",
                "Grand Total INR 1,770.00",
            ]
        )
        scanned_cn_pdf = _build_flate_scanned_pdf(scanned_cn_img, mode="RGB")
        corrupt_pdf = b"%PDF-1.4\ncorrupt-payload-without-objects"
        blank_pdf = _build_blank_pdf()

        batch: PDFBatchResult = extract_gst_invoices_batch(
            [
                ("digital_sales.pdf", BytesIO(digital_pdf)),
                ("scanned_cn.pdf", scanned_cn_pdf),
                ("corrupt.pdf", corrupt_pdf),
                ("empty_scan.pdf", blank_pdf),
            ],
            company_name="Test Company",
            error_logger=err_logger,
            actor_username="preparer_alice",
        )

        assert batch.total == 4
        assert batch.succeeded == 2
        assert batch.failed == 2
        assert len(batch.valid_rows) == 2
        assert len(batch.errors) == 2

        r0, r1, r2, r3 = batch.results
        assert isinstance(r0, PDFExtractionResult) and r0.ok and r0.extraction_method == "digital"
        assert r0.data["ref_no"] == "INV-B1"
        assert r0.data["voucher_type"] == "Sales"

        assert r1.ok and r1.extraction_method == "ocr" and r1.ocr_engine_used == "builtin"
        assert r1.data["voucher_type"] == "Credit Note"
        assert r1.data["ref_no"] == "CN-B2"
        assert r1.data["party_ledger"] == "Zenith Corp"
        assert r1.data["taxable_amount"] == 1500.0

        assert not r2.ok and r2.error is not None
        assert not r3.ok and r3.error is not None
        assert r3.error.category == "SCANNED_PDF"

        logged_errors = err_logger.read_events()
        assert len(logged_errors) == 2
        assert all(ev["actor_username"] == "preparer_alice" for ev in logged_errors)
        assert [ev["context"] for ev in logged_errors] == ["corrupt.pdf", "empty_scan.pdf"]
