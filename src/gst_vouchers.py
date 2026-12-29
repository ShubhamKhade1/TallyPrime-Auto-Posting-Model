"""Sales & Purchase voucher builder with GST (CGST/SGST/IGST) and bill-wise references.

Phase 4 supports:
- Intra-state GST (`INTRA`): splits `gst_rate` evenly into CGST + SGST.
- Inter-state GST (`INTER`): applies full `gst_rate` as IGST.
- Exempt / zero-rated (`EXEMPT`): 0% tax, two-line invoice with bill reference.
- Bill allocations (`BILLALLOCATIONS.LIST`) on the party ledger line.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pandas as pd

from src.voucher_builder import VoucherLine, build_balanced_voucher_xml

GST_REQUIRED_COLUMNS: tuple[str, ...] = (
    "ref_no",
    "date",
    "voucher_type",
    "party_ledger",
    "base_ledger",
    "taxable_amount",
    "gst_type",
    "gst_rate",
    "narration",
)

ALLOWED_GST_TYPES: frozenset[str] = frozenset({"INTRA", "INTER", "EXEMPT"})
ALLOWED_GST_VOUCHER_TYPES: frozenset[str] = frozenset({"Sales", "Purchase"})
ALLOWED_BILL_REF_TYPES: frozenset[str] = frozenset({"New Ref", "Agst Ref", "Advance", "On Account"})


def _q2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class GSTInvoice:
    """Validated Sales or Purchase invoice with GST and optional bill reference."""

    ref_no: str
    date: str
    voucher_type: str  # "Sales" | "Purchase"
    party_ledger: str
    base_ledger: str
    taxable_amount: Decimal
    gst_type: str  # "INTRA" | "INTER" | "EXEMPT"
    gst_rate: Decimal
    narration: str
    bill_ref_type: str = "New Ref"
    bill_name: str = ""
    cgst_ledger: str = ""
    sgst_ledger: str = ""
    igst_ledger: str = ""

    @property
    def effective_bill_name(self) -> str:
        return self.bill_name.strip() or self.ref_no

    @property
    def effective_cgst_ledger(self) -> str:
        return self.cgst_ledger.strip() or (
            "Output CGST" if self.voucher_type == "Sales" else "Input CGST"
        )

    @property
    def effective_sgst_ledger(self) -> str:
        return self.sgst_ledger.strip() or (
            "Output SGST" if self.voucher_type == "Sales" else "Input SGST"
        )

    @property
    def effective_igst_ledger(self) -> str:
        return self.igst_ledger.strip() or (
            "Output IGST" if self.voucher_type == "Sales" else "Input IGST"
        )


@dataclass(frozen=True)
class GSTBreakdown:
    """Calculated tax split and invoice total."""

    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    total: Decimal


def calculate_gst(invoice: GSTInvoice) -> GSTBreakdown:
    """Validate GST parameters and compute CGST/SGST/IGST amounts rounded to 2 decimals."""
    if invoice.voucher_type not in ALLOWED_GST_VOUCHER_TYPES:
        raise ValueError(f"Unsupported GST voucher_type '{invoice.voucher_type}'. Use Sales or Purchase.")
    if invoice.gst_type not in ALLOWED_GST_TYPES:
        raise ValueError(f"Unsupported gst_type '{invoice.gst_type}'. Use INTRA, INTER, or EXEMPT.")
    if invoice.bill_ref_type not in ALLOWED_BILL_REF_TYPES:
        raise ValueError(
            f"Unsupported bill_ref_type '{invoice.bill_ref_type}'. "
            f"Use {', '.join(sorted(ALLOWED_BILL_REF_TYPES))}."
        )

    taxable = _q2(invoice.taxable_amount)
    if taxable <= Decimal("0.00"):
        raise ValueError(f"taxable_amount must be positive, got {invoice.taxable_amount}.")

    rate = invoice.gst_rate
    if rate < Decimal("0"):
        raise ValueError(f"gst_rate cannot be negative, got {rate}.")

    if invoice.gst_type == "EXEMPT":
        if rate != Decimal("0"):
            raise ValueError("EXEMPT invoice must have gst_rate = 0.")
        cgst = sgst = igst = Decimal("0.00")
    elif invoice.gst_type == "INTRA":
        if rate == Decimal("0"):
            raise ValueError("INTRA invoice must have gst_rate > 0 (or use EXEMPT).")
        half_rate = rate / Decimal("2")
        cgst = _q2(taxable * half_rate / Decimal("100"))
        sgst = _q2(taxable * half_rate / Decimal("100"))
        igst = Decimal("0.00")
    else:  # INTER
        if rate == Decimal("0"):
            raise ValueError("INTER invoice must have gst_rate > 0 (or use EXEMPT).")
        cgst = Decimal("0.00")
        sgst = Decimal("0.00")
        igst = _q2(taxable * rate / Decimal("100"))

    total = _q2(taxable + cgst + sgst + igst)
    return GSTBreakdown(taxable=taxable, cgst=cgst, sgst=sgst, igst=igst, total=total)


def build_gst_voucher_lines(invoice: GSTInvoice) -> list[VoucherLine]:
    """Build balanced VoucherLine entries for a Sales or Purchase GST invoice."""
    calc = calculate_gst(invoice)
    is_sale = invoice.voucher_type == "Sales"

    party_line = VoucherLine(
        ledger=invoice.party_ledger,
        amount=float(calc.total),
        is_debit=is_sale,
        bill_ref_type=invoice.bill_ref_type,
        bill_name=invoice.effective_bill_name,
    )
    base_line = VoucherLine(
        ledger=invoice.base_ledger,
        amount=float(calc.taxable),
        is_debit=not is_sale,
    )

    lines: list[VoucherLine] = [party_line, base_line] if is_sale else [base_line]
    if calc.cgst > Decimal("0.00"):
        lines.append(
            VoucherLine(
                ledger=invoice.effective_cgst_ledger,
                amount=float(calc.cgst),
                is_debit=not is_sale,
            )
        )
    if calc.sgst > Decimal("0.00"):
        lines.append(
            VoucherLine(
                ledger=invoice.effective_sgst_ledger,
                amount=float(calc.sgst),
                is_debit=not is_sale,
            )
        )
    if calc.igst > Decimal("0.00"):
        lines.append(
            VoucherLine(
                ledger=invoice.effective_igst_ledger,
                amount=float(calc.igst),
                is_debit=not is_sale,
            )
        )
    if not is_sale:
        lines.append(party_line)

    return lines


def build_gst_voucher_xml(invoice: GSTInvoice) -> str:
    """Build a balanced Sales or Purchase TallyPrime XML voucher with GST & bill refs."""
    lines = build_gst_voucher_lines(invoice)
    return build_balanced_voucher_xml(
        voucher_type=invoice.voucher_type,
        voucher_date=invoice.date,
        lines=lines,
        narration=invoice.narration,
        reference=invoice.effective_bill_name,
    )


def _opt_str(row: pd.Series, col: str, default: str = "") -> str:
    if col not in row.index or pd.isna(row[col]):
        return default
    val = str(row[col]).strip()
    return val if val else default


def load_gst_invoices(file_path: str | Path) -> list[GSTInvoice]:
    """Load and parse GST invoices from an Excel (.xlsx/.xls) or CSV file."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"GST invoice file not found: {path}")

    suffix = path.suffix.casefold()
    if suffix in {".xlsx", ".xls"}:
        df = pd.read_excel(path, dtype={"ref_no": str, "bill_name": str})
    elif suffix == ".csv":
        df = pd.read_csv(path, dtype={"ref_no": str, "bill_name": str})
    else:
        raise ValueError(f"Unsupported file type '{suffix}'. Use .xlsx, .xls, or .csv.")

    df.columns = [str(c).strip().casefold() for c in df.columns]
    missing = [c for c in GST_REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required GST column(s): {', '.join(missing)}")

    invoices: list[GSTInvoice] = []
    for _, row in df.iterrows():
        inv = GSTInvoice(
            ref_no=str(row["ref_no"]).strip(),
            date=str(row["date"]).strip(),
            voucher_type=str(row["voucher_type"]).strip(),
            party_ledger=str(row["party_ledger"]).strip(),
            base_ledger=str(row["base_ledger"]).strip(),
            taxable_amount=Decimal(str(row["taxable_amount"]).strip().replace(",", "")),
            gst_type=str(row["gst_type"]).strip().upper(),
            gst_rate=Decimal(str(row["gst_rate"]).strip()),
            narration=str(row["narration"]).strip(),
            bill_ref_type=_opt_str(row, "bill_ref_type", "New Ref"),
            bill_name=_opt_str(row, "bill_name", ""),
            cgst_ledger=_opt_str(row, "cgst_ledger", ""),
            sgst_ledger=_opt_str(row, "sgst_ledger", ""),
            igst_ledger=_opt_str(row, "igst_ledger", ""),
        )
        # Validate eagerly on load
        calculate_gst(inv)
        invoices.append(inv)
    return invoices
