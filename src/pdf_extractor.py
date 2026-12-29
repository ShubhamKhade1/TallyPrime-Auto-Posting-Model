"""Digital PDF GST invoice text extractor (Sales & Purchase).

Uses `pypdf` (pure-Python) to read selectable text from digital PDFs and parses
common Indian GST invoice fields into a row dictionary matching our GST schema:
    ref_no, date, voucher_type, party_ledger, base_ledger, taxable_amount,
    gst_type, gst_rate, bill_ref_type, bill_name, narration

Safety note:
    Extracted values are ALWAYS meant to be reviewed/edited by a human in the
    Streamlit UI before posting to TallyPrime. Scanned (image-only) PDFs return
    empty text and raise a clear error advising OCR or manual entry.
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
import re
from typing import BinaryIO

from src.validator import _parse_date

_MONEY_RE = r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)"


def extract_text_from_pdf(source: str | Path | bytes | BinaryIO) -> str:
    """Extract selectable text from all pages of a digital PDF using pypdf."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError(
            "PDF reading requires 'pypdf'. Install it with: pip install pypdf"
        ) from exc

    if isinstance(source, (str, Path)):
        reader = PdfReader(str(source))
    elif isinstance(source, (bytes, bytearray)):
        reader = PdfReader(BytesIO(source))
    else:
        reader = PdfReader(source)

    pages_text = [(page.extract_text() or "").strip() for page in reader.pages]
    combined = "\n".join(t for t in pages_text if t).strip()
    if not combined:
        raise ValueError(
            "No selectable text found in PDF. It may be a scanned/image-only PDF "
            "(OCR is not yet enabled; enter details manually or upload CSV/Excel)."
        )
    return combined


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
    # Clean trailing labels if PDF layout merges columns
    candidate = re.split(r"\s{2,}|\s*\|\s*", candidate)[0].strip()
    return candidate


def parse_gst_invoice_text(text: str, *, company_name: str = "") -> dict[str, object]:
    """Parse raw invoice text into a single GST invoice dictionary for human review."""
    upper = text.upper()

    # 1. Voucher type (Sales vs Purchase)
    if "PURCHASE" in upper or "VENDOR INVOICE" in upper:
        voucher_type = "Purchase"
    else:
        voucher_type = "Sales"

    # 2. Invoice number / Ref no
    invoice_no = _first_match(
        text,
        (
            r"Invoice\s*No\.?\s*[:#]?\s*([A-Za-z0-9/_-]+)",
            r"Bill\s*No\.?\s*[:#]?\s*([A-Za-z0-9/_-]+)",
            r"Bill\s*Name\s*[:#]?\s*([A-Za-z0-9/_-]+)",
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
            r"Invoice\s*Date\s*[:\-]?\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}[-/][0-9]{2}[-/][0-9]{4})",
            r"Date\s*[:\-]?\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}[-/][0-9]{2}[-/][0-9]{4})",
        ),
    )
    parsed_date = _parse_date(raw_date) if raw_date else None
    iso_date = parsed_date.isoformat() if parsed_date else ""

    # 4. Seller & Buyer -> pick counterparty as party_ledger
    seller = _extract_party_section(text, r"SELLER\s*/\s*SUPPLIER|SELLER|SUPPLIER")
    buyer = _extract_party_section(text, r"BILL\s*TO\s*/\s*BUYER|BILL\s*TO|BUYER")

    if voucher_type == "Purchase":
        party_ledger = seller or buyer
    else:
        party_ledger = buyer or seller

    # If the user configured their own company name, avoid picking it as the counterparty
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
        (rf"CGST\s*(?:@\s*[0-9.]+%?)?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",),
    )
    sgst_amt = _extract_amount(
        text,
        (rf"SGST\s*(?:@\s*[0-9.]+%?)?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",),
    )
    igst_amt = _extract_amount(
        text,
        (rf"IGST\s*(?:@\s*[0-9.]+%?)?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",),
    )
    grand_total = _extract_amount(
        text,
        (
            rf"Grand\s*Total\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",
            rf"Total\s*Amount\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*{_MONEY_RE}",
        ),
    )

    # 6. GST type & rate
    cgst_rate = _extract_amount(text, (r"CGST\s*@\s*([0-9.]+)\s*%",))
    sgst_rate = _extract_amount(text, (r"SGST\s*@\s*([0-9.]+)\s*%",))
    igst_rate = _extract_amount(text, (r"IGST\s*@\s*([0-9.]+)\s*%",))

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

    # If taxable wasn't explicitly labeled, infer from grand total - taxes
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
        "base_ledger": voucher_type,  # Defaults to 'Sales' or 'Purchase'
        "taxable_amount": taxable,
        "gst_type": gst_type,
        "gst_rate": float(gst_rate),
        "bill_ref_type": "New Ref",
        "bill_name": invoice_no or ref_no,
        "narration": narration,
    }


def extract_gst_invoice_from_pdf(
    source: str | Path | bytes | BinaryIO,
    *,
    company_name: str = "",
) -> dict[str, object]:
    """Read a digital PDF invoice and parse its fields for GST review."""
    text = extract_text_from_pdf(source)
    return parse_gst_invoice_text(text, company_name=company_name)
