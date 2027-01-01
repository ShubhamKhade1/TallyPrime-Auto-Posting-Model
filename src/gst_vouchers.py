"""Sales, Purchase, Credit Note & Debit Note voucher builder with GST & inventory items.

Supports:
- Intra-state GST (`INTRA`): splits `gst_rate` evenly into CGST + SGST.
- Inter-state GST (`INTER`): applies full `gst_rate` as IGST.
- Exempt / zero-rated (`EXEMPT`): 0% tax, two-line invoice with bill reference.
- Bill allocations (`BILLALLOCATIONS.LIST`) on the party ledger line.
- Item-level GST invoices (`ALLINVENTORYENTRIES.LIST`) with HSN/SAC, qty, unit, rate,
  and per-item GST rates / base ledgers.
- Credit Notes (Sales Return) and Debit Notes (Purchase Return).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Iterable

import pandas as pd

from src.masters import _normalize_name
from src.validator import EDUCATIONAL_ALLOWED_DAYS, _is_blank, _parse_date
from src.voucher_builder import (
    InventoryLine,
    VoucherLine,
    assert_balanced,
    build_balanced_voucher_xml,
    build_inventory_voucher_xml,
)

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

GST_ITEM_COLUMNS: tuple[str, ...] = (
    "item_name",
    "hsn_sac",
    "quantity",
    "unit",
    "rate",
)

GST_ITEM_HEADER_COLUMNS: tuple[str, ...] = (
    "date",
    "voucher_type",
    "party_ledger",
    "gst_type",
    "bill_ref_type",
    "bill_name",
    "narration",
)

ALLOWED_GST_TYPES: frozenset[str] = frozenset({"INTRA", "INTER", "EXEMPT"})
ALLOWED_GST_VOUCHER_TYPES: frozenset[str] = frozenset(
    {"Sales", "Purchase", "Credit Note", "Debit Note"}
)
ALLOWED_BILL_REF_TYPES: frozenset[str] = frozenset({"New Ref", "Agst Ref", "Advance", "On Account"})

_GST_VOUCHER_TYPE_MAP: dict[str, str] = {
    "sales": "Sales",
    "purchase": "Purchase",
    "credit note": "Credit Note",
    "debit note": "Debit Note",
}


def _canonical_gst_voucher_type(raw: str) -> str:
    cleaned = " ".join(raw.strip().split())
    return _GST_VOUCHER_TYPE_MAP.get(cleaned.casefold(), cleaned)


def _q2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class GSTLineItem:
    """Single inventory / service line item within a GST invoice or note."""

    item_name: str
    hsn_sac: str
    quantity: Decimal
    unit: str
    rate: Decimal
    gst_rate: Decimal | None = None
    base_ledger: str = ""

    @property
    def taxable_amount(self) -> Decimal:
        qty = Decimal(str(self.quantity))
        rate_val = Decimal(str(self.rate))
        return _q2(qty * rate_val)


@dataclass(frozen=True)
class GSTInvoice:
    """Validated Sales, Purchase, Credit Note, or Debit Note invoice with GST."""

    ref_no: str
    date: str
    voucher_type: str  # "Sales" | "Purchase" | "Credit Note" | "Debit Note"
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
    items: tuple[GSTLineItem, ...] = ()

    @property
    def effective_bill_name(self) -> str:
        return self.bill_name.strip() or self.ref_no

    @property
    def _uses_output_gst(self) -> bool:
        return self.voucher_type in {"Sales", "Credit Note"}

    @property
    def effective_cgst_ledger(self) -> str:
        return self.cgst_ledger.strip() or (
            "Output CGST" if self._uses_output_gst else "Input CGST"
        )

    @property
    def effective_sgst_ledger(self) -> str:
        return self.sgst_ledger.strip() or (
            "Output SGST" if self._uses_output_gst else "Input SGST"
        )

    @property
    def effective_igst_ledger(self) -> str:
        return self.igst_ledger.strip() or (
            "Output IGST" if self._uses_output_gst else "Input IGST"
        )


@dataclass(frozen=True)
class GSTBreakdown:
    """Calculated tax split and invoice total."""

    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    total: Decimal


def _validate_line_item(item: GSTLineItem, invoice: GSTInvoice) -> Decimal:
    """Validate one GSTLineItem and return its effective GST rate."""
    if not item.item_name.strip():
        raise ValueError("Item name cannot be blank.")
    if not item.hsn_sac.strip():
        raise ValueError(f"Missing HSN/SAC code for item '{item.item_name}'.")
    qty = Decimal(str(item.quantity))
    if qty <= Decimal("0"):
        raise ValueError(f"Invalid quantity for item '{item.item_name}': quantity must be positive.")
    if not item.unit.strip():
        raise ValueError(f"Missing unit for item '{item.item_name}'.")
    rate_val = Decimal(str(item.rate))
    if rate_val <= Decimal("0"):
        raise ValueError(f"Invalid rate for item '{item.item_name}': rate must be positive.")
    eff_base = item.base_ledger.strip() or invoice.base_ledger.strip()
    if not eff_base:
        raise ValueError(f"Missing base_ledger for item '{item.item_name}'.")

    eff_rate = Decimal(str(item.gst_rate)) if item.gst_rate is not None else Decimal(str(invoice.gst_rate))
    if eff_rate < Decimal("0"):
        raise ValueError(f"gst_rate cannot be negative, got {eff_rate}.")
    return eff_rate


def calculate_gst(invoice: GSTInvoice) -> GSTBreakdown:
    """Validate GST parameters and compute CGST/SGST/IGST amounts rounded to 2 decimals."""
    if invoice.voucher_type not in ALLOWED_GST_VOUCHER_TYPES:
        raise ValueError(
            f"Unsupported GST voucher_type '{invoice.voucher_type}'. "
            "Use Sales, Purchase, Credit Note, or Debit Note."
        )
    if invoice.gst_type not in ALLOWED_GST_TYPES:
        raise ValueError(f"Unsupported gst_type '{invoice.gst_type}'. Use INTRA, INTER, or EXEMPT.")
    if invoice.bill_ref_type not in ALLOWED_BILL_REF_TYPES:
        raise ValueError(
            f"Unsupported bill_ref_type '{invoice.bill_ref_type}'. "
            f"Use {', '.join(sorted(ALLOWED_BILL_REF_TYPES))}."
        )

    if invoice.items:
        inv_taxable = _q2(Decimal(str(invoice.taxable_amount)))
        if inv_taxable < Decimal("0.00"):
            raise ValueError(f"taxable_amount cannot be negative, got {invoice.taxable_amount}.")

        item_rates: list[tuple[GSTLineItem, Decimal]] = []
        for item in invoice.items:
            eff_rate = _validate_line_item(item, invoice)
            item_rates.append((item, eff_rate))

        taxable = _q2(sum((item.taxable_amount for item in invoice.items), Decimal("0.00")))
        if taxable <= Decimal("0.00"):
            raise ValueError(f"taxable_amount must be positive, got {taxable}.")
        if inv_taxable > Decimal("0.00") and abs(taxable - inv_taxable) > Decimal("0.01"):
            raise ValueError(
                f"Invoice taxable_amount ({inv_taxable:.2f}) does not reconcile with "
                f"sum of item taxable amounts ({taxable:.2f})."
            )

        if invoice.gst_type == "EXEMPT":
            if any(eff_rate != Decimal("0") for _, eff_rate in item_rates):
                raise ValueError("EXEMPT invoice must have gst_rate = 0.")
            cgst = sgst = igst = Decimal("0.00")
        elif invoice.gst_type == "INTRA":
            cgst = Decimal("0.00")
            sgst = Decimal("0.00")
            igst = Decimal("0.00")
            for item, eff_rate in item_rates:
                half_rate = eff_rate / Decimal("2")
                cgst += _q2(item.taxable_amount * half_rate / Decimal("100"))
                sgst += _q2(item.taxable_amount * half_rate / Decimal("100"))
            cgst = _q2(cgst)
            sgst = _q2(sgst)
            if cgst + sgst <= Decimal("0.00"):
                raise ValueError("INTRA invoice must have gst_rate > 0 (or use EXEMPT).")
        else:  # INTER
            cgst = Decimal("0.00")
            sgst = Decimal("0.00")
            igst = Decimal("0.00")
            for item, eff_rate in item_rates:
                igst += _q2(item.taxable_amount * eff_rate / Decimal("100"))
            igst = _q2(igst)
            if igst <= Decimal("0.00"):
                raise ValueError("INTER invoice must have gst_rate > 0 (or use EXEMPT).")

        total = _q2(taxable + cgst + sgst + igst)
        return GSTBreakdown(taxable=taxable, cgst=cgst, sgst=sgst, igst=igst, total=total)

    # Non-item invoice calculation
    taxable = _q2(Decimal(str(invoice.taxable_amount)))
    if taxable <= Decimal("0.00"):
        raise ValueError(f"taxable_amount must be positive, got {invoice.taxable_amount}.")
    if not invoice.base_ledger.strip():
        raise ValueError("base_ledger cannot be blank.")

    rate = Decimal(str(invoice.gst_rate))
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
    """Build balanced VoucherLine entries for Sales, Purchase, Credit Note, or Debit Note."""
    calc = calculate_gst(invoice)
    # Sales and Debit Note (purchase return) debit party; Purchase and Credit Note (sales return) credit party
    party_is_debit = invoice.voucher_type in {"Sales", "Debit Note"}

    party_line = VoucherLine(
        ledger=invoice.party_ledger,
        amount=float(calc.total),
        is_debit=party_is_debit,
        bill_ref_type=invoice.bill_ref_type,
        bill_name=invoice.effective_bill_name,
    )

    if invoice.items:
        base_totals: dict[str, Decimal] = {}
        for item in invoice.items:
            ledger = item.base_ledger.strip() or invoice.base_ledger.strip()
            base_totals[ledger] = _q2(base_totals.get(ledger, Decimal("0.00")) + item.taxable_amount)
        base_lines = [
            VoucherLine(
                ledger=ledger,
                amount=float(amt),
                is_debit=not party_is_debit,
            )
            for ledger, amt in base_totals.items()
        ]
    else:
        base_lines = [
            VoucherLine(
                ledger=invoice.base_ledger,
                amount=float(calc.taxable),
                is_debit=not party_is_debit,
            )
        ]

    gst_lines: list[VoucherLine] = []
    if calc.cgst > Decimal("0.00"):
        gst_lines.append(
            VoucherLine(
                ledger=invoice.effective_cgst_ledger,
                amount=float(calc.cgst),
                is_debit=not party_is_debit,
            )
        )
    if calc.sgst > Decimal("0.00"):
        gst_lines.append(
            VoucherLine(
                ledger=invoice.effective_sgst_ledger,
                amount=float(calc.sgst),
                is_debit=not party_is_debit,
            )
        )
    if calc.igst > Decimal("0.00"):
        gst_lines.append(
            VoucherLine(
                ledger=invoice.effective_igst_ledger,
                amount=float(calc.igst),
                is_debit=not party_is_debit,
            )
        )

    lines: list[VoucherLine] = (
        [party_line, *base_lines, *gst_lines]
        if party_is_debit
        else [*base_lines, *gst_lines, party_line]
    )
    assert_balanced(lines)
    return lines


def build_gst_voucher_xml(invoice: GSTInvoice) -> str:
    """Build a balanced TallyPrime XML voucher (ledger-only or item-level with ALLINVENTORYENTRIES.LIST)."""
    lines = build_gst_voucher_lines(invoice)
    if not invoice.items:
        return build_balanced_voucher_xml(
            voucher_type=invoice.voucher_type,
            voucher_date=invoice.date,
            lines=lines,
            narration=invoice.narration,
            reference=invoice.effective_bill_name,
        )

    calc = calculate_gst(invoice)
    party_is_debit = invoice.voucher_type in {"Sales", "Debit Note"}
    party_line = VoucherLine(
        ledger=invoice.party_ledger,
        amount=float(calc.total),
        is_debit=party_is_debit,
        bill_ref_type=invoice.bill_ref_type,
        bill_name=invoice.effective_bill_name,
    )
    gst_lines: list[VoucherLine] = []
    if calc.cgst > Decimal("0.00"):
        gst_lines.append(
            VoucherLine(
                ledger=invoice.effective_cgst_ledger,
                amount=float(calc.cgst),
                is_debit=not party_is_debit,
            )
        )
    if calc.sgst > Decimal("0.00"):
        gst_lines.append(
            VoucherLine(
                ledger=invoice.effective_sgst_ledger,
                amount=float(calc.sgst),
                is_debit=not party_is_debit,
            )
        )
    if calc.igst > Decimal("0.00"):
        gst_lines.append(
            VoucherLine(
                ledger=invoice.effective_igst_ledger,
                amount=float(calc.igst),
                is_debit=not party_is_debit,
            )
        )

    ledger_lines = [party_line, *gst_lines] if party_is_debit else [*gst_lines, party_line]
    inventory_lines = [
        InventoryLine(
            stock_item=item.item_name.strip(),
            quantity=item.quantity,
            unit=item.unit.strip(),
            rate=item.rate,
            amount=item.taxable_amount,
            is_debit=not party_is_debit,
            hsn_sac=item.hsn_sac.strip(),
            base_ledger=(item.base_ledger.strip() or invoice.base_ledger.strip()),
        )
        for item in invoice.items
    ]
    return build_inventory_voucher_xml(
        voucher_type=invoice.voucher_type,
        voucher_date=invoice.date,
        ledger_lines=ledger_lines,
        inventory_lines=inventory_lines,
        narration=invoice.narration,
        reference=invoice.effective_bill_name,
    )


def _opt_str(row: pd.Series, col: str, default: str = "") -> str:
    if col not in row.index or pd.isna(row[col]):
        return default
    val = str(row[col]).strip()
    return val if val else default


def _parse_decimal(value: object) -> Decimal | None:
    if _is_blank(value):
        return None
    try:
        return Decimal(str(value).strip().replace(",", ""))
    except InvalidOperation:
        return None


def load_gst_invoices(file_path: str | Path) -> list[GSTInvoice]:
    """Load and parse GST invoices (ledger-only or item-level) from Excel or CSV."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"GST invoice file not found: {path}")

    suffix = path.suffix.casefold()
    dtype_map = {"ref_no": str, "bill_name": str, "hsn_sac": str}
    if suffix in {".xlsx", ".xls"}:
        df = pd.read_excel(path, dtype=dtype_map)
    elif suffix == ".csv":
        df = pd.read_csv(path, dtype=dtype_map)
    else:
        raise ValueError(f"Unsupported file type '{suffix}'. Use .xlsx, .xls, or .csv.")

    report = validate_gst_dataframe(df, educational_mode_warning=False)
    if report.file_errors:
        raise ValueError("; ".join(report.file_errors))
    if report.invalid_rows:
        all_errs = [err for row in report.invalid_rows for err in row.errors]
        raise ValueError("; ".join(all_errs))
    return [row.invoice for row in report.valid_rows if row.invoice is not None]


@dataclass(frozen=True)
class GSTDefaults:
    """Configurable default GST tax ledger names (e.g., from the Streamlit sidebar)."""

    output_cgst: str = "Output CGST"
    output_sgst: str = "Output SGST"
    output_igst: str = "Output IGST"
    input_cgst: str = "Input CGST"
    input_sgst: str = "Input SGST"
    input_igst: str = "Input IGST"


@dataclass
class GSTRowResult:
    """Validation outcome for a single GST invoice row (or grouped item invoice)."""

    row_index: int
    ref_no: str
    invoice: GSTInvoice | None = None
    breakdown: GSTBreakdown | None = None
    raw_data: dict[str, object] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return not self.errors and self.invoice is not None and self.breakdown is not None


@dataclass
class GSTValidationReport:
    """Full validation report for an uploaded GST invoice sheet."""

    file_errors: list[str] = field(default_factory=list)
    rows: list[GSTRowResult] = field(default_factory=list)

    @property
    def valid_rows(self) -> list[GSTRowResult]:
        return [r for r in self.rows if r.is_valid]

    @property
    def invalid_rows(self) -> list[GSTRowResult]:
        return [r for r in self.rows if not r.is_valid]

    @property
    def ok(self) -> bool:
        return not self.file_errors and not self.invalid_rows


@dataclass(frozen=True)
class GSTMasterCheckItem:
    """Result of checking one GST-invoice ledger against TallyPrime's existing ledgers."""

    ledger: str
    status: str  # "EXISTS" | "MISSING" | "NEAR_DUPLICATE"
    details: str
    matched_existing: str | None = None
    suggested_group: str = ""


def _validate_non_item_gst_dataframe(
    normalized_df: pd.DataFrame,
    active_defaults: GSTDefaults,
    educational_mode_warning: bool,
) -> GSTValidationReport:
    report = GSTValidationReport()
    missing = [c for c in GST_REQUIRED_COLUMNS if c not in normalized_df.columns]
    if missing:
        report.file_errors.append(f"Missing required GST column(s): {', '.join(missing)}")
        return report

    if normalized_df.empty:
        report.file_errors.append("Input file contains zero GST invoice rows.")
        return report

    seen_refs: dict[str, int] = {}

    for idx, row in normalized_df.iterrows():
        row_num = int(idx) + 1
        errors: list[str] = []
        warnings: list[str] = []
        raw_data = {col: row[col] for col in GST_REQUIRED_COLUMNS}

        for col in GST_REQUIRED_COLUMNS:
            if _is_blank(row[col]):
                errors.append(f"Column '{col}' is blank.")

        ref_no = "" if _is_blank(row["ref_no"]) else str(row["ref_no"]).strip()
        if ref_no:
            ref_key = ref_no.casefold()
            if ref_key in seen_refs:
                errors.append(f"Duplicate ref_no '{ref_no}' (first seen on row {seen_refs[ref_key]}).")
            else:
                seen_refs[ref_key] = row_num

        parsed_date = _parse_date(row["date"])
        if not _is_blank(row["date"]) and parsed_date is None:
            errors.append(f"Invalid date '{row['date']}'. Use YYYY-MM-DD.")
        elif parsed_date is not None and educational_mode_warning:
            if parsed_date.day not in EDUCATIONAL_ALLOWED_DAYS:
                warnings.append(
                    f"Date {parsed_date.isoformat()} may be rejected in TallyPrime Educational mode "
                    "(only days 1, 2, and 31 are allowed)."
                )

        taxable_amount = _parse_decimal(row["taxable_amount"])
        if not _is_blank(row["taxable_amount"]) and taxable_amount is None:
            errors.append(f"Invalid taxable_amount '{row['taxable_amount']}'.")

        gst_rate = _parse_decimal(row["gst_rate"])
        if not _is_blank(row["gst_rate"]) and gst_rate is None:
            errors.append(f"Invalid gst_rate '{row['gst_rate']}'.")

        invoice: GSTInvoice | None = None
        breakdown: GSTBreakdown | None = None
        if parsed_date is not None and taxable_amount is not None and gst_rate is not None and not errors:
            vtype_canonical = _canonical_gst_voucher_type(str(row["voucher_type"]))
            is_output = vtype_canonical in {"Sales", "Credit Note"}

            cgst_override = _opt_str(row, "cgst_ledger", "")
            sgst_override = _opt_str(row, "sgst_ledger", "")
            igst_override = _opt_str(row, "igst_ledger", "")

            candidate = GSTInvoice(
                ref_no=ref_no,
                date=parsed_date.isoformat(),
                voucher_type=vtype_canonical,
                party_ledger=str(row["party_ledger"]).strip(),
                base_ledger=str(row["base_ledger"]).strip(),
                taxable_amount=taxable_amount,
                gst_type=str(row["gst_type"]).strip().upper(),
                gst_rate=gst_rate,
                narration=str(row["narration"]).strip(),
                bill_ref_type=_opt_str(row, "bill_ref_type", "New Ref"),
                bill_name=_opt_str(row, "bill_name", ""),
                cgst_ledger=cgst_override or (
                    active_defaults.output_cgst if is_output else active_defaults.input_cgst
                ),
                sgst_ledger=sgst_override or (
                    active_defaults.output_sgst if is_output else active_defaults.input_sgst
                ),
                igst_ledger=igst_override or (
                    active_defaults.output_igst if is_output else active_defaults.input_igst
                ),
            )
            try:
                breakdown = calculate_gst(candidate)
                invoice = candidate
            except ValueError as exc:
                errors.append(str(exc))
        elif parsed_date is not None and taxable_amount is not None and gst_rate is not None:
            # Also capture GST calculation errors even when earlier errors (like duplicate ref_no) exist
            vtype_canonical = _canonical_gst_voucher_type(str(row["voucher_type"]))
            is_output = vtype_canonical in {"Sales", "Credit Note"}
            candidate = GSTInvoice(
                ref_no=ref_no,
                date=parsed_date.isoformat(),
                voucher_type=vtype_canonical,
                party_ledger="" if _is_blank(row["party_ledger"]) else str(row["party_ledger"]).strip(),
                base_ledger="" if _is_blank(row["base_ledger"]) else str(row["base_ledger"]).strip(),
                taxable_amount=taxable_amount,
                gst_type="" if _is_blank(row["gst_type"]) else str(row["gst_type"]).strip().upper(),
                gst_rate=gst_rate,
                narration="" if _is_blank(row["narration"]) else str(row["narration"]).strip(),
                bill_ref_type=_opt_str(row, "bill_ref_type", "New Ref"),
                bill_name=_opt_str(row, "bill_name", ""),
                cgst_ledger=_opt_str(row, "cgst_ledger", "") or (
                    active_defaults.output_cgst if is_output else active_defaults.input_cgst
                ),
                sgst_ledger=_opt_str(row, "sgst_ledger", "") or (
                    active_defaults.output_sgst if is_output else active_defaults.input_sgst
                ),
                igst_ledger=_opt_str(row, "igst_ledger", "") or (
                    active_defaults.output_igst if is_output else active_defaults.input_igst
                ),
            )
            try:
                calculate_gst(candidate)
            except ValueError as exc:
                errors.append(str(exc))

        report.rows.append(
            GSTRowResult(
                row_index=row_num,
                ref_no=ref_no,
                invoice=invoice,
                breakdown=breakdown,
                raw_data=raw_data,
                errors=errors,
                warnings=warnings,
            )
        )

    return report


def _extract_normalized_header(row: pd.Series) -> dict[str, str]:
    parsed_date = _parse_date(row["date"])
    date_val = parsed_date.isoformat() if parsed_date is not None else (
        "" if _is_blank(row["date"]) else str(row["date"]).strip()
    )
    vtype_val = "" if _is_blank(row["voucher_type"]) else _canonical_gst_voucher_type(str(row["voucher_type"]))
    party_val = "" if _is_blank(row["party_ledger"]) else str(row["party_ledger"]).strip()
    gst_type_val = "" if _is_blank(row["gst_type"]) else str(row["gst_type"]).strip().upper()
    bill_ref_val = _opt_str(row, "bill_ref_type", "New Ref")
    bill_name_val = _opt_str(row, "bill_name", "")
    narration_val = "" if _is_blank(row["narration"]) else str(row["narration"]).strip()
    return {
        "date": date_val,
        "voucher_type": vtype_val,
        "party_ledger": party_val,
        "gst_type": gst_type_val,
        "bill_ref_type": bill_ref_val,
        "bill_name": bill_name_val,
        "narration": narration_val,
    }


def _validate_item_gst_dataframe(
    normalized_df: pd.DataFrame,
    active_defaults: GSTDefaults,
    educational_mode_warning: bool,
) -> GSTValidationReport:
    report = GSTValidationReport()
    required_cols = (
        "ref_no",
        "date",
        "voucher_type",
        "party_ledger",
        "base_ledger",
        "gst_type",
        "gst_rate",
        "narration",
    ) + GST_ITEM_COLUMNS

    missing = [c for c in required_cols if c not in normalized_df.columns]
    if missing:
        report.file_errors.append(f"Missing required GST item column(s): {', '.join(missing)}")
        return report

    if normalized_df.empty:
        report.file_errors.append("Input file contains zero GST invoice rows.")
        return report

    grouped_rows: dict[str, list[tuple[int, pd.Series]]] = {}
    blank_ref_rows: list[tuple[int, pd.Series]] = []

    for idx, row in normalized_df.iterrows():
        row_num = int(idx) + 1
        ref_no = "" if _is_blank(row["ref_no"]) else str(row["ref_no"]).strip()
        if not ref_no:
            blank_ref_rows.append((row_num, row))
        else:
            grouped_rows.setdefault(ref_no.casefold(), []).append((row_num, row))

    for row_num, row in blank_ref_rows:
        errors = [f"Column '{col}' is blank." for col in required_cols if _is_blank(row[col])]
        raw_data = {col: row[col] for col in normalized_df.columns}
        report.rows.append(
            GSTRowResult(
                row_index=row_num,
                ref_no="",
                invoice=None,
                breakdown=None,
                raw_data=raw_data,
                errors=errors,
                warnings=[],
            )
        )

    for _, row_entries in grouped_rows.items():
        first_row_num, first_row = row_entries[0]
        ref_no = str(first_row["ref_no"]).strip()
        group_errors: list[str] = []
        group_warnings: list[str] = []
        seen_warnings: set[str] = set()
        expected_header = _extract_normalized_header(first_row)

        items: list[GSTLineItem] = []
        cgst_override = ""
        sgst_override = ""
        igst_override = ""
        first_date_iso: str | None = None
        first_gst_rate: Decimal | None = None

        for row_num, row in row_entries:
            row_errors: list[str] = []
            for col in required_cols:
                if _is_blank(row[col]):
                    row_errors.append(f"Row {row_num}: Column '{col}' is blank.")

            parsed_date = _parse_date(row["date"])
            if not _is_blank(row["date"]) and parsed_date is None:
                row_errors.append(f"Row {row_num}: Invalid date '{row['date']}'. Use YYYY-MM-DD.")
            elif parsed_date is not None:
                if first_date_iso is None:
                    first_date_iso = parsed_date.isoformat()
                if educational_mode_warning and parsed_date.day not in EDUCATIONAL_ALLOWED_DAYS:
                    warn = (
                        f"Date {parsed_date.isoformat()} may be rejected in TallyPrime Educational mode "
                        "(only days 1, 2, and 31 are allowed)."
                    )
                    if warn not in seen_warnings:
                        seen_warnings.add(warn)
                        group_warnings.append(warn)

            if row_num != first_row_num:
                row_header = _extract_normalized_header(row)
                for hcol in GST_ITEM_HEADER_COLUMNS:
                    if row_header[hcol] != expected_header[hcol]:
                        row_errors.append(
                            f"Row {row_num}: Header mismatch for ref_no '{ref_no}' on '{hcol}' "
                            f"('{row_header[hcol]}' != '{expected_header[hcol]}' from row {first_row_num})."
                        )

            qty = _parse_decimal(row["quantity"])
            if not _is_blank(row["quantity"]):
                if qty is None:
                    row_errors.append(f"Row {row_num}: Invalid quantity '{row['quantity']}'.")
                elif qty <= Decimal("0"):
                    row_errors.append(
                        f"Row {row_num}: Invalid quantity '{row['quantity']}': quantity must be greater than zero."
                    )

            rate = _parse_decimal(row["rate"])
            if not _is_blank(row["rate"]):
                if rate is None:
                    row_errors.append(f"Row {row_num}: Invalid rate '{row['rate']}'.")
                elif rate <= Decimal("0"):
                    row_errors.append(
                        f"Row {row_num}: Invalid rate '{row['rate']}': rate must be greater than zero."
                    )

            gst_rate = _parse_decimal(row["gst_rate"])
            if not _is_blank(row["gst_rate"]) and gst_rate is None:
                row_errors.append(f"Row {row_num}: Invalid gst_rate '{row['gst_rate']}'.")
            elif gst_rate is not None and first_gst_rate is None:
                first_gst_rate = gst_rate

            if "taxable_amount" in row.index and not _is_blank(row["taxable_amount"]):
                row_taxable = _parse_decimal(row["taxable_amount"])
                if row_taxable is None:
                    row_errors.append(f"Row {row_num}: Invalid taxable_amount '{row['taxable_amount']}'.")
                elif qty is not None and qty > 0 and rate is not None and rate > 0:
                    derived = _q2(qty * rate)
                    if abs(_q2(row_taxable) - derived) > Decimal("0.01"):
                        row_errors.append(
                            f"Row {row_num}: taxable_amount ({_q2(row_taxable):.2f}) does not match "
                            f"quantity * rate ({derived:.2f})."
                        )

            if not cgst_override:
                cgst_override = _opt_str(row, "cgst_ledger", "")
            if not sgst_override:
                sgst_override = _opt_str(row, "sgst_ledger", "")
            if not igst_override:
                igst_override = _opt_str(row, "igst_ledger", "")

            if row_errors:
                group_errors.extend(row_errors)
            elif qty is not None and rate is not None and gst_rate is not None:
                items.append(
                    GSTLineItem(
                        item_name=str(row["item_name"]).strip(),
                        hsn_sac=str(row["hsn_sac"]).strip(),
                        quantity=qty,
                        unit=str(row["unit"]).strip(),
                        rate=rate,
                        gst_rate=gst_rate,
                        base_ledger=str(row["base_ledger"]).strip(),
                    )
                )

        invoice: GSTInvoice | None = None
        breakdown: GSTBreakdown | None = None
        if not group_errors and first_date_iso is not None and first_gst_rate is not None and items:
            vtype_canonical = expected_header["voucher_type"]
            is_output = vtype_canonical in {"Sales", "Credit Note"}
            total_taxable = _q2(sum((it.taxable_amount for it in items), Decimal("0.00")))

            candidate = GSTInvoice(
                ref_no=ref_no,
                date=first_date_iso,
                voucher_type=vtype_canonical,
                party_ledger=expected_header["party_ledger"],
                base_ledger=str(first_row["base_ledger"]).strip(),
                taxable_amount=total_taxable,
                gst_type=expected_header["gst_type"],
                gst_rate=first_gst_rate,
                narration=expected_header["narration"],
                bill_ref_type=expected_header["bill_ref_type"],
                bill_name=expected_header["bill_name"],
                cgst_ledger=cgst_override or (
                    active_defaults.output_cgst if is_output else active_defaults.input_cgst
                ),
                sgst_ledger=sgst_override or (
                    active_defaults.output_sgst if is_output else active_defaults.input_sgst
                ),
                igst_ledger=igst_override or (
                    active_defaults.output_igst if is_output else active_defaults.input_igst
                ),
                items=tuple(items),
            )
            try:
                breakdown = calculate_gst(candidate)
                invoice = candidate
            except ValueError as exc:
                group_errors.append(str(exc))

        raw_data = {col: first_row[col] for col in normalized_df.columns}
        if breakdown is not None:
            raw_data["taxable_amount"] = float(breakdown.taxable)
        elif items:
            raw_data["taxable_amount"] = float(
                _q2(sum((it.taxable_amount for it in items), Decimal("0.00")))
            )

        report.rows.append(
            GSTRowResult(
                row_index=first_row_num,
                ref_no=ref_no,
                invoice=invoice,
                breakdown=breakdown,
                raw_data=raw_data,
                errors=group_errors,
                warnings=group_warnings,
            )
        )

    return report


def validate_gst_dataframe(
    df: pd.DataFrame,
    defaults: GSTDefaults | None = None,
    educational_mode_warning: bool = True,
) -> GSTValidationReport:
    """Validate a GST invoice DataFrame (ledger-only or item-level) without aborting on first error."""
    active_defaults = defaults or GSTDefaults()
    normalized_df = df.copy()
    normalized_df.columns = [str(c).strip().casefold() for c in normalized_df.columns]

    present_item_cols = [c for c in GST_ITEM_COLUMNS if c in normalized_df.columns]
    if not present_item_cols:
        return _validate_non_item_gst_dataframe(normalized_df, active_defaults, educational_mode_warning)

    if len(present_item_cols) < len(GST_ITEM_COLUMNS):
        missing_item_cols = [c for c in GST_ITEM_COLUMNS if c not in normalized_df.columns]
        return GSTValidationReport(
            file_errors=[
                f"Incomplete item-level GST columns. Missing: {', '.join(missing_item_cols)}"
            ]
        )

    return _validate_item_gst_dataframe(normalized_df, active_defaults, educational_mode_warning)


def check_gst_masters(
    invoices: Iterable[GSTInvoice],
    existing_ledgers: dict[str, str],
) -> list[GSTMasterCheckItem]:
    """Check every ledger used by GST invoices against TallyPrime's existing ledgers.

    Safety policy: GST/party/base ledgers are NEVER auto-created. Missing or
    near-duplicate ledgers are reported with the exact suggested TallyPrime group
    so the accountant can create or fix them in TallyPrime first.
    """
    required_ledgers: dict[str, str] = {}
    for inv in invoices:
        calc = calculate_gst(inv)
        is_sales_side = inv.voucher_type in {"Sales", "Credit Note"}
        party_group = "Sundry Debtors" if is_sales_side else "Sundry Creditors"
        base_group = "Sales Accounts" if is_sales_side else "Purchase Accounts"

        required_ledgers.setdefault(inv.party_ledger, party_group)
        if inv.base_ledger.strip():
            required_ledgers.setdefault(inv.base_ledger.strip(), base_group)
        for item in inv.items:
            if item.base_ledger.strip():
                required_ledgers.setdefault(item.base_ledger.strip(), base_group)
        if calc.cgst > Decimal("0.00"):
            required_ledgers.setdefault(inv.effective_cgst_ledger, "Duties & Taxes")
        if calc.sgst > Decimal("0.00"):
            required_ledgers.setdefault(inv.effective_sgst_ledger, "Duties & Taxes")
        if calc.igst > Decimal("0.00"):
            required_ledgers.setdefault(inv.effective_igst_ledger, "Duties & Taxes")

    norm_to_existing: dict[str, str] = {}
    for name in existing_ledgers:
        norm_to_existing.setdefault(_normalize_name(name), name)

    items: list[GSTMasterCheckItem] = []
    for ledger in sorted(required_ledgers):
        suggested_group = required_ledgers[ledger]
        if ledger in existing_ledgers:
            items.append(
                GSTMasterCheckItem(
                    ledger=ledger,
                    status="EXISTS",
                    details="Found in TallyPrime.",
                    matched_existing=ledger,
                    suggested_group=existing_ledgers[ledger] or suggested_group,
                )
            )
            continue

        norm = _normalize_name(ledger)
        if norm in norm_to_existing:
            existing_match = norm_to_existing[norm]
            items.append(
                GSTMasterCheckItem(
                    ledger=ledger,
                    status="NEAR_DUPLICATE",
                    details=(
                        f"Looks like a near-duplicate of existing ledger '{existing_match}'. "
                        "Use the exact Tally name."
                    ),
                    matched_existing=existing_match,
                    suggested_group=existing_ledgers.get(existing_match, suggested_group),
                )
            )
            continue

        items.append(
            GSTMasterCheckItem(
                ledger=ledger,
                status="MISSING",
                details=(
                    f"Not found in TallyPrime. Create '{ledger}' under '{suggested_group}' "
                    "in TallyPrime before posting."
                ),
                suggested_group=suggested_group,
            )
        )

    return items
