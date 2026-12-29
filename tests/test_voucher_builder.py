"""Unit tests for Phase 3 voucher builder."""

import xml.etree.ElementTree as ET

import pytest

from src.validator import RowValidationResult
from src.voucher_builder import (
    VoucherLine,
    assert_balanced,
    build_balanced_voucher_xml,
    build_core_voucher_from_row,
)


def _core_row(vtype="Payment", dr="Office Rent", cr="Cash", amount=15000.0):
    return RowValidationResult(
        row_index=1,
        ref_no="T001",
        data={
            "ref_no": "T001",
            "date": "2026-04-01",
            "voucher_type": vtype,
            "debit_ledger": dr,
            "debit_group": "Indirect Expenses",
            "credit_ledger": cr,
            "credit_group": "Cash-in-Hand",
            "amount": amount,
            "narration": "Test narration & notes",
        },
    )


class TestVoucherBuilder:
    @pytest.mark.parametrize("vtype", ["Payment", "Receipt", "Journal", "Contra"])
    def test_builds_all_four_core_voucher_types(self, vtype):
        xml = build_core_voucher_from_row(_core_row(vtype=vtype))
        root = ET.fromstring(xml)
        assert root.attrib["VCHTYPE"] == vtype
        assert root.findtext("VOUCHERTYPENAME") == vtype
        assert root.findtext("REFERENCE") == "T001"
        assert root.findtext("DATE") == "20260401"
        entries = root.findall("ALLLEDGERENTRIES.LIST")
        assert len(entries) == 2
        assert entries[0].findtext("ISDEEMEDPOSITIVE") == "Yes"
        assert entries[0].findtext("AMOUNT") == "-15000.00"
        assert entries[1].findtext("ISDEEMEDPOSITIVE") == "No"
        assert entries[1].findtext("AMOUNT") == "15000.00"

    def test_rejects_unbalanced_multi_line_voucher(self):
        lines = [
            VoucherLine(ledger="Purchases", amount=1000.0, is_debit=True),
            VoucherLine(ledger="Supplier", amount=990.0, is_debit=False),
        ]
        with pytest.raises(ValueError, match="Unbalanced voucher"):
            assert_balanced(lines)

    def test_multi_line_voucher_with_bill_allocation_xml(self):
        lines = [
            VoucherLine(ledger="ABC Traders", amount=1180.0, is_debit=True, bill_ref_type="New Ref", bill_name="INV-101"),
            VoucherLine(ledger="Sales", amount=1000.0, is_debit=False),
            VoucherLine(ledger="CGST", amount=90.0, is_debit=False),
            VoucherLine(ledger="SGST", amount=90.0, is_debit=False),
        ]
        xml = build_balanced_voucher_xml("Sales", "2026-04-01", lines, narration="GST Sale", reference="INV-101")
        root = ET.fromstring(xml)
        bill = root.find(".//BILLALLOCATIONS.LIST")
        assert bill is not None
        assert bill.findtext("NAME") == "INV-101"
        assert bill.findtext("BILLTYPE") == "New Ref"
        assert bill.findtext("AMOUNT") == "-1180.00"

    def test_rejects_non_core_type_in_core_builder(self):
        with pytest.raises(ValueError, match="not a core two-line type"):
            build_core_voucher_from_row(_core_row(vtype="Sales"))
