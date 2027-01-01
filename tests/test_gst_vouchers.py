"""Unit tests for Phase 4 GST Sales & Purchase voucher builder."""

from decimal import Decimal
import xml.etree.ElementTree as ET

import pandas as pd
import pytest

from src.gst_vouchers import (
    GSTDefaults,
    GSTInvoice,
    build_gst_voucher_xml,
    calculate_gst,
    check_gst_masters,
    load_gst_invoices,
    validate_gst_dataframe,
)


def _inv(**overrides):
    base = {
        "ref_no": "S001",
        "date": "2026-04-01",
        "voucher_type": "Sales",
        "party_ledger": "Apex Traders",
        "base_ledger": "Sales",
        "taxable_amount": Decimal("10000"),
        "gst_type": "INTRA",
        "gst_rate": Decimal("18"),
        "narration": "Intra-state sale",
        "bill_ref_type": "New Ref",
        "bill_name": "INV-101",
    }
    base.update(overrides)
    return GSTInvoice(**base)


class TestGSTCalculations:
    def test_intra_state_splits_cgst_sgst(self):
        calc = calculate_gst(_inv(taxable_amount=Decimal("10000"), gst_type="INTRA", gst_rate=Decimal("18")))
        assert calc.cgst == Decimal("900.00")
        assert calc.sgst == Decimal("900.00")
        assert calc.igst == Decimal("0.00")
        assert calc.total == Decimal("11800.00")

    def test_inter_state_applies_igst(self):
        calc = calculate_gst(_inv(taxable_amount=Decimal("25000"), gst_type="INTER", gst_rate=Decimal("12")))
        assert calc.cgst == Decimal("0.00")
        assert calc.sgst == Decimal("0.00")
        assert calc.igst == Decimal("3000.00")
        assert calc.total == Decimal("28000.00")

    def test_exempt_invoice_has_zero_tax(self):
        calc = calculate_gst(_inv(taxable_amount=Decimal("8000"), gst_type="EXEMPT", gst_rate=Decimal("0")))
        assert calc.cgst == Decimal("0.00")
        assert calc.sgst == Decimal("0.00")
        assert calc.igst == Decimal("0.00")
        assert calc.total == Decimal("8000.00")

    def test_rejects_exempt_with_nonzero_rate(self):
        with pytest.raises(ValueError, match="gst_rate = 0"):
            calculate_gst(_inv(gst_type="EXEMPT", gst_rate=Decimal("18")))

    def test_rejects_invalid_bill_ref_type(self):
        with pytest.raises(ValueError, match="bill_ref_type"):
            calculate_gst(_inv(bill_ref_type="Bad Ref"))


class TestGSTVoucherXML:
    def test_sales_intra_state_xml_balanced_with_bill_ref(self):
        xml = build_gst_voucher_xml(_inv())
        root = ET.fromstring(xml)
        assert root.attrib["VCHTYPE"] == "Sales"
        entries = root.findall("ALLLEDGERENTRIES.LIST")
        assert len(entries) == 4

        # Party is debited full total with bill allocation
        assert entries[0].findtext("LEDGERNAME") == "Apex Traders"
        assert entries[0].findtext("ISDEEMEDPOSITIVE") == "Yes"
        assert entries[0].findtext("AMOUNT") == "-11800.00"
        bill = entries[0].find("BILLALLOCATIONS.LIST")
        assert bill is not None
        assert bill.findtext("NAME") == "INV-101"
        assert bill.findtext("BILLTYPE") == "New Ref"

        # Base + Output CGST + Output SGST credited
        names = [e.findtext("LEDGERNAME") for e in entries[1:]]
        assert names == ["Sales", "Output CGST", "Output SGST"]

    def test_purchase_inter_state_xml_balanced_with_input_igst(self):
        inv = _inv(
            ref_no="P001",
            voucher_type="Purchase",
            party_ledger="Cloud Vendor",
            base_ledger="Purchase",
            taxable_amount=Decimal("1000"),
            gst_type="INTER",
            gst_rate=Decimal("18"),
            bill_name="BILL-42",
        )
        xml = build_gst_voucher_xml(inv)
        root = ET.fromstring(xml)
        entries = root.findall("ALLLEDGERENTRIES.LIST")
        assert len(entries) == 3

        assert entries[0].findtext("LEDGERNAME") == "Purchase"
        assert entries[0].findtext("AMOUNT") == "-1000.00"
        assert entries[1].findtext("LEDGERNAME") == "Input IGST"
        assert entries[1].findtext("AMOUNT") == "-180.00"
        assert entries[2].findtext("LEDGERNAME") == "Cloud Vendor"
        assert entries[2].findtext("ISDEEMEDPOSITIVE") == "No"
        assert entries[2].findtext("AMOUNT") == "1180.00"

    def test_load_sample_gst_invoices_csv(self):
        invoices = load_gst_invoices("data/samples/gst_invoices.csv")
        assert len(invoices) == 5
        for inv in invoices:
            xml = build_gst_voucher_xml(inv)
            ET.fromstring(xml)


class TestGSTValidationAndMasters:
    def test_validate_gst_dataframe_applies_sidebar_defaults_and_overrides(self):
        df = pd.DataFrame(
            [
                {
                    "ref_no": "S001",
                    "date": "2026-04-01",
                    "voucher_type": "Sales",
                    "party_ledger": "Apex Traders",
                    "base_ledger": "Sales",
                    "taxable_amount": 1000,
                    "gst_type": "INTRA",
                    "gst_rate": 18,
                    "narration": "Uses sidebar defaults",
                },
                {
                    "ref_no": "S002",
                    "date": "2026-04-15",
                    "voucher_type": "Sales",
                    "party_ledger": "Beta Corp",
                    "base_ledger": "Sales",
                    "taxable_amount": 2000,
                    "gst_type": "INTER",
                    "gst_rate": 12,
                    "igst_ledger": "Custom IGST 12%",
                    "narration": "Per-row override + non-EDU date warning",
                },
            ]
        )
        defaults = GSTDefaults(output_cgst="CGST", output_sgst="SGST", output_igst="IGST")
        report = validate_gst_dataframe(df, defaults=defaults, educational_mode_warning=True)
        assert report.ok is True
        assert report.valid_rows[0].invoice.effective_cgst_ledger == "CGST"
        assert report.valid_rows[0].invoice.effective_sgst_ledger == "SGST"
        assert report.valid_rows[1].invoice.effective_igst_ledger == "Custom IGST 12%"
        assert any("Educational mode" in w for w in report.valid_rows[1].warnings)

    def test_validate_gst_dataframe_collects_errors_without_crashing(self):
        df = pd.DataFrame(
            [
                {
                    "ref_no": "S001",
                    "date": "2026-04-01",
                    "voucher_type": "Sales",
                    "party_ledger": "Apex Traders",
                    "base_ledger": "Sales",
                    "taxable_amount": "bad",
                    "gst_type": "INTRA",
                    "gst_rate": 18,
                    "narration": "Bad amount",
                },
                {
                    "ref_no": "s001",
                    "date": "2026-04-01",
                    "voucher_type": "Sales",
                    "party_ledger": "Apex Traders",
                    "base_ledger": "Sales",
                    "taxable_amount": 1000,
                    "gst_type": "EXEMPT",
                    "gst_rate": 18,
                    "narration": "Duplicate ref + nonzero exempt",
                },
            ]
        )
        report = validate_gst_dataframe(df)
        assert report.ok is False
        assert len(report.invalid_rows) == 2
        assert any("taxable_amount" in e for e in report.invalid_rows[0].errors)
        assert any("Duplicate ref_no" in e for e in report.invalid_rows[1].errors)
        assert any("gst_rate = 0" in e for e in report.invalid_rows[1].errors)

    def test_check_gst_masters_flags_missing_and_near_duplicates(self):
        invoices = [
            _inv(party_ledger="apex  traders", base_ledger="Sales", gst_type="INTRA", gst_rate=Decimal("18")),
            _inv(ref_no="S002", party_ledger="Local Clinic", base_ledger="Sales", gst_type="EXEMPT", gst_rate=Decimal("0")),
        ]
        existing = {"Apex Traders": "Sundry Debtors", "Sales": "Sales Accounts", "Output CGST": "Duties & Taxes"}
        items = {i.ledger: i for i in check_gst_masters(invoices, existing)}

        assert items["Sales"].status == "EXISTS"
        assert items["Output CGST"].status == "EXISTS"
        assert items["Output SGST"].status == "MISSING"
        assert items["Output SGST"].suggested_group == "Duties & Taxes"
        assert "Duties & Taxes" in items["Output SGST"].details
        assert items["Local Clinic"].status == "MISSING"
        assert items["Local Clinic"].suggested_group == "Sundry Debtors"
        assert items["apex  traders"].status == "NEAR_DUPLICATE"
        assert items["apex  traders"].matched_existing == "Apex Traders"
        # Exempt invoice must not demand Output IGST
        assert "Output IGST" not in items
