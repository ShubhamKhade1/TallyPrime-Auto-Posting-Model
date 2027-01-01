"""Offline digital & scanned PDF GST invoice extractor with multi-PDF batch support.

Extracts GST invoice fields from:
1. Digital (selectable-text) PDFs via `pypdf` (if installed), `fitz` (PyMuPDF,
   if installed), or a built-in pure-Python PDF content stream fallback
   (supporting `/FlateDecode` via `zlib` and `Tj`/`TJ` text operators).
2. Scanned / image-only PDFs via strictly-offline local image extraction and a
   pluggable local OCR chain:
     (a) injected `Callable[[Image.Image], str]`,
     (b) `rapidocr_onnxruntime` (if installed),
     (c) `pytesseract` / local `tesseract` CLI (if installed),
     (d) `easyocr` with `download_enabled=False` (if installed),
     (e) built-in zero-network OpenCV + Pillow glyph/line OCR fallback.

Privacy & Offline Guarantee:
    This module never imports or calls `requests`, `urllib`, `httpx`, or any
    remote OCR/AI API. All invoice processing remains strictly local.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import BinaryIO, Callable, Sequence
import zlib

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from config import OCR_ENGINE as DEFAULT_OCR_ENGINE
from src.error_handler import ErrorLogger, FriendlyError, explain_error
from src.validator import _parse_date

_MONEY_RE = r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)"
_SUPPORTED_OCR_ENGINES = frozenset({"auto", "rapidocr", "tesseract", "easyocr", "builtin"})
_BASE_LEDGER_DEFAULTS: dict[str, str] = {
    "Sales": "Sales",
    "Purchase": "Purchase",
    "Credit Note": "Sales",
    "Debit Note": "Purchase",
}
_OCR_CHARSET = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789"
    ":-/.,@%()#&+_'\"*"
)


@dataclass
class PDFExtractionResult:
    """Extraction outcome for a single PDF inside a multi-PDF batch."""

    filename: str
    ok: bool
    data: dict[str, object] | None = None
    text: str = ""
    extraction_method: str = ""  # "digital" | "ocr" | ""
    ocr_engine_used: str = ""
    warnings: list[str] = field(default_factory=list)
    error: FriendlyError | None = None


@dataclass
class PDFBatchResult:
    """Aggregated outcome across a batch of uploaded PDFs."""

    results: list[PDFExtractionResult] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def succeeded(self) -> int:
        return sum(1 for item in self.results if item.ok)

    @property
    def failed(self) -> int:
        return sum(1 for item in self.results if not item.ok)

    @property
    def valid_rows(self) -> list[dict[str, object]]:
        return [item.data for item in self.results if item.ok and item.data is not None]

    @property
    def errors(self) -> list[PDFExtractionResult]:
        return [item for item in self.results if not item.ok]


# ---------------------------------------------------------------------------
# PDF Byte Buffering & Low-Level Stream Parsing (Pure Python, Offline)
# ---------------------------------------------------------------------------

def _read_pdf_bytes(source: str | Path | bytes | bytearray | BinaryIO) -> bytes:
    """Normalize any PDF input source to immutable bytes without exhausting streams."""
    if isinstance(source, (str, Path)):
        raw = Path(source).read_bytes()
    elif isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
    elif hasattr(source, "read"):
        data = source.read()
        if isinstance(data, str):
            raw = data.encode("latin-1", errors="ignore")
        else:
            raw = bytes(data)
    else:
        raise TypeError(f"Unsupported PDF source type: {type(source).__name__}")

    if not raw.strip():
        raise ValueError("Invalid or empty PDF file.")
    if b"%PDF" not in raw[:1024]:
        raise ValueError("Invalid or corrupt PDF file: missing %PDF header.")
    return raw


def _extract_preceding_dict(pdf_bytes: bytes, stream_kw_pos: int) -> bytes:
    """Locate the PDF dictionary `<< ... >>` immediately preceding `stream`."""
    window_start = max(0, stream_kw_pos - 4096)
    prefix = pdf_bytes[window_start:stream_kw_pos]
    end_idx = prefix.rfind(b">>")
    if end_idx == -1:
        return b""
    if prefix[end_idx + 2 :].strip():
        return b""

    depth = 0
    pos = end_idx
    while pos >= 0:
        two = prefix[pos : pos + 2]
        if two == b">>":
            depth += 1
            pos -= 2
        elif two == b"<<":
            depth -= 1
            if depth == 0:
                return prefix[pos : end_idx + 2]
            pos -= 2
        else:
            pos -= 1
    return b""


def _iter_pdf_streams(pdf_bytes: bytes) -> list[tuple[bytes, bytes]]:
    """Return `(header_dict_bytes, raw_stream_bytes)` pairs for every stream in `pdf_bytes`."""
    streams: list[tuple[bytes, bytes]] = []
    for match in re.finditer(rb"stream(?:\r\n|\n)", pdf_bytes):
        dict_bytes = _extract_preceding_dict(pdf_bytes, match.start())
        data_start = match.end()

        # Use explicit integer /Length when available (and unambiguous), else scan for endstream
        length_match = re.search(rb"/Length\s+(\d+)(?!\s+\d+\s+R)", dict_bytes)
        end_idx = pdf_bytes.find(b"endstream", data_start)
        if end_idx == -1:
            continue

        if length_match:
            declared_len = int(length_match.group(1))
            if data_start + declared_len <= end_idx:
                raw_stream = pdf_bytes[data_start : data_start + declared_len]
                streams.append((dict_bytes, raw_stream))
                continue

        raw_stream = pdf_bytes[data_start:end_idx]
        if raw_stream.endswith(b"\r\n"):
            raw_stream = raw_stream[:-2]
        elif raw_stream.endswith((b"\n", b"\r")):
            raw_stream = raw_stream[:-1]
        streams.append((dict_bytes, raw_stream))
    return streams


def _parse_filters(dict_bytes: bytes) -> list[str]:
    """Parse `/Filter /Name` or `/Filter [/Name1 /Name2]` from a PDF dictionary."""
    arr_match = re.search(rb"/Filter\s*\[(.*?)\]", dict_bytes, flags=re.DOTALL)
    if arr_match:
        return [
            name.decode("ascii", errors="ignore")
            for name in re.findall(rb"/([A-Za-z0-9]+)", arr_match.group(1))
        ]
    single_match = re.search(rb"/Filter\s*/([A-Za-z0-9]+)", dict_bytes)
    if single_match:
        return [single_match.group(1).decode("ascii", errors="ignore")]
    return []


def _decode_ascii85(data: bytes) -> bytes:
    import base64

    cleaned = data.strip()
    if cleaned.endswith(b"~>"):
        cleaned = cleaned[:-2]
    return base64.a85decode(cleaned, adobe=False)


def _decode_asciihex(data: bytes) -> bytes:
    cleaned = re.sub(rb"[^0-9A-Fa-f]", b"", data.split(b">", 1)[0])
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    return bytes.fromhex(cleaned.decode("ascii"))


def _decompress_flate(data: bytes) -> bytes:
    try:
        return zlib.decompress(data)
    except zlib.error:
        try:
            return zlib.decompressobj().decompress(data)
        except zlib.error:
            return zlib.decompress(data, -zlib.MAX_WBITS)


def _apply_stream_filters(raw_stream: bytes, filters: list[str]) -> tuple[bytes, list[str]]:
    """Apply non-image filters in order and return `(decoded_bytes, remaining_filters)`."""
    data = raw_stream
    remaining: list[str] = []
    for idx, flt in enumerate(filters):
        if flt in {"ASCII85Decode", "A85"}:
            data = _decode_ascii85(data)
        elif flt in {"ASCIIHexDecode", "AHx"}:
            data = _decode_asciihex(data)
        elif flt in {"FlateDecode", "Fl"}:
            data = _decompress_flate(data)
        else:
            remaining = filters[idx:]
            break
    return data, remaining


def _unfilter_png_predictor(
    pixel_bytes: bytes, *, predictor: int, columns: int, colors: int, bpc: int
) -> bytes:
    """Undo PNG row predictors (10..15) if present in /DecodeParms."""
    if predictor < 10 or columns <= 0:
        return pixel_bytes
    bytes_per_pixel = max(1, (colors * bpc + 7) // 8)
    row_bytes = (columns * colors * bpc + 7) // 8
    stride = row_bytes + 1
    if len(pixel_bytes) < stride:
        return pixel_bytes

    num_rows = len(pixel_bytes) // stride
    out = bytearray(num_rows * row_bytes)
    prev_row = bytearray(row_bytes)

    for r in range(num_rows):
        row_start = r * stride
        filt = pixel_bytes[row_start]
        cur = bytearray(pixel_bytes[row_start + 1 : row_start + stride])
        for i in range(row_bytes):
            a = cur[i - bytes_per_pixel] if i >= bytes_per_pixel else 0
            b = prev_row[i]
            c = prev_row[i - bytes_per_pixel] if i >= bytes_per_pixel else 0
            if filt == 1:
                cur[i] = (cur[i] + a) & 0xFF
            elif filt == 2:
                cur[i] = (cur[i] + b) & 0xFF
            elif filt == 3:
                cur[i] = (cur[i] + ((a + b) >> 1)) & 0xFF
            elif filt == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                cur[i] = (cur[i] + pr) & 0xFF
        out[r * row_bytes : (r + 1) * row_bytes] = cur
        prev_row = cur
    return bytes(out)


def _decode_pdf_literal(raw_bytes: bytes) -> str:
    """Decode PDF literal string bytes inside `(...)` handling standard escapes."""
    out = bytearray()
    i = 0
    n = len(raw_bytes)
    escapes = {
        ord("n"): ord("\n"),
        ord("r"): ord("\r"),
        ord("t"): ord("\t"),
        ord("b"): ord("\b"),
        ord("f"): ord("\f"),
        ord("("): ord("("),
        ord(")"): ord(")"),
        ord("\\"): ord("\\"),
    }
    while i < n:
        ch = raw_bytes[i]
        if ch != ord("\\"):
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        nxt = raw_bytes[i]
        if nxt in escapes:
            out.append(escapes[nxt])
            i += 1
        elif nxt in (ord("\r"), ord("\n")):
            # Line continuation
            if nxt == ord("\r") and i + 1 < n and raw_bytes[i + 1] == ord("\n"):
                i += 2
            else:
                i += 1
        elif ord("0") <= nxt <= ord("7"):
            oct_digits = bytes([nxt])
            i += 1
            for _ in range(2):
                if i < n and ord("0") <= raw_bytes[i] <= ord("7"):
                    oct_digits += bytes([raw_bytes[i]])
                    i += 1
                else:
                    break
            out.append(int(oct_digits, 8) & 0xFF)
        else:
            out.append(nxt)
            i += 1
    return out.decode("latin-1", errors="replace")


def _decode_pdf_hex_string(hex_bytes: bytes) -> str:
    cleaned = re.sub(rb"[^0-9A-Fa-f]", b"", hex_bytes)
    if not cleaned:
        return ""
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    raw = bytes.fromhex(cleaned.decode("ascii"))
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    return raw.decode("latin-1", errors="replace")


def _extract_text_from_content_stream(content: bytes) -> str:
    """Parse PDF content-stream text operators (`Tj`, `TJ`, `'`, `"`, `Td`, `Tm`, `T*`)."""
    if b"Tj" not in content and b"TJ" not in content and b"BT" not in content:
        return ""

    tokens: list[tuple[str, object]] = []
    i = 0
    n = len(content)

    while i < n:
        ch = content[i]
        # Skip whitespace
        if ch in b" \t\r\n\x00\x0c":
            i += 1
            continue
        # Skip comment
        if ch == ord("%"):
            nl = content.find(b"\n", i)
            i = n if nl == -1 else nl + 1
            continue
        # Literal string (...)
        if ch == ord("("):
            depth = 1
            i += 1
            start = i
            while i < n and depth > 0:
                c = content[i]
                if c == ord("\\"):
                    i += 2
                    continue
                if c == ord("("):
                    depth += 1
                elif c == ord(")"):
                    depth -= 1
                    if depth == 0:
                        break
                i += 1
            tokens.append(("STR", _decode_pdf_literal(content[start:i])))
            i += 1
            continue
        # Hex string <...> (not dictionary <<...>>)
        if ch == ord("<"):
            if i + 1 < n and content[i + 1] == ord("<"):
                tokens.append(("OP", "<<"))
                i += 2
                continue
            end_hex = content.find(b">", i + 1)
            if end_hex == -1:
                break
            tokens.append(("STR", _decode_pdf_hex_string(content[i + 1 : end_hex])))
            i = end_hex + 1
            continue
        if ch == ord(">") and i + 1 < n and content[i + 1] == ord(">"):
            tokens.append(("OP", ">>"))
            i += 2
            continue
        # Array [...] or dict/proc delimiters {...}
        if ch in (ord("["), ord("]"), ord("{"), ord("}")):
            tokens.append(("DELIM", chr(ch)))
            i += 1
            continue
        # Name /...
        if ch == ord("/"):
            j = i + 1
            while j < n and content[j] not in b" \t\r\n\x00\x0c[]()<>{}/%":
                j += 1
            tokens.append(("NAME", content[i:j].decode("latin-1", errors="replace")))
            i = j
            continue
        # Number or operator
        j = i
        while j < n and content[j] not in b" \t\r\n\x00\x0c[]()<>{}/%":
            j += 1
        if j == i:
            i += 1
            continue
        word = content[i:j].decode("latin-1", errors="replace")
        try:
            tokens.append(("NUM", float(word)))
        except ValueError:
            tokens.append(("OP", word))
        i = j

    lines: list[str] = []
    cur_parts: list[str] = []
    operands: list[tuple[str, object]] = []
    in_array = False
    array_items: list[tuple[str, object]] = []
    last_y: float | None = None

    def _flush_line() -> None:
        nonlocal cur_parts
        joined = "".join(cur_parts).strip()
        if joined:
            lines.append(joined)
        cur_parts = []

    for kind, val in tokens:
        if kind == "DELIM" and val == "[":
            in_array = True
            array_items = []
            continue
        if kind == "DELIM" and val == "]":
            in_array = False
            operands.append(("ARR", array_items))
            continue
        if in_array:
            array_items.append((kind, val))
            continue

        if kind != "OP":
            operands.append((kind, val))
            continue

        op = str(val)
        if op == "BT":
            last_y = None
        elif op == "ET":
            _flush_line()
            last_y = None
        elif op == "T*":
            _flush_line()
        elif op in {"Td", "TD"}:
            if len(operands) >= 2 and operands[-1][0] == "NUM" and operands[-2][0] == "NUM":
                tx = float(operands[-2][1])  # type: ignore[arg-type]
                ty = float(operands[-1][1])  # type: ignore[arg-type]
                if abs(ty) > 1e-3:
                    _flush_line()
                elif tx > 10.0 and cur_parts and not cur_parts[-1].endswith(" "):
                    cur_parts.append(" ")
        elif op == "Tm":
            if len(operands) >= 6 and operands[-1][0] == "NUM":
                y_val = float(operands[-1][1])  # type: ignore[arg-type]
                if last_y is not None and abs(y_val - last_y) > 1.0:
                    _flush_line()
                last_y = y_val
        elif op == "Tj":
            if operands and operands[-1][0] == "STR":
                cur_parts.append(str(operands[-1][1]))
        elif op in {"'", '"'}:
            _flush_line()
            if operands and operands[-1][0] == "STR":
                cur_parts.append(str(operands[-1][1]))
        elif op == "TJ":
            if operands and operands[-1][0] == "ARR":
                arr = operands[-1][1]
                for item_kind, item_val in arr:  # type: ignore[attr-defined]
                    if item_kind == "STR":
                        cur_parts.append(str(item_val))
                    elif item_kind == "NUM" and float(item_val) <= -120.0:
                        if cur_parts and not cur_parts[-1].endswith(" "):
                            cur_parts.append(" ")
        operands.clear()

    _flush_line()
    return "\n".join(lines).strip()


def _extract_pdf_text_fallback(pdf_bytes: bytes) -> str:
    """Pure-Python PDF content stream text extractor supporting `/FlateDecode` and `Tj`/`TJ`."""
    if b"obj" not in pdf_bytes or b"endobj" not in pdf_bytes:
        raise ValueError("Corrupt or unreadable PDF file.")

    extracted_chunks: list[str] = []
    for dict_bytes, raw_stream in _iter_pdf_streams(pdf_bytes):
        if re.search(rb"/Subtype\s*/Image(?![A-Za-z0-9_])", dict_bytes):
            continue
        filters = _parse_filters(dict_bytes)
        try:
            decoded, remaining = _apply_stream_filters(raw_stream, filters)
        except Exception:
            continue
        if remaining:
            continue
        text = _extract_text_from_content_stream(decoded)
        if text:
            extracted_chunks.append(text)
    return "\n".join(extracted_chunks).strip()


def _extract_digital_text(pdf_bytes: bytes) -> str:
    """Try `pypdf` -> `fitz` -> pure-Python PDF stream text extractor."""
    parse_errors: list[str] = []

    try:
        from pypdf import PdfReader

        try:
            reader = PdfReader(BytesIO(pdf_bytes))
            pages_text = [(page.extract_text() or "").strip() for page in reader.pages]
            return "\n".join(t for t in pages_text if t).strip()
        except Exception as exc:
            parse_errors.append(str(exc))
    except ImportError:
        pass

    try:
        import fitz  # PyMuPDF

        try:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            pages_text = [(page.get_text("text") or "").strip() for page in doc]
            return "\n".join(t for t in pages_text if t).strip()
        except Exception as exc:
            parse_errors.append(str(exc))
    except ImportError:
        pass

    try:
        return _extract_pdf_text_fallback(pdf_bytes)
    except ValueError as exc:
        if parse_errors:
            raise ValueError(f"Corrupt or unreadable PDF file: {parse_errors[0]}") from exc
        raise


# ---------------------------------------------------------------------------
# Pure-Python PDF Image Extraction & Local Rendering Fallback
# ---------------------------------------------------------------------------

def _extract_images_from_pdf_bytes(pdf_bytes: bytes) -> list[Image.Image]:
    """Extract embedded `/Subtype /Image` XObjects from PDF bytes (pure Python + PIL)."""
    images: list[Image.Image] = []
    for dict_bytes, raw_stream in _iter_pdf_streams(pdf_bytes):
        if not re.search(rb"/Subtype\s*/Image(?![A-Za-z0-9_])", dict_bytes):
            continue

        filters = _parse_filters(dict_bytes)
        try:
            decoded, remaining = _apply_stream_filters(raw_stream, filters)
        except Exception:
            continue

        if remaining and remaining[0] in {"DCTDecode", "DCT", "JPXDecode"}:
            try:
                with Image.open(BytesIO(decoded)) as im:
                    images.append(im.convert("RGB"))
            except Exception:
                continue
            continue
        if remaining:
            continue

        w_match = re.search(rb"/Width\s+(\d+)", dict_bytes)
        h_match = re.search(rb"/Height\s+(\d+)", dict_bytes)
        if not w_match or not h_match:
            continue
        width = int(w_match.group(1))
        height = int(h_match.group(1))
        if width <= 0 or height <= 0:
            continue

        bpc_match = re.search(rb"/BitsPerComponent\s+(\d+)", dict_bytes)
        bpc = int(bpc_match.group(1)) if bpc_match else 8

        cs_match = re.search(rb"/ColorSpace\s*(?:\[\s*)?/([A-Za-z0-9]+)", dict_bytes)
        cs_name = cs_match.group(1).decode("ascii", errors="ignore") if cs_match else "DeviceRGB"
        default_colors = 4 if cs_name == "DeviceCMYK" else (1 if "Gray" in cs_name else 3)

        pred_match = re.search(rb"/Predictor\s+(\d+)", dict_bytes)
        if pred_match:
            predictor = int(pred_match.group(1))
            cols_match = re.search(rb"/Columns\s+(\d+)", dict_bytes)
            colors_match = re.search(rb"/Colors\s+(\d+)", dict_bytes)
            columns = int(cols_match.group(1)) if cols_match else width
            colors = int(colors_match.group(1)) if colors_match else default_colors
            decoded = _unfilter_png_predictor(
                decoded, predictor=predictor, columns=columns, colors=colors, bpc=bpc
            )

        pixel_count = width * height
        try:
            if bpc == 1:
                im = Image.frombytes("1", (width, height), decoded).convert("RGB")
            elif len(decoded) == pixel_count * 4:
                mode = "CMYK" if cs_name == "DeviceCMYK" else "RGBA"
                im = Image.frombytes(mode, (width, height), decoded).convert("RGB")
            elif len(decoded) == pixel_count * 3:
                im = Image.frombytes("RGB", (width, height), decoded)
            elif len(decoded) == pixel_count:
                im = Image.frombytes("L", (width, height), decoded).convert("RGB")
            elif cs_name in {"DeviceGray", "CalGray"} and len(decoded) >= pixel_count:
                im = Image.frombytes("L", (width, height), decoded[:pixel_count]).convert("RGB")
            elif len(decoded) >= pixel_count * 3:
                im = Image.frombytes("RGB", (width, height), decoded[: pixel_count * 3])
            else:
                continue
            images.append(im)
        except Exception:
            continue

    return images


def _extract_images_for_ocr(pdf_bytes: bytes) -> list[Image.Image]:
    """Extract page/embedded images via `pypdf`, `fitz`, `pdftoppm`, or pure-Python XObject parser."""
    images: list[Image.Image] = []

    # 1. pypdf page.images (if installed)
    try:
        from pypdf import PdfReader

        try:
            reader = PdfReader(BytesIO(pdf_bytes))
            for page in reader.pages:
                for img_file in getattr(page, "images", ()):
                    try:
                        with Image.open(BytesIO(img_file.data)) as im:
                            images.append(im.convert("RGB"))
                    except Exception:
                        continue
            if images:
                return images
        except Exception:
            pass
    except ImportError:
        pass

    # 2. PyMuPDF (fitz) full-page rasterization (if installed)
    try:
        import fitz

        try:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            for page in doc:
                pix = page.get_pixmap(dpi=200)
                mode = "RGBA" if pix.alpha else "RGB"
                im = Image.frombytes(mode, (pix.width, pix.height), pix.samples).convert("RGB")
                images.append(im)
            if images:
                return images
        except Exception:
            pass
    except ImportError:
        pass

    # 3. Local `pdftoppm` CLI (if installed)
    pdftoppm_bin = shutil.which("pdftoppm")
    if pdftoppm_bin:
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_path = Path(tmp_dir)
                pdf_path = tmp_path / "input.pdf"
                pdf_path.write_bytes(pdf_bytes)
                prefix = tmp_path / "page"
                subprocess.run(
                    [pdftoppm_bin, "-png", "-r", "200", str(pdf_path), str(prefix)],
                    check=True,
                    capture_output=True,
                    timeout=60,
                )
                for png_path in sorted(tmp_path.glob("page-*.png")):
                    with Image.open(png_path) as im:
                        images.append(im.convert("RGB"))
            if images:
                return images
        except Exception:
            pass

    # 4. Pure-Python `/Subtype /Image` XObject fallback
    return _extract_images_from_pdf_bytes(pdf_bytes)


# ---------------------------------------------------------------------------
# Built-in Zero-Network OpenCV + Pillow Glyph/Line Template OCR
# ---------------------------------------------------------------------------

def _discover_local_fonts() -> list[tuple[int, str, ImageFont.FreeTypeFont]]:
    """Collect locally installed fonts + Pillow's built-in FreeType font (zero network)."""
    fonts: list[tuple[int, str, ImageFont.FreeTypeFont]] = []

    fid = 0
    try:
        for sz in (24, 32):
            fonts.append((fid, "pil_default", ImageFont.load_default(size=sz)))
        fid += 1
    except TypeError:
        pass

    candidate_paths = (
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/calibri.ttf",
        "C:/Windows/Fonts/consola.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    )
    for path_str in candidate_paths:
        p = Path(path_str)
        if p.exists():
            try:
                for sz in (24, 32):
                    fonts.append((fid, p.stem, ImageFont.truetype(str(p), size=sz)))
                fid += 1
            except Exception:
                continue
    return fonts


def _normalize_glyph_bitmap(crop: np.ndarray, size: int = 20) -> np.ndarray:
    """Aspect-preserving resize into a centered `size x size` zero-mean unit vector."""
    h, w = crop.shape[:2]
    if h == 0 or w == 0:
        return np.zeros(size * size, dtype=np.float32)

    scale = min((size - 2) / max(1, w), (size - 2) / max(1, h))
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    resized = cv2.resize(crop.astype(np.float32), (nw, nh), interpolation=interp)

    canvas = np.zeros((size, size), dtype=np.float32)
    y_off = (size - nh) // 2
    x_off = (size - nw) // 2
    canvas[y_off : y_off + nh, x_off : x_off + nw] = resized
    canvas = cv2.GaussianBlur(canvas, (3, 3), 0.5)

    vec = canvas.reshape(-1)
    vec = vec - float(vec.mean())
    norm = float(np.linalg.norm(vec))
    if norm > 1e-6:
        vec /= norm
    return vec


@lru_cache(maxsize=1)
def _build_glyph_template_bank() -> tuple[
    np.ndarray,
    tuple[str, ...],
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
]:
    """Build cached vectorized template matrix across local fonts (zero network)."""
    fonts = _discover_local_fonts()
    vecs: list[np.ndarray] = []
    chars: list[str] = []
    font_ids: list[int] = []
    log_aspects: list[float] = []
    rel_tops: list[float] = []
    rel_bots: list[float] = []
    fills: list[float] = []

    for fid, _, font in fonts:
        cap_img = Image.new("L", (120, 120), 0)
        cap_draw = ImageDraw.Draw(cap_img)
        cap_draw.text((20, 20), "HX", fill=255, font=font)
        cap_ys = np.where(np.array(cap_img, dtype=np.uint8) > 127)[0]
        if len(cap_ys) == 0:
            continue
        cap_top = int(cap_ys.min())
        cap_bot = int(cap_ys.max())
        line_h = max(1, cap_bot - cap_top + 1)

        for ch in _OCR_CHARSET:
            canvas = Image.new("L", (96, 96), 0)
            draw = ImageDraw.Draw(canvas)
            draw.text((20, 20), ch, fill=255, font=font)
            arr = np.array(canvas, dtype=np.uint8)
            ys, xs = np.where(arr > 127)
            if len(ys) == 0 or len(xs) == 0:
                continue
            y0, y1 = int(ys.min()), int(ys.max())
            x0, x1 = int(xs.min()), int(xs.max())
            crop = (arr[y0 : y1 + 1, x0 : x1 + 1] > 127).astype(np.uint8) * 255
            gh, gw = crop.shape
            vecs.append(_normalize_glyph_bitmap(crop))
            chars.append(ch)
            font_ids.append(fid)
            log_aspects.append(float(np.log((gw + 0.5) / (gh + 0.5))))
            rel_tops.append(float((y0 - cap_top) / line_h))
            rel_bots.append(float((y1 - cap_top) / line_h))
            fills.append(float((crop > 0).mean()))

    if not vecs:
        raise RuntimeError("No local fonts available for built-in OCR template bank.")

    return (
        np.vstack(vecs).astype(np.float32),
        tuple(chars),
        np.array(font_ids, dtype=np.int32),
        np.array(log_aspects, dtype=np.float32),
        np.array(rel_tops, dtype=np.float32),
        np.array(rel_bots, dtype=np.float32),
        np.array(fills, dtype=np.float32),
    )


def _split_wide_glyph_box(
    band_bin: np.ndarray, x0: int, y0: int, x1: int, y1: int, band_h: int
) -> list[tuple[int, int, int, int]]:
    """Split horizontally touching glyphs at deep vertical projection valleys."""
    w = x1 - x0 + 1
    if w <= max(4, int(1.18 * band_h)):
        return [(x0, y0, x1, y1)]

    sub = band_bin[y0 : y1 + 1, x0 : x1 + 1]
    col_sums = (sub > 0).sum(axis=0)
    margin = max(2, int(0.22 * band_h))
    if w <= 2 * margin + 1:
        return [(x0, y0, x1, y1)]

    interior = col_sums[margin : w - margin]
    min_val = int(interior.min())
    max_val = int(col_sums.max())
    if min_val > max(2, int(0.25 * max_val)):
        return [(x0, y0, x1, y1)]

    split_offset = margin + int(np.argmin(interior))
    split_x = x0 + split_offset
    left_sub = band_bin[y0 : y1 + 1, x0 : split_x + 1]
    right_sub = band_bin[y0 : y1 + 1, split_x + 1 : x1 + 1]

    out: list[tuple[int, int, int, int]] = []
    for sx_start, part in ((x0, left_sub), (split_x + 1, right_sub)):
        pys, pxs = np.where(part > 0)
        if len(pys) > 0 and len(pxs) > 0:
            py0, py1 = y0 + int(pys.min()), y0 + int(pys.max())
            px0, px1 = sx_start + int(pxs.min()), sx_start + int(pxs.max())
            out.extend(_split_wide_glyph_box(band_bin, px0, py0, px1, py1, band_h))
    return out or [(x0, y0, x1, y1)]


def _builtin_cv_ocr(image: Image.Image) -> str:
    """Zero-network OpenCV + Pillow OCR fallback using y-band line clustering and glyph matching."""
    gray = np.array(image.convert("L"), dtype=np.uint8)
    if gray.size == 0:
        return ""

    # Upscale small images so small glyph strokes remain clean after thresholding
    if min(gray.shape) < 400:
        gray = cv2.resize(gray, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)

    # Otsu threshold so text is white (255) on black (0)
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    if float((binary > 0).mean()) > 0.55:
        binary = 255 - binary

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
    raw_comps: list[tuple[int, int, int, int, int]] = []
    img_h, img_w = binary.shape
    for lbl in range(1, num_labels):
        x = int(stats[lbl, cv2.CC_STAT_LEFT])
        y = int(stats[lbl, cv2.CC_STAT_TOP])
        w = int(stats[lbl, cv2.CC_STAT_WIDTH])
        h = int(stats[lbl, cv2.CC_STAT_HEIGHT])
        area = int(stats[lbl, cv2.CC_STAT_AREA])
        # Drop 1-pixel specks and full-page border boxes
        if area < 4 or (w >= int(0.92 * img_w) and h >= int(0.92 * img_h)):
            continue
        raw_comps.append((lbl, x, y, w, h))

    if not raw_comps:
        return ""

    tall_heights = [h for _, _, _, _, h in raw_comps if h >= 6]
    med_h = float(np.percentile(tall_heights, 75)) if tall_heights else float(
        np.median([h for _, _, _, _, h in raw_comps])
    )
    med_h = max(6.0, med_h)

    # Cluster components into horizontal y-line bands
    raw_comps.sort(key=lambda item: item[2] + item[4] / 2.0)
    bands: list[dict[str, object]] = []
    for comp in raw_comps:
        _, _, y, _, h = comp
        y_mid = y + h / 2.0
        placed = False
        for band in bands:
            by0 = float(band["y0"])  # type: ignore[arg-type]
            by1 = float(band["y1"])  # type: ignore[arg-type]
            b_mid = (by0 + by1) / 2.0
            overlap = min(by1, y + h - 1) - max(by0, y)
            tol = 0.55 * max(med_h, by1 - by0 + 1.0)
            if overlap > 0 or abs(y_mid - b_mid) <= tol:
                band["items"].append(comp)  # type: ignore[attr-defined]
                band["y0"] = min(by0, float(y))
                band["y1"] = max(by1, float(y + h - 1))
                placed = True
                break
        if not placed:
            bands.append({"y0": float(y), "y1": float(y + h - 1), "items": [comp]})

    bands.sort(key=lambda b: float(b["y0"]))  # type: ignore[arg-type]

    tpl_mat, tpl_chars, tpl_fids, tpl_aspect, tpl_top, tpl_bot, tpl_fill = _build_glyph_template_bank()
    unique_fids = np.unique(tpl_fids)

    # First collect segmented lines + glyph crops so we can apply page-level font consistency
    segmented_lines: list[
        tuple[float, float, float, list[tuple[str, np.ndarray, float, float, float, float, float] | str]]
    ] = []
    font_votes: dict[int, float] = {int(fid): 0.0 for fid in unique_fids}

    for band in bands:
        items: list[tuple[int, int, int, int, int]] = band["items"]  # type: ignore[assignment]
        max_item_h = max(h for _, _, _, _, h in items)
        if max_item_h < 5:
            continue

        by0 = int(band["y0"])  # type: ignore[arg-type]
        by1 = int(band["y1"])  # type: ignore[arg-type]

        # Build isolated mask of components in this band to prevent neighboring line bleed
        band_mask = np.zeros((by1 - by0 + 1, img_w), dtype=np.uint8)
        for lbl, x, y, w, h in items:
            sub_lbl = labels[y : y + h, x : x + w] == lbl
            band_mask[y - by0 : y - by0 + h, x : x + w][sub_lbl] = 255

        # Estimate tall/cap height before merging/splitting
        tall_item_heights = [h for _, _, _, _, h in items if h >= 0.78 * max_item_h]
        est_cap_h = float(np.median(tall_item_heights)) if tall_item_heights else float(max_item_h)
        est_cap_h = max(6.0, est_cap_h)

        # Sort components left-to-right and merge vertically aligned parts (i, j, :, ;, =, %, !, ?)
        items_sorted = sorted(items, key=lambda c: c[1])
        merged_boxes: list[tuple[int, int, int, int]] = []
        for _, x, y, w, h in items_sorted:
            gx0, gy0, gx1, gy1 = x, y - by0, x + w - 1, y - by0 + h - 1
            if merged_boxes:
                px0, py0, px1, py1 = merged_boxes[-1]
                pw = px1 - px0 + 1
                overlap_x = min(px1, gx1) - max(px0, gx0) + 1
                pcx = (px0 + px1) / 2.0
                gcx = (gx0 + gx1) / 2.0
                small_part = min(h, py1 - py0 + 1) < 0.50 * est_cap_h
                if overlap_x >= max(1, int(0.45 * min(w, pw))) or (
                    small_part and abs(pcx - gcx) <= 0.45 * max(w, pw, 4)
                ):
                    merged_boxes[-1] = (
                        min(px0, gx0),
                        min(py0, gy0),
                        max(px1, gx1),
                        max(py1, gy1),
                    )
                    continue
            merged_boxes.append((gx0, gy0, gx1, gy1))

        # Split any genuinely touching wide boxes
        glyph_boxes: list[tuple[int, int, int, int]] = []
        for gx0, gy0, gx1, gy1 in merged_boxes:
            glyph_boxes.extend(_split_wide_glyph_box(band_mask, gx0, gy0, gx1, gy1, int(round(est_cap_h))))
        glyph_boxes.sort(key=lambda b: b[0])

        # Determine true baseline and cap-height (immune to descenders like p/y/g)
        body_boxes = [b for b in glyph_boxes if (b[3] - b[1] + 1) >= 0.45 * max_item_h]
        baseline_y = (
            float(np.median([b[3] for b in body_boxes]))
            if body_boxes
            else float(max(b[3] for b in glyph_boxes))
        )
        tall_boxes = [
            b
            for b in glyph_boxes
            if (b[3] - b[1] + 1) >= 0.72 * max_item_h and b[3] <= baseline_y + max(2.0, 0.12 * max_item_h)
        ]
        if not tall_boxes:
            tall_boxes = [b for b in glyph_boxes if (b[3] - b[1] + 1) >= 0.72 * max_item_h]
        ref_top = float(np.percentile([b[1] for b in tall_boxes], 15)) if tall_boxes else 0.0
        cap_h = max(6.0, baseline_y - ref_top + 1.0)

        line_tokens: list[tuple[str, np.ndarray, float, float, float, float, float] | str] = []
        prev_x1: int | None = None
        space_thresh = max(3.5, 0.31 * cap_h)
        wide_space_thresh = max(14.0, 1.8 * cap_h)

        for gx0, gy0, gx1, gy1 in glyph_boxes:
            gap = float(gx0 - prev_x1 - 1) if prev_x1 is not None else 0.0
            prev_x1 = gx1

            crop = band_mask[gy0 : gy1 + 1, gx0 : gx1 + 1]
            gh, gw = crop.shape
            vec = _normalize_glyph_bitmap(crop)
            obs_aspect = float(np.log((gw + 0.5) / (gh + 0.5)))
            obs_top = float((gy0 - ref_top) / cap_h)
            obs_bot = float((gy1 - ref_top) / cap_h)
            obs_fill = float((crop > 0).mean())

            cos_sim = tpl_mat @ vec
            base_penalty = (
                0.16 * np.abs(tpl_aspect - obs_aspect)
                + 0.24 * np.abs(tpl_top - obs_top)
                + 0.24 * np.abs(tpl_bot - obs_bot)
                + 0.08 * np.abs(tpl_fill - obs_fill)
            )
            raw_scores = cos_sim - base_penalty
            best_idx = int(np.argmax(raw_scores))
            if float(cos_sim[best_idx]) >= 0.45:
                font_votes[int(tpl_fids[best_idx])] += float(raw_scores[best_idx])

            line_tokens.append(("GLYPH", vec, obs_aspect, obs_top, obs_bot, obs_fill, gap))

        if line_tokens:
            segmented_lines.append((cap_h, space_thresh, wide_space_thresh, line_tokens))

    # Second pass: boost the dominant page font so proportional O vs monospace O never cross-confuses 0/O
    winning_fid = max(font_votes, key=lambda k: font_votes[k]) if font_votes else 0
    font_bonus = np.where(tpl_fids == winning_fid, 0.25, 0.0).astype(np.float32)

    lines_out: list[str] = []
    i_mask = np.array([c == "I" for c in tpl_chars], dtype=bool)
    l_mask = np.array([c == "l" for c in tpl_chars], dtype=bool)

    for cap_h, space_thresh, wide_space_thresh, line_tokens in segmented_lines:
        line_chars: list[str] = []
        ambiguous_il_positions: list[int] = []
        for idx_tok, tok in enumerate(line_tokens):
            _, vec, obs_aspect, obs_top, obs_bot, obs_fill, gap = tok  # type: ignore[misc]
            cos_sim = tpl_mat @ vec
            penalty = (
                0.16 * np.abs(tpl_aspect - obs_aspect)
                + 0.24 * np.abs(tpl_top - obs_top)
                + 0.24 * np.abs(tpl_bot - obs_bot)
                + 0.08 * np.abs(tpl_fill - obs_fill)
            )
            scores = cos_sim - penalty + font_bonus
            best_idx = int(np.argmax(scores))
            if float(cos_sim[best_idx]) < 0.35:
                continue

            ch = tpl_chars[best_idx]
            is_ambig_il = False
            if ch in {"I", "l"}:
                best_i = float(scores[i_mask].max()) if i_mask.any() else -9.0
                best_l = float(scores[l_mask].max()) if l_mask.any() else -9.0
                best_i_cos = float(cos_sim[i_mask].max()) if i_mask.any() else 0.0
                best_l_cos = float(cos_sim[l_mask].max()) if l_mask.any() else 0.0
                if min(best_i_cos, best_l_cos) >= 0.75 and abs(best_i - best_l) <= 0.25:
                    is_ambig_il = True

            if idx_tok > 0 and line_chars:
                prev_ch = line_chars[-1]
                # Tabular digit '1' carries extra side-bearing before another digit/punctuation
                eff_thresh = (
                    max(space_thresh, 0.52 * cap_h)
                    if (prev_ch == "1" and ch in "0123456789.,")
                    else space_thresh
                )
                if gap >= wide_space_thresh:
                    line_chars.append("  ")
                elif gap >= eff_thresh:
                    line_chars.append(" ")

            if is_ambig_il:
                ambiguous_il_positions.append(len(line_chars))
            line_chars.append(ch)

        for pos in ambiguous_il_positions:
            prev_c = line_chars[pos - 1] if pos > 0 else " "
            next_c = line_chars[pos + 1] if pos + 1 < len(line_chars) else " "
            if "a" <= prev_c <= "z":
                line_chars[pos] = "l"
            elif "A" <= next_c <= "Z":
                line_chars[pos] = "I"

        line_str = "".join(line_chars).strip()
        if line_str:
            lines_out.append(line_str)

    return "\n".join(lines_out).strip()


# ---------------------------------------------------------------------------
# Pluggable Local OCR Chain (Zero Network)
# ---------------------------------------------------------------------------

def _run_rapidocr(images: Sequence[Image.Image]) -> str:
    from rapidocr_onnxruntime import RapidOCR

    engine = RapidOCR()
    pages_text: list[str] = []
    for img in images:
        arr = np.array(img.convert("RGB"))
        result, _ = engine(arr)
        if result:
            # Sort by vertical y, then horizontal x
            ordered = sorted(result, key=lambda item: (min(pt[1] for pt in item[0]), min(pt[0] for pt in item[0])))
            pages_text.append("\n".join(str(item[1]).strip() for item in ordered if item[1]))
    return "\n".join(t for t in pages_text if t).strip()


def _run_tesseract(images: Sequence[Image.Image]) -> str:
    try:
        import pytesseract

        pages = [pytesseract.image_to_string(img).strip() for img in images]
        return "\n".join(p for p in pages if p).strip()
    except ImportError:
        pass

    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin:
        raise RuntimeError(
            "Local OCR engine 'tesseract' (pytesseract or tesseract binary) is not installed."
        )

    pages: list[str] = []
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        for idx, img in enumerate(images):
            img_path = tmp_path / f"page_{idx}.png"
            img.save(img_path, format="PNG")
            proc = subprocess.run(
                [tesseract_bin, str(img_path), "stdout", "--psm", "6"],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if proc.stdout.strip():
                pages.append(proc.stdout.strip())
    return "\n".join(pages).strip()


def _run_easyocr_offline(images: Sequence[Image.Image]) -> str:
    import easyocr

    reader = easyocr.Reader(["en"], gpu=False, download_enabled=False, verbose=False)
    pages: list[str] = []
    for img in images:
        arr = np.array(img.convert("RGB"))
        lines = reader.readtext(arr, detail=0, paragraph=False)
        joined = "\n".join(str(line).strip() for line in lines if str(line).strip())
        if joined:
            pages.append(joined)
    return "\n".join(pages).strip()


def _run_local_ocr_with_engine(
    images: Sequence[Image.Image],
    *,
    ocr_engine: str | Callable[[Image.Image], str] | None = None,
) -> tuple[str, str]:
    """Run local offline OCR on images, returning `(extracted_text, engine_name)`."""
    if not images:
        return "", ""

    if callable(ocr_engine):
        pages = [str(ocr_engine(img) or "").strip() for img in images]
        return "\n".join(p for p in pages if p).strip(), "callable"

    mode = (
        ocr_engine.strip().casefold()
        if isinstance(ocr_engine, str)
        else (os.getenv("OCR_ENGINE", DEFAULT_OCR_ENGINE).strip().casefold() or "auto")
    )
    if mode not in _SUPPORTED_OCR_ENGINES:
        raise ValueError(
            f"Unsupported OCR engine '{mode}'. "
            "Use 'auto', 'rapidocr', 'tesseract', 'easyocr', or 'builtin'."
        )

    if mode == "rapidocr":
        try:
            return _run_rapidocr(images), "rapidocr"
        except ImportError as exc:
            raise RuntimeError(
                "Local OCR engine 'rapidocr' (rapidocr-onnxruntime) is not installed."
            ) from exc

    if mode == "tesseract":
        return _run_tesseract(images), "tesseract"

    if mode == "easyocr":
        try:
            return _run_easyocr_offline(images), "easyocr"
        except ImportError as exc:
            raise RuntimeError("Local OCR engine 'easyocr' is not installed.") from exc

    if mode == "builtin":
        pages = [_builtin_cv_ocr(img) for img in images]
        return "\n".join(p for p in pages if p).strip(), "builtin"

    # mode == "auto": try installed offline engines in priority order, then built-in fallback
    for engine_name, runner in (
        ("rapidocr", _run_rapidocr),
        ("tesseract", _run_tesseract),
        ("easyocr", _run_easyocr_offline),
    ):
        try:
            txt = runner(images)
            if txt:
                return txt, engine_name
        except Exception:
            continue

    pages = [_builtin_cv_ocr(img) for img in images]
    return "\n".join(p for p in pages if p).strip(), "builtin"


def run_local_ocr(
    images: Sequence[Image.Image],
    *,
    ocr_engine: str | Callable[[Image.Image], str] | None = None,
) -> str:
    """Run strictly-offline local OCR across a sequence of page/embedded images."""
    text, _ = _run_local_ocr_with_engine(images, ocr_engine=ocr_engine)
    return text


# ---------------------------------------------------------------------------
# Public PDF Extraction & GST Invoice Parsing APIs
# ---------------------------------------------------------------------------

def _extract_pdf_text_with_metadata(
    source: str | Path | bytes | bytearray | BinaryIO,
    *,
    allow_ocr: bool = True,
    ocr_engine: str | Callable[[Image.Image], str] | None = None,
) -> tuple[str, str, str, list[str]]:
    """Extract text from PDF bytes, falling back to local OCR when scanned/image-only."""
    pdf_bytes = _read_pdf_bytes(source)
    warnings: list[str] = []

    digital_text = _extract_digital_text(pdf_bytes)
    if digital_text:
        return digital_text, "digital", "", warnings

    if not allow_ocr:
        raise ValueError(
            "No selectable text found in PDF. It may be a scanned/image-only PDF "
            "(local OCR is disabled; enable OCR or upload CSV/Excel)."
        )

    images = _extract_images_for_ocr(pdf_bytes)
    if not images:
        raise ValueError(
            "No selectable text found in PDF. It may be a scanned/image-only PDF "
            "(no embedded images could be extracted for local OCR)."
        )

    ocr_text, engine_used = _run_local_ocr_with_engine(images, ocr_engine=ocr_engine)
    if not ocr_text:
        raise ValueError(
            "No selectable text found in PDF. It may be a scanned/image-only PDF "
            "(local OCR produced empty text; verify image quality or enter details manually)."
        )

    warnings.append(
        f"Extracted via local offline OCR ({engine_used}); please review all parsed fields carefully."
    )
    return ocr_text, "ocr", engine_used, warnings


def extract_text_from_pdf(
    source: str | Path | bytes | bytearray | BinaryIO,
    *,
    allow_ocr: bool = True,
    ocr_engine: str | Callable[[Image.Image], str] | None = None,
) -> str:
    """Extract text from a digital or scanned PDF (using strictly-offline local OCR when needed)."""
    text, _, _, _ = _extract_pdf_text_with_metadata(
        source,
        allow_ocr=allow_ocr,
        ocr_engine=ocr_engine,
    )
    return text


def _clean_money(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        return round(float(raw.replace(",", "").strip()), 2)
    except ValueError:
        return 0.0


def _first_match(text: str, patterns: tuple[str, ...], flags: int = re.IGNORECASE) -> str:
    for pat in patterns:
        match = re.search(pat, text, flags=flags)
        if match:
            return match.group(1).strip()
    return ""


def _extract_amount(text: str, patterns: tuple[str, ...]) -> float:
    raw = _first_match(text, patterns)
    return _clean_money(raw)


def _extract_party_section(text: str, header_label: str) -> str:
    """Grab the company/party name on the line immediately following a section header."""
    pattern = rf"(?:{header_label})\s*\n\s*([^\n]+)"
    match = re.search(pattern, text, flags=re.IGNORECASE)
    if not match:
        return ""
    candidate = match.group(1).strip()
    candidate = re.split(r"\s{2,}|\s*\|\s*", candidate)[0].strip()
    return candidate


def parse_gst_invoice_text(text: str, *, company_name: str = "") -> dict[str, object]:
    """Parse raw invoice/note text into a GST row dictionary for human review."""
    upper = text.upper()

    # 1. Voucher type (Credit Note, Debit Note, Purchase, or Sales)
    if re.search(r"\bCREDIT\s+NOTE\b", upper):
        voucher_type = "Credit Note"
    elif re.search(r"\bDEBIT\s+NOTE\b", upper):
        voucher_type = "Debit Note"
    elif "PURCHASE" in upper or "VENDOR INVOICE" in upper:
        voucher_type = "Purchase"
    else:
        voucher_type = "Sales"

    # 2. Invoice / Note number & Ref no
    invoice_no = _first_match(
        text,
        (
            r"(?:Credit|Debit)\s*Note\s*No\.?\s*[:#]?\s*([A-Za-z0-9/_-]+)",
            r"Note\s*No\.?\s*[:#]?\s*([A-Za-z0-9/_-]+)",
            r"Invoice\s*No\.?\s*[:#]?\s*([A-Za-z0-9/_-]+)",
            r"Bill\s*No\.?\s*[:#]?\s*([A-Za-z0-9/_-]+)",
            r"Bill\s*Name\s*[:#]?\s*([A-Za-z0-9/_-]+)",
            r"(?:^|\n)\s*#\s*:\s*([A-Za-z0-9/_-]+)",
        ),
    )
    ref_no = _first_match(
        text,
        (r"Ref\s*No\.?\s*[:#]?\s*([A-Za-z0-9/_-]+)",),
    ) or invoice_no

    # 3. Date
    raw_date = _first_match(
        text,
        (
            r"(?:Credit|Debit)\s*Note\s*Date\s*[:\-]?\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}[-/][0-9]{2}[-/][0-9]{4})",
            r"Invoice\s*Date\s*[:\-]?\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}[-/][0-9]{2}[-/][0-9]{4})",
            r"Date\s*[:\-]?\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}[-/][0-9]{2}[-/][0-9]{4})",
        ),
    )
    parsed_date = _parse_date(raw_date) if raw_date else None
    iso_date = parsed_date.isoformat() if parsed_date else ""

    # 4. Seller & Buyer -> pick counterparty as party_ledger
    seller = _extract_party_section(text, r"SELLER\s*/\s*SUPPLIER|SELLER|SUPPLIER")
    buyer = _extract_party_section(text, r"BILL\s*TO\s*/\s*BUYER|BILL\s*TO|BUYER")

    if voucher_type in {"Purchase", "Debit Note"}:
        party_ledger = seller or buyer
    else:
        party_ledger = buyer or seller

    if company_name and party_ledger.casefold() == company_name.strip().casefold():
        alt = buyer if party_ledger == seller else seller
        if alt:
            party_ledger = alt

    # 5. Monetary amounts
    taxable = _extract_amount(
        text,
        (
            rf"Taxable\s*(?:Value|Amount)\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",
            rf"Sub\s*Total\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",
        ),
    )
    cgst_amt = _extract_amount(
        text,
        (rf"CGST\d*\s*(?:@\s*[0-9.]+%?|\(\s*[0-9.]+%?\s*\))?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",),
    )
    sgst_amt = _extract_amount(
        text,
        (rf"SGST\d*\s*(?:@\s*[0-9.]+%?|\(\s*[0-9.]+%?\s*\))?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",),
    )
    igst_amt = _extract_amount(
        text,
        (rf"IGST\d*\s*(?:@\s*[0-9.]+%?|\(\s*[0-9.]+%?\s*\))?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",),
    )
    grand_total = _extract_amount(
        text,
        (
            rf"Grand\s*Total\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",
            rf"Total\s*Amount\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",
            rf"(?:^|\n)\s*Total\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",
        ),
    )

    # 6. GST type & rate
    cgst_rate = _extract_amount(text, (r"CGST\d*\s*(?:@|\()\s*([0-9.]+)\s*%",))
    sgst_rate = _extract_amount(text, (r"SGST\d*\s*(?:@|\()\s*([0-9.]+)\s*%",))
    igst_rate = _extract_amount(text, (r"IGST\d*\s*(?:@|\()\s*([0-9.]+)\s*%",))

    if igst_amt > 0 or igst_rate > 0:
        gst_type = "INTER"
        gst_rate = igst_rate or (round((igst_amt / taxable) * 100, 2) if taxable > 0 else 0.0)
    elif cgst_amt > 0 or sgst_amt > 0 or cgst_rate > 0 or sgst_rate > 0:
        gst_type = "INTRA"
        gst_rate = (cgst_rate + sgst_rate) or (
            round(((cgst_amt + sgst_amt) / taxable) * 100, 2) if taxable > 0 else 0.0
        )
    else:
        gst_type = "EXEMPT"
        gst_rate = 0.0

    if taxable <= 0 and grand_total > 0:
        taxable = round(grand_total - cgst_amt - sgst_amt - igst_amt, 2)

    # 7. Narration
    narration = _first_match(text, (r"Narration\s*[:\-]\s*([^\n]+)",))
    if not narration:
        narration = f"Imported from PDF {invoice_no or ref_no}".strip()

    return {
        "ref_no": ref_no,
        "date": iso_date,
        "voucher_type": voucher_type,
        "party_ledger": party_ledger,
        "base_ledger": _BASE_LEDGER_DEFAULTS.get(voucher_type, "Sales"),
        "taxable_amount": taxable,
        "gst_type": gst_type,
        "gst_rate": float(gst_rate),
        "bill_ref_type": "New Ref",
        "bill_name": invoice_no or ref_no,
        "narration": narration,
    }


def extract_gst_invoice_from_pdf(
    source: str | Path | bytes | bytearray | BinaryIO,
    *,
    company_name: str = "",
    ocr_engine: str | Callable[[Image.Image], str] | None = None,
    allow_ocr: bool = True,
) -> dict[str, object]:
    """Read a digital or scanned PDF invoice and parse its fields for GST review."""
    text = extract_text_from_pdf(
        source,
        allow_ocr=allow_ocr,
        ocr_engine=ocr_engine,
    )
    return parse_gst_invoice_text(text, company_name=company_name)


def extract_gst_invoices_from_pdf(
    source: str | Path | bytes | bytearray | BinaryIO,
    *,
    company_name: str = "",
    ocr_engine: str | Callable[[Image.Image], str] | None = None,
    allow_ocr: bool = True,
) -> list[dict[str, object]]:
    """Extract one or multiple GST invoices from a digital PDF (supports 1-invoice-per-page packs)."""
    pdf_bytes = _read_pdf_bytes(source)
    page_texts: list[str] = []
    try:
        from pypdf import PdfReader

        reader = PdfReader(BytesIO(pdf_bytes))
        page_texts = [(p.extract_text() or "").strip() for p in reader.pages]
    except Exception:
        page_texts = []

    non_empty = [t for t in page_texts if t]
    if len(non_empty) > 1:
        parsed_rows: list[dict[str, object]] = []
        seen_keys: set[str] = set()
        for page_text in non_empty:
            row = parse_gst_invoice_text(page_text, company_name=company_name)
            inv_key = str(row.get("bill_name") or row.get("ref_no") or "").strip()
            taxable = float(row.get("taxable_amount") or 0.0)
            if inv_key and taxable > 0 and inv_key not in seen_keys:
                seen_keys.add(inv_key)
                parsed_rows.append(row)
        if parsed_rows:
            return parsed_rows

    return [
        extract_gst_invoice_from_pdf(
            pdf_bytes,
            company_name=company_name,
            ocr_engine=ocr_engine,
            allow_ocr=allow_ocr,
        )
    ]


def extract_gst_invoices_batch(
    sources: Sequence[tuple[str, str | Path | bytes | bytearray | BinaryIO]],
    *,
    company_name: str = "",
    ocr_engine: str | Callable[[Image.Image], str] | None = None,
    allow_ocr: bool = True,
    error_logger: ErrorLogger | None = None,
    actor_username: str = "",
) -> PDFBatchResult:
    """Process multiple PDFs in one offline batch, isolating per-file failures cleanly."""
    batch_results: list[PDFExtractionResult] = []
    for filename, source in sources:
        try:
            text, method, engine_used, warnings = _extract_pdf_text_with_metadata(
                source,
                allow_ocr=allow_ocr,
                ocr_engine=ocr_engine,
            )
            parsed = parse_gst_invoice_text(text, company_name=company_name)
            if not parsed.get("ref_no"):
                warnings.append("Could not detect Invoice/Ref number; please verify before staging.")
            if not parsed.get("date"):
                warnings.append("Could not detect Invoice Date; please enter YYYY-MM-DD.")
            if float(parsed.get("taxable_amount") or 0.0) <= 0.0:
                warnings.append("Could not detect a positive Taxable Amount; please verify.")

            batch_results.append(
                PDFExtractionResult(
                    filename=filename,
                    ok=True,
                    data=parsed,
                    text=text,
                    extraction_method=method,
                    ocr_engine_used=engine_used,
                    warnings=warnings,
                )
            )
        except Exception as exc:
            if error_logger is not None:
                friendly = error_logger.record(
                    exc,
                    source="PDF_BATCH",
                    ref_no="",
                    company=company_name,
                    context=filename,
                    actor_username=actor_username,
                )
            else:
                friendly = explain_error(exc)

            batch_results.append(
                PDFExtractionResult(
                    filename=filename,
                    ok=False,
                    error=friendly,
                )
            )

    return PDFBatchResult(results=batch_results)


_BANK_DATE_PREFIX = (
    r"(?:"
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"|[0-9]{2}[-/.][0-9]{2}[-/.][0-9]{4}"
    r"|[0-9]{2}[-/.][0-9]{2}[-/.][0-9]{2}"
    r"|[0-9]{1,2}[-\s]+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[-\s]+[0-9]{2,4}"
    r")"
)
_BANK_DATE_LINE_RE = re.compile(rf"^\s*({_BANK_DATE_PREFIX})(?:\s+(.*))?$", flags=re.IGNORECASE)
_BANK_AMOUNT_TOKEN_RE = re.compile(
    r"(?:INR|Rs\.?|₹)?\s*([0-9][0-9,]*\.[0-9]{2})\s*(Cr|Dr)?\.?",
    flags=re.IGNORECASE,
)


def _parse_bank_pdf_date(raw_date: str):
    """Parse numeric and month-name bank statement PDF dates."""
    from datetime import datetime as _dt

    cleaned = re.sub(r"\s+", " ", raw_date.strip()).replace(".", "/")
    parsed = _parse_date(cleaned)
    if parsed is not None:
        return parsed
    for fmt in ("%d %b %Y", "%d %b %y", "%d-%b-%Y", "%d-%b-%y", "%d %B %Y", "%d-%B-%Y"):
        try:
            return _dt.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _parse_delimited_bank_pdf(text: str) -> list[dict[str, object]]:
    """Parse comma-separated bank statement PDFs (e.g. Indian Bank exports).

    Detects header lines such as:
        Account Number , Transaction Date , Credit Amount , Debit Amount , Closing Balance , Description
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    header_idx: int | None = None
    col_map: dict[str, int] = {}

    for idx, line in enumerate(lines):
        if line.count(",") < 3:
            continue
        parts = [re.sub(r"\s+", " ", p.strip().casefold()) for p in line.split(",")]
        date_i = next((i for i, p in enumerate(parts) if "date" in p), None)
        credit_i = next((i for i, p in enumerate(parts) if "credit" in p or "deposit" in p), None)
        debit_i = next((i for i, p in enumerate(parts) if "debit" in p or "withdrawal" in p), None)
        desc_i = next((i for i, p in enumerate(parts) if any(k in p for k in ("description", "narration", "particular", "remark"))), None)
        if date_i is not None and (credit_i is not None or debit_i is not None) and desc_i is not None:
            header_idx = idx
            col_map = {
                "date": date_i,
                "credit": credit_i if credit_i is not None else -1,
                "debit": debit_i if debit_i is not None else -1,
                "desc": desc_i,
            }
            break

    if header_idx is None:
        return []

    rows: list[dict[str, object]] = []
    desc_idx = col_map["desc"]
    max_needed = max(v for v in col_map.values() if v >= 0)

    for line in lines[header_idx + 1 :]:
        low = line.casefold()
        if low.startswith(("total records", "end of statemen", "page ")):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) <= max_needed:
            continue
        parsed_date = _parse_bank_pdf_date(parts[col_map["date"]])
        if parsed_date is None:
            continue
        credit_amt = _clean_money(parts[col_map["credit"]]) if col_map["credit"] >= 0 else 0.0
        debit_amt = _clean_money(parts[col_map["debit"]]) if col_map["debit"] >= 0 else 0.0
        if credit_amt <= 0 and debit_amt <= 0:
            continue
        # Join any extra comma fragments belonging to the trailing description column
        desc = ",".join(parts[desc_idx:]).strip() if desc_idx >= max_needed else parts[desc_idx].strip()
        ref_match = re.search(r"\b([A-Z]{2,5}[0-9]{6,}[A-Z0-9]*)\b", desc)
        rows.append(
            {
                "date": parsed_date.isoformat(),
                "narration": desc or "Bank transaction",
                "ref_no": ref_match.group(1) if ref_match else "",
                "withdrawal": debit_amt,
                "deposit": credit_amt,
            }
        )
    return rows


def _normalize_split_pdf_dates(text: str) -> str:
    """Rejoin dates that PDF tables wrap across two lines (e.g. '03/04/\\n2026' -> '03/04/2026')."""
    return re.sub(
        r"([0-9]{2}/[0-9]{2}/)\s*\n\s*([0-9]{4})",
        r"\1\2",
        text,
    )


def _parse_indian_bank_tabular_pdf(text: str) -> list[dict[str, object]]:
    """Parse multi-page tabular bank PDFs where amounts appear as '<tx_amt> <balance> <desc>'.

    Uses running Closing Balance arithmetic (prev_bal + tx_amt == cur_bal vs
    prev_bal - tx_amt == cur_bal) to determine Credit vs Debit reliably, with
    description keywords as fallback for the first row or gaps.
    """
    normalized = _normalize_split_pdf_dates(text)
    lines = [ln.strip() for ln in normalized.splitlines() if ln.strip()]
    date_only_re = re.compile(r"^([0-9]{2}/[0-9]{2}/[0-9]{4})$")
    tx_line_re = re.compile(
        r"^([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s+([0-9][0-9,]*\.[0-9]{2})\s+(.+)$"
    )

    entries: list[tuple[str, float, float, list[str]]] = []
    i = 0
    while i < len(lines):
        m_date = date_only_re.match(lines[i])
        if not m_date:
            i += 1
            continue
        parsed_date = _parse_bank_pdf_date(m_date.group(1))
        if parsed_date is None:
            i += 1
            continue
        # Skip optional duplicate Value Date / Post Date immediately following
        j = i + 1
        while j < len(lines) and date_only_re.match(lines[j]):
            j += 1
        if j >= len(lines):
            break
        m_tx = tx_line_re.match(lines[j])
        if not m_tx:
            i = j
            continue
        tx_amt = _clean_money(m_tx.group(1))
        cur_bal = _clean_money(m_tx.group(2))
        desc_parts = [m_tx.group(3).strip()]
        k = j + 1
        while k < len(lines):
            if date_only_re.match(lines[k]):
                break
            low = lines[k].casefold()
            if low.startswith(("page ", "statement generated", "end of statement", "total records", "closing balance description")):
                break
            desc_parts.append(lines[k])
            k += 1
        entries.append((parsed_date.isoformat(), tx_amt, cur_bal, desc_parts))
        i = k

    if not entries:
        return []

    rows: list[dict[str, object]] = []
    prev_bal: float | None = None
    for iso_date, tx_amt, cur_bal, desc_parts in entries:
        if tx_amt <= 0:
            prev_bal = cur_bal
            continue
        desc = " ".join(desc_parts).strip()
        upper_desc = desc.upper()

        is_deposit: bool | None = None
        if prev_bal is not None:
            if abs((prev_bal + tx_amt) - cur_bal) <= 0.05:
                is_deposit = True
            elif abs((prev_bal - tx_amt) - cur_bal) <= 0.05:
                is_deposit = False

        if is_deposit is None:
            if any(kw in upper_desc for kw in ("WITHDRAWAL", "DEBIT", "MIN BAL", "SERV CHG", "CHARGES")):
                is_deposit = False
            elif any(kw in upper_desc for kw in ("DEPOSIT", "CREDIT", "RECEIVED", "INTEREST", "REFUND", "NEFT CR", "IMPS CR", "UPI CR")):
                is_deposit = True
            else:
                is_deposit = False

        prev_bal = cur_bal
        ref_match = re.search(r"\b([A-Z]{2,5}[0-9]{6,}[A-Z0-9]*)\b", desc)
        rows.append(
            {
                "date": iso_date,
                "narration": desc or "Bank transaction",
                "ref_no": ref_match.group(1) if ref_match else "",
                "withdrawal": 0.0 if is_deposit else tx_amt,
                "deposit": tx_amt if is_deposit else 0.0,
            }
        )
    return rows


def parse_bank_statement_text(text: str) -> list[dict[str, object]]:
    """Parse extracted bank statement PDF text into standardized transaction rows.

    Handles comma-delimited PDF tables (e.g. Indian Bank), multi-page tabular PDFs
    with split dates and running balance math, single-line rows, and multi-line
    wrapped narration blocks with numeric or month-name dates.
    Returns rows with keys: ``date``, ``narration``, ``ref_no``, ``withdrawal``, ``deposit``.
    """
    delimited = _parse_delimited_bank_pdf(text)
    if delimited:
        return delimited

    tabular = _parse_indian_bank_tabular_pdf(text)
    if tabular:
        return tabular

    blocks: list[tuple[str, str]] = []
    cur_date: str | None = None
    cur_parts: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _BANK_DATE_LINE_RE.match(line)
        if match and _parse_bank_pdf_date(match.group(1)) is not None:
            if cur_date is not None and cur_parts:
                blocks.append((cur_date, " ".join(cur_parts)))
            cur_date = match.group(1)
            rest = (match.group(2) or "").strip()
            cur_parts = [rest] if rest else []
        elif cur_date is not None:
            # Skip common page footer lines
            low = line.casefold()
            if low.startswith(("page ", "statement generated", "opening balance", "closing balance", "total ")):
                continue
            cur_parts.append(line)

    if cur_date is not None and cur_parts:
        blocks.append((cur_date, " ".join(cur_parts)))

    rows: list[dict[str, object]] = []
    for raw_date, rest in blocks:
        parsed_date = _parse_bank_pdf_date(raw_date)
        if parsed_date is None:
            continue

        amt_matches = list(_BANK_AMOUNT_TOKEN_RE.finditer(rest))
        if not amt_matches:
            continue

        # Heuristic: when trailing closing balance is present (2+ amounts),
        # the transaction amount is the second-to-last amount; otherwise the last.
        tx_match = amt_matches[-2] if len(amt_matches) >= 2 else amt_matches[-1]
        tx_amount = _clean_money(tx_match.group(1))
        if tx_amount <= 0:
            continue

        marker = (tx_match.group(2) or "").strip().upper()
        narration_part = rest[: amt_matches[0].start()].strip(" -|\t")
        if not narration_part:
            narration_part = rest[: tx_match.start()].strip(" -|\t")

        upper_narr = narration_part.upper()
        if marker == "CR":
            is_deposit = True
        elif marker == "DR":
            is_deposit = False
        else:
            is_deposit = any(
                kw in upper_narr
                for kw in ("DEPOSIT", "NEFT CR", "IMPS CR", "UPI CR", "BY CLG", "CREDIT", "RECEIVED", "INTEREST")
            )

        ref_match = re.search(r"\b([A-Z]{2,5}[0-9]{6,}[A-Z0-9]*)\b", narration_part)
        ref_no = ref_match.group(1) if ref_match else ""

        rows.append(
            {
                "date": parsed_date.isoformat(),
                "narration": narration_part or "Bank transaction",
                "ref_no": ref_no,
                "withdrawal": 0.0 if is_deposit else tx_amount,
                "deposit": tx_amount if is_deposit else 0.0,
            }
        )
    return rows


def extract_bank_statement_from_pdf(
    source: str | Path | bytes | bytearray | BinaryIO,
    *,
    allow_ocr: bool = True,
    ocr_engine: str | Callable[[Image.Image], str] | None = None,
) -> "pd.DataFrame":
    """Extract bank statement transactions from a digital or scanned PDF into a DataFrame."""
    import pandas as pd

    text = extract_text_from_pdf(source, allow_ocr=allow_ocr, ocr_engine=ocr_engine)
    rows = parse_bank_statement_text(text)
    if not rows:
        raise ValueError(
            "No bank transaction rows could be parsed from this PDF. "
            "Check that it contains dated lines with amounts, or upload the CSV/Excel statement."
        )
    return pd.DataFrame(rows)
