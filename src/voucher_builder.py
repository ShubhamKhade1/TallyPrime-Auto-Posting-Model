"""Voucher XML builders for TallyPrime Auto-Posting Model.

Phase 3 supports the four core two-line voucher types:
    Payment, Receipt, Journal, Contra

Also provides a general balanced multi-line builder (`VoucherLine` and
`build_balanced_voucher_xml`) that enforces sum(debits) == sum(credits)
within 0.01 rounding tolerance—ready for Phase 4 GST/bill-wise extensions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Sequence

from src.tally_client import (
    _format_tally_date,
    escape_xml_attr,
    escape_xml_text,
)
from src.validator import RowValidationResult

CORE_VOUCHER_TYPES: frozenset[str] = frozenset({"Payment", "Receipt", "Journal", "Contra"})


@dataclass(frozen=True)
class VoucherLine:
    """One debit or credit line in a TallyPrime voucher."""

    ledger: str
    amount: float
    is_debit: bool
    bill_ref_type: str | None = None
    bill_name: str | None = None

    def normalized_amount(self) -> Decimal:
        amt = Decimal(str(self.amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if amt <= 0:
            raise ValueError(f"Voucher line amount must be positive, got {self.amount!r}")
        return amt

    def to_xml(self) -> str:
        amt = self.normalized_amount()
        signed = -amt if self.is_debit else amt
        deemed_positive = "Yes" if self.is_debit else "No"

        bill_xml = ""
        if self.bill_ref_type and self.bill_name:
            bill_xml = (
                "<BILLALLOCATIONS.LIST>"
                f"<NAME>{escape_xml_text(self.bill_name)}</NAME>"
                f"<BILLTYPE>{escape_xml_text(self.bill_ref_type)}</BILLTYPE>"
                f"<AMOUNT>{signed:.2f}</AMOUNT>"
                "</BILLALLOCATIONS.LIST>"
            )

        return (
            "<ALLLEDGERENTRIES.LIST>"
            f"<LEDGERNAME>{escape_xml_text(self.ledger)}</LEDGERNAME>"
            f"<ISDEEMEDPOSITIVE>{deemed_positive}</ISDEEMEDPOSITIVE>"
            f"<AMOUNT>{signed:.2f}</AMOUNT>"
            f"{bill_xml}"
            "</ALLLEDGERENTRIES.LIST>"
        )


def assert_balanced(lines: Sequence[VoucherLine], tolerance: Decimal = Decimal("0.01")) -> None:
    """Ensure a voucher has at least two lines and debits equal credits within tolerance."""
    if len(lines) < 2:
        raise ValueError("A voucher must have at least two ledger lines.")

    debit_total = sum((ln.normalized_amount() for ln in lines if ln.is_debit), Decimal("0.00"))
    credit_total = sum((ln.normalized_amount() for ln in lines if not ln.is_debit), Decimal("0.00"))

    if debit_total <= 0 or credit_total <= 0:
        raise ValueError("A voucher must have at least one debit line and one credit line.")

    if abs(debit_total - credit_total) > tolerance:
        raise ValueError(
            f"Unbalanced voucher: debits={debit_total:.2f}, credits={credit_total:.2f} "
            f"(difference={abs(debit_total - credit_total):.2f})."
        )


def build_balanced_voucher_xml(
    voucher_type: str,
    voucher_date: str | date | datetime,
    lines: Sequence[VoucherLine],
    narration: str = "",
    reference: str | None = None,
) -> str:
    """Build a balanced TallyPrime VOUCHER XML element from ledger lines."""
    assert_balanced(lines)
    vtype_attr = escape_xml_attr(voucher_type)
    vtype_text = escape_xml_text(voucher_type)
    tally_date = _format_tally_date(voucher_date)

    ref_xml = f"<REFERENCE>{escape_xml_text(reference)}</REFERENCE>" if reference else ""
    lines_xml = "".join(ln.to_xml() for ln in lines)

    return (
        f'<VOUCHER VCHTYPE="{vtype_attr}" ACTION="Create">'
        f"<DATE>{tally_date}</DATE>"
        f"<VOUCHERTYPENAME>{vtype_text}</VOUCHERTYPENAME>"
        f"{ref_xml}"
        f"<NARRATION>{escape_xml_text(narration)}</NARRATION>"
        f"{lines_xml}"
        "</VOUCHER>"
    )


def _format_qty(value: Decimal | float | int) -> str:
    qty = Decimal(str(value))
    if qty <= 0:
        raise ValueError(f"Inventory quantity must be positive, got {value!r}")
    text = format(qty, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


@dataclass(frozen=True)
class InventoryLine:
    """One stock item allocation line in a TallyPrime inventory/GST voucher."""

    stock_item: str
    quantity: Decimal | float | int
    unit: str
    rate: Decimal | float | int
    amount: Decimal | float | int
    is_debit: bool
    hsn_sac: str
    base_ledger: str

    def normalized_amount(self) -> Decimal:
        amt = Decimal(str(self.amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if amt <= 0:
            raise ValueError(f"Inventory line amount must be positive, got {self.amount!r}")
        return amt

    def to_xml(self) -> str:
        item_clean = self.stock_item.strip()
        if not item_clean:
            raise ValueError("Inventory stock_item cannot be blank.")
        unit_clean = self.unit.strip()
        if not unit_clean:
            raise ValueError(f"Missing unit for stock item '{item_clean}'.")
        hsn_clean = self.hsn_sac.strip()
        if not hsn_clean:
            raise ValueError(f"Missing HSN/SAC code for stock item '{item_clean}'.")
        ledger_clean = self.base_ledger.strip()
        if not ledger_clean:
            raise ValueError(f"Missing base_ledger for stock item '{item_clean}'.")

        qty_str = _format_qty(self.quantity)
        rate_dec = Decimal(str(self.rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if rate_dec <= 0:
            raise ValueError(f"Invalid rate for stock item '{item_clean}': rate must be positive.")

        amt = self.normalized_amount()
        signed = -amt if self.is_debit else amt
        deemed_positive = "Yes" if self.is_debit else "No"
        unit_escaped = escape_xml_text(unit_clean)
        hsn_escaped = escape_xml_text(hsn_clean)

        return (
            "<ALLINVENTORYENTRIES.LIST>"
            f"<STOCKITEMNAME>{escape_xml_text(item_clean)}</STOCKITEMNAME>"
            f"<ISDEEMEDPOSITIVE>{deemed_positive}</ISDEEMEDPOSITIVE>"
            f"<RATE>{rate_dec:.2f}/{unit_escaped}</RATE>"
            f"<AMOUNT>{signed:.2f}</AMOUNT>"
            f"<ACTUALQTY> {qty_str} {unit_escaped}</ACTUALQTY>"
            f"<BILLEDQTY> {qty_str} {unit_escaped}</BILLEDQTY>"
            f"<HSNCODE>{hsn_escaped}</HSNCODE>"
            f"<GSTHSNNAME>{hsn_escaped}</GSTHSNNAME>"
            "<ACCOUNTINGALLOCATIONS.LIST>"
            f"<LEDGERNAME>{escape_xml_text(ledger_clean)}</LEDGERNAME>"
            f"<ISDEEMEDPOSITIVE>{deemed_positive}</ISDEEMEDPOSITIVE>"
            f"<AMOUNT>{signed:.2f}</AMOUNT>"
            "</ACCOUNTINGALLOCATIONS.LIST>"
            "</ALLINVENTORYENTRIES.LIST>"
        )


def build_inventory_voucher_xml(
    voucher_type: str,
    voucher_date: str | date | datetime,
    ledger_lines: Sequence[VoucherLine],
    inventory_lines: Sequence[InventoryLine],
    narration: str = "",
    reference: str | None = None,
) -> str:
    """Build a balanced TallyPrime VOUCHER XML with ALLLEDGERENTRIES.LIST + ALLINVENTORYENTRIES.LIST."""
    if not inventory_lines:
        raise ValueError("Inventory voucher requires at least one InventoryLine.")

    balance_check_lines = list(ledger_lines) + [
        VoucherLine(
            ledger=inv.base_ledger,
            amount=float(inv.normalized_amount()),
            is_debit=inv.is_debit,
        )
        for inv in inventory_lines
    ]
    assert_balanced(balance_check_lines)

    vtype_attr = escape_xml_attr(voucher_type)
    vtype_text = escape_xml_text(voucher_type)
    tally_date = _format_tally_date(voucher_date)
    ref_xml = f"<REFERENCE>{escape_xml_text(reference)}</REFERENCE>" if reference else ""
    ledger_xml = "".join(ln.to_xml() for ln in ledger_lines)
    inventory_xml = "".join(inv.to_xml() for inv in inventory_lines)

    return (
        f'<VOUCHER VCHTYPE="{vtype_attr}" ACTION="Create">'
        "<ISINVOICE>Yes</ISINVOICE>"
        f"<DATE>{tally_date}</DATE>"
        f"<VOUCHERTYPENAME>{vtype_text}</VOUCHERTYPENAME>"
        f"{ref_xml}"
        f"<NARRATION>{escape_xml_text(narration)}</NARRATION>"
        f"{ledger_xml}"
        f"{inventory_xml}"
        "</VOUCHER>"
    )


def build_core_voucher_from_row(row: RowValidationResult) -> str:
    """Convert a validated two-line row into Payment/Receipt/Journal/Contra XML."""
    if not row.is_valid:
        raise ValueError(f"Cannot build XML for invalid row {row.row_index}: {row.errors}")

    vtype = str(row.data["voucher_type"]).strip()
    if vtype not in CORE_VOUCHER_TYPES:
        raise ValueError(
            f"Row {row.row_index} has voucher_type '{vtype}', which is not a core two-line type "
            f"({', '.join(sorted(CORE_VOUCHER_TYPES))})."
        )

    debit_ledger = str(row.data["debit_ledger"]).strip()
    credit_ledger = str(row.data["credit_ledger"]).strip()
    if debit_ledger.casefold() == credit_ledger.casefold():
        raise ValueError(f"Row {row.row_index}: debit and credit ledgers must differ.")

    amount = float(row.data["amount"])
    lines = [
        VoucherLine(ledger=debit_ledger, amount=amount, is_debit=True),
        VoucherLine(ledger=credit_ledger, amount=amount, is_debit=False),
    ]
    return build_balanced_voucher_xml(
        voucher_type=vtype,
        voucher_date=str(row.data["date"]),
        lines=lines,
        narration=str(row.data["narration"]),
        reference=row.ref_no,
    )
