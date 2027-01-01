"""Unit and integration tests for Milestone 4: Item-Level GST Invoices & Credit/Debit Notes."""

from decimal import Decimal
from unittest.mock import MagicMock
import xml.etree.ElementTree as ET

import pandas as pd
import pytest

from src.gst_vouchers import (
    GSTDefaults,
    GSTInvoice,
    GSTLineItem,
    build_gst_voucher_lines,
    build_gst_voucher_xml,
    calculate_gst,
    check_gst_masters,
    load_gst_invoices,
    validate_gst_dataframe,
)
from src.masters import fetch_existing_stock_items, parse_stock_items_xml
from src.validator import SUPPORTED_VOUCHER_TYPES
from src.voucher_builder import assert_balanced


def _item(**overrides) -> GSTLineItem:
    base = {
        "item_name": "Business Laptop",
        "hsn_sac": "84713010",
        "quantity": Decimal("2"),
        "unit": "Nos",
        "rate": Decimal("45000"),
        "gst_rate": None,
        "base_ledger": "",
    }
    base.update(overrides)
    return GSTLineItem(**base)


def _invoice(**overrides) -> GSTInvoice:
    base = {
        "ref_no": "S-ITEM-1",
        "date": "2026-04-01",
        "voucher_type": "Sales",
        "party_ledger": "Apex Traders",
        "base_ledger": "Sales",
        "taxable_amount": Decimal("0"),
        "gst_type": "INTRA",
        "gst_rate": Decimal("18"),
        "narration": "Item-level GST sale",
        "bill_ref_type": "New Ref",
        "bill_name": "INV-ITEM-1",
    }
    base.update(overrides)
    return GSTInvoice(**base)


class TestGSTLineItemAndCalculations:
    def test_backward_compatible_14_field_invoice_without_items(self):
        inv = GSTInvoice(
            "S001",
            "2026-04-01",
            "Sales",
            "Apex Traders",
            "Sales",
            Decimal("1000"),
            "INTRA",
            Decimal("18"),
            "Sale",
            "New Ref",
            "INV-1",
            "",
            "",
            "",
        )
        assert inv.items == ()
        xml = build_gst_voucher_xml(inv)
        root = ET.fromstring(xml)
        assert root.find("ISINVOICE") is None
        assert root.findall("ALLINVENTORYENTRIES.LIST") == []
        assert len(root.findall("ALLLEDGERENTRIES.LIST")) == 4

    def test_per_item_gst_rate_and_taxable_calculation(self):
        inv = _invoice(
            items=(
                _item(item_name="Laptop", hsn_sac="8471", quantity=Decimal("2"), rate=Decimal("45000")),  # 90000 @ 18%
                _item(
                    item_name="Manual",
                    hsn_sac="4901",
                    quantity=Decimal("2"),
                    rate=Decimal("1000"),
                    gst_rate=Decimal("5"),
                    base_ledger="Sales - Books",
                ),  # 2000 @ 5%
            )
        )
        calc = calculate_gst(inv)
        assert calc.taxable == Decimal("92000.00")
        # 90000 * 9% = 8100; 2000 * 2.5% = 50 -> CGST=8150, SGST=8150
        assert calc.cgst == Decimal("8150.00")
        assert calc.sgst == Decimal("8150.00")
        assert calc.igst == Decimal("0.00")
        assert calc.total == Decimal("108300.00")

    def test_reconciles_invoice_taxable_amount_when_positive(self):
        items = (_item(quantity=Decimal("2"), rate=Decimal("1000")),)
        # Matching taxable_amount passes
        ok_inv = _invoice(taxable_amount=Decimal("2000"), items=items)
        assert calculate_gst(ok_inv).taxable == Decimal("2000.00")

        # Mismatched taxable_amount fails
        bad_inv = _invoice(taxable_amount=Decimal("2500"), items=items)
        with pytest.raises(ValueError, match="does not reconcile"):
            calculate_gst(bad_inv)

    def test_validates_item_fields_and_exempt_intra_inter_rules(self):
        with pytest.raises(ValueError, match="HSN/SAC"):
            calculate_gst(_invoice(items=(_item(hsn_sac="  "),)))
        with pytest.raises(ValueError, match="quantity"):
            calculate_gst(_invoice(items=(_item(quantity=Decimal("0")),)))
        with pytest.raises(ValueError, match="unit"):
            calculate_gst(_invoice(items=(_item(unit=""),)))
        with pytest.raises(ValueError, match="rate"):
            calculate_gst(_invoice(items=(_item(rate=Decimal("-10")),)))
        with pytest.raises(ValueError, match="gst_rate = 0"):
            calculate_gst(_invoice(gst_type="EXEMPT", gst_rate=Decimal("0"), items=(_item(gst_rate=Decimal("18")),)))
        with pytest.raises(ValueError, match="gst_rate > 0"):
            calculate_gst(_invoice(gst_type="INTRA", gst_rate=Decimal("0"), items=(_item(gst_rate=Decimal("0")),)))
        with pytest.raises(ValueError, match="gst_rate > 0"):
            calculate_gst(_invoice(gst_type="INTER", gst_rate=Decimal("0"), items=(_item(gst_rate=Decimal("0")),)))


class TestMultiLedgerAndCreditDebitNotes:
    def test_build_gst_voucher_lines_aggregates_per_base_ledger_and_balances(self):
        inv = _invoice(
            base_ledger="Sales - General",
            items=(
                _item(item_name="A", quantity=Decimal("1"), rate=Decimal("1000"), base_ledger="Sales - Hardware"),
                _item(item_name="B", quantity=Decimal("2"), rate=Decimal("500"), base_ledger="Sales - Hardware"),
                _item(item_name="C", quantity=Decimal("1"), rate=Decimal("500"), base_ledger=""),
            ),
        )
        lines = build_gst_voucher_lines(inv)
        assert_balanced(lines)
        ledger_amounts = {ln.ledger: ln.amount for ln in lines}
        assert ledger_amounts["Sales - Hardware"] == 2000.0
        assert ledger_amounts["Sales - General"] == 500.0

    def test_credit_note_defaults_and_xml_signs(self):
        cn = _invoice(
            ref_no="CN001",
            voucher_type="Credit Note",
            party_ledger="Apex Traders",
            base_ledger="Sales",
            gst_type="INTRA",
            gst_rate=Decimal("18"),
            bill_ref_type="Agst Ref",
            bill_name="INV-101",
            narration="Sales return",
            items=(_item(quantity=Decimal("1"), rate=Decimal("1000")),),
        )
        assert cn.effective_cgst_ledger == "Output CGST"
        assert cn.effective_sgst_ledger == "Output SGST"
        assert cn.effective_igst_ledger == "Output IGST"

        lines = build_gst_voucher_lines(cn)
        assert_balanced(lines)

        xml = build_gst_voucher_xml(cn)
        root = ET.fromstring(xml)
        assert root.attrib["VCHTYPE"] == "Credit Note"
        assert root.findtext("ISINVOICE") == "Yes"

        ledger_entries = root.findall("ALLLEDGERENTRIES.LIST")
        # Output CGST + Output SGST (debit/Yes/-) + Party (credit/No/+)
        assert [e.findtext("LEDGERNAME") for e in ledger_entries] == [
            "Output CGST",
            "Output SGST",
            "Apex Traders",
        ]
        assert ledger_entries[0].findtext("ISDEEMEDPOSITIVE") == "Yes"
        assert ledger_entries[0].findtext("AMOUNT") == "-90.00"
        assert ledger_entries[2].findtext("ISDEEMEDPOSITIVE") == "No"
        assert ledger_entries[2].findtext("AMOUNT") == "1180.00"

        inv_entries = root.findall("ALLINVENTORYENTRIES.LIST")
        assert len(inv_entries) == 1
        assert inv_entries[0].findtext("ISDEEMEDPOSITIVE") == "Yes"
        assert inv_entries[0].findtext("AMOUNT") == "-1000.00"
        acct = inv_entries[0].find("ACCOUNTINGALLOCATIONS.LIST")
        assert acct is not None
        assert acct.findtext("LEDGERNAME") == "Sales"
        assert acct.findtext("ISDEEMEDPOSITIVE") == "Yes"
        assert acct.findtext("AMOUNT") == "-1000.00"

    def test_debit_note_defaults_and_xml_signs(self):
        dn = _invoice(
            ref_no="DN001",
            voucher_type="Debit Note",
            party_ledger="Tech Distributors",
            base_ledger="Purchase",
            gst_type="INTER",
            gst_rate=Decimal("18"),
            bill_ref_type="Agst Ref",
            bill_name="BILL-42",
            narration="Purchase return",
            items=(_item(quantity=Decimal("1"), rate=Decimal("2000")),),
        )
        assert dn.effective_cgst_ledger == "Input CGST"
        assert dn.effective_sgst_ledger == "Input SGST"
        assert dn.effective_igst_ledger == "Input IGST"

        lines = build_gst_voucher_lines(dn)
        assert_balanced(lines)

        xml = build_gst_voucher_xml(dn)
        root = ET.fromstring(xml)
        assert root.attrib["VCHTYPE"] == "Debit Note"
        ledger_entries = root.findall("ALLLEDGERENTRIES.LIST")
        assert [e.findtext("LEDGERNAME") for e in ledger_entries] == [
            "Tech Distributors",
            "Input IGST",
        ]
        assert ledger_entries[0].findtext("ISDEEMEDPOSITIVE") == "Yes"
        assert ledger_entries[0].findtext("AMOUNT") == "-2360.00"
        assert ledger_entries[1].findtext("ISDEEMEDPOSITIVE") == "No"
        assert ledger_entries[1].findtext("AMOUNT") == "360.00"

        inv_entries = root.findall("ALLINVENTORYENTRIES.LIST")
        assert len(inv_entries) == 1
        assert inv_entries[0].findtext("ISDEEMEDPOSITIVE") == "No"
        assert inv_entries[0].findtext("AMOUNT") == "2000.00"

    def test_validator_supports_credit_and_debit_notes(self):
        assert "Credit Note" in SUPPORTED_VOUCHER_TYPES
        assert "Debit Note" in SUPPORTED_VOUCHER_TYPES


class TestInventoryXMLStructure:
    def test_item_invoice_xml_has_required_inventory_tags_and_special_chars(self):
        inv = _invoice(
            items=(
                _item(
                    item_name='Monitor 27" <Pro> & Stand',
                    hsn_sac="85285200",
                    quantity=Decimal("2.50"),
                    unit="Nos",
                    rate=Decimal("12000"),
                    base_ledger="Sales - Hardware & Peripherals",
                ),
            )
        )
        xml = build_gst_voucher_xml(inv)
        root = ET.fromstring(xml)
        assert root.findtext("ISINVOICE") == "Yes"

        inv_list = root.findall("ALLINVENTORYENTRIES.LIST")
        assert len(inv_list) == 1
        item_el = inv_list[0]
        assert item_el.findtext("STOCKITEMNAME") == 'Monitor 27" <Pro> & Stand'
        assert item_el.findtext("ISDEEMEDPOSITIVE") == "No"
        assert item_el.findtext("RATE") == "12000.00/Nos"
        assert item_el.findtext("AMOUNT") == "30000.00"
        assert item_el.findtext("ACTUALQTY") == " 2.5 Nos"
        assert item_el.findtext("BILLEDQTY") == " 2.5 Nos"
        assert item_el.findtext("HSNCODE") == "85285200"
        assert item_el.findtext("GSTHSNNAME") == "85285200"

        acct = item_el.find("ACCOUNTINGALLOCATIONS.LIST")
        assert acct is not None
        assert acct.findtext("LEDGERNAME") == "Sales - Hardware & Peripherals"
        assert acct.findtext("ISDEEMEDPOSITIVE") == "No"
        assert acct.findtext("AMOUNT") == "30000.00"

        # Base ledger must NOT be duplicated in ALLLEDGERENTRIES.LIST
        ledger_names = [e.findtext("LEDGERNAME") for e in root.findall("ALLLEDGERENTRIES.LIST")]
        assert "Sales - Hardware & Peripherals" not in ledger_names
        assert ledger_names == ["Apex Traders", "Output CGST", "Output SGST"]


class TestItemDataFrameValidationAndMasters:
    def test_grouped_item_rows_derive_taxable_and_allow_varying_item_fields(self):
        df = pd.DataFrame(
            [
                {
                    "ref_no": "S100",
                    "date": "2026-04-01",
                    "voucher_type": "Sales",
                    "party_ledger": "Apex Traders",
                    "base_ledger": "Sales - Hardware",
                    "gst_type": "INTRA",
                    "gst_rate": 18,
                    "bill_ref_type": "New Ref",
                    "bill_name": "INV-100",
                    "narration": "Multi-item",
                    "item_name": "Laptop",
                    "hsn_sac": "84713010",
                    "quantity": 2,
                    "unit": "Nos",
                    "rate": 45000,
                },
                {
                    "ref_no": "s100",
                    "date": "2026-04-01",
                    "voucher_type": "Sales",
                    "party_ledger": "Apex Traders",
                    "base_ledger": "Sales - Software",
                    "gst_type": "INTRA",
                    "gst_rate": 5,
                    "bill_ref_type": "New Ref",
                    "bill_name": "INV-100",
                    "narration": "Multi-item",
                    "item_name": "Manual",
                    "hsn_sac": "49011010",
                    "quantity": 2,
                    "unit": "Nos",
                    "rate": 1000,
                },
            ]
        )
        defaults = GSTDefaults(output_cgst="CGST", output_sgst="SGST", output_igst="IGST")
        report = validate_gst_dataframe(df, defaults=defaults)
        assert report.ok is True
        assert len(report.valid_rows) == 1
        inv = report.valid_rows[0].invoice
        assert inv is not None
        assert len(inv.items) == 2
        assert inv.effective_cgst_ledger == "CGST"
        assert report.valid_rows[0].breakdown.taxable == Decimal("92000.00")
        assert report.valid_rows[0].breakdown.cgst == Decimal("8150.00")

    def test_rejects_mismatched_header_fields_across_same_ref_no(self):
        df = pd.DataFrame(
            [
                {
                    "ref_no": "S100",
                    "date": "2026-04-01",
                    "voucher_type": "Sales",
                    "party_ledger": "Apex Traders",
                    "base_ledger": "Sales",
                    "gst_type": "INTRA",
                    "gst_rate": 18,
                    "narration": "Same",
                    "item_name": "Laptop",
                    "hsn_sac": "8471",
                    "quantity": 1,
                    "unit": "Nos",
                    "rate": 1000,
                },
                {
                    "ref_no": "S100",
                    "date": "2026-04-01",
                    "voucher_type": "Sales",
                    "party_ledger": "Other Party",
                    "base_ledger": "Sales",
                    "gst_type": "INTRA",
                    "gst_rate": 18,
                    "narration": "Same",
                    "item_name": "Mouse",
                    "hsn_sac": "8471",
                    "quantity": 1,
                    "unit": "Nos",
                    "rate": 500,
                },
            ]
        )
        report = validate_gst_dataframe(df)
        assert report.ok is False
        assert len(report.invalid_rows) == 1
        assert any("Header mismatch" in e and "party_ledger" in e for e in report.invalid_rows[0].errors)

    def test_rejects_incomplete_item_columns_and_preserves_non_item_duplicate_rejection(self):
        incomplete_df = pd.DataFrame(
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
                    "narration": "Incomplete item cols",
                    "item_name": "Laptop",
                }
            ]
        )
        inc_report = validate_gst_dataframe(incomplete_df)
        assert inc_report.ok is False
        assert any("Incomplete item-level GST columns" in e for e in inc_report.file_errors)

        non_item_dup = pd.DataFrame(
            [
                {
                    "ref_no": "CN01",
                    "date": "2026-04-01",
                    "voucher_type": "Credit Note",
                    "party_ledger": "Apex Traders",
                    "base_ledger": "Sales",
                    "taxable_amount": 1000,
                    "gst_type": "INTRA",
                    "gst_rate": 18,
                    "narration": "First",
                },
                {
                    "ref_no": "cn01",
                    "date": "2026-04-01",
                    "voucher_type": "Credit Note",
                    "party_ledger": "Apex Traders",
                    "base_ledger": "Sales",
                    "taxable_amount": 1000,
                    "gst_type": "INTRA",
                    "gst_rate": 18,
                    "narration": "Duplicate",
                },
            ]
        )
        dup_report = validate_gst_dataframe(non_item_dup)
        assert dup_report.ok is False
        assert any("Duplicate ref_no" in e for e in dup_report.invalid_rows[0].errors)

    def test_load_sample_gst_item_invoices_csv(self):
        invoices = load_gst_invoices("data/samples/gst_item_invoices.csv")
        assert len(invoices) == 5
        vtypes = [inv.voucher_type for inv in invoices]
        assert "Sales" in vtypes
        assert "Purchase" in vtypes
        assert "Credit Note" in vtypes
        assert "Debit Note" in vtypes
        for inv in invoices:
            assert len(inv.items) >= 1
            xml = build_gst_voucher_xml(inv)
            root = ET.fromstring(xml)
            assert root.findtext("ISINVOICE") == "Yes"

    def test_check_gst_masters_checks_per_item_base_ledgers_without_auto_create(self):
        inv = _invoice(
            base_ledger="Sales - General",
            items=(
                _item(base_ledger="Sales - Hardware"),
                _item(item_name="Manual", hsn_sac="4901", rate=Decimal("500"), base_ledger="Sales - Software"),
            ),
        )
        existing = {
            "Apex Traders": "Sundry Debtors",
            "Sales - General": "Sales Accounts",
            "Sales - Hardware": "Sales Accounts",
            "Output CGST": "Duties & Taxes",
            "Output SGST": "Duties & Taxes",
        }
        results = {item.ledger: item for item in check_gst_masters([inv], existing)}
        assert results["Sales - Hardware"].status == "EXISTS"
        assert results["Sales - Software"].status == "MISSING"
        assert results["Output CGST"].status == "EXISTS"

    def test_parse_and_fetch_existing_stock_items_read_only(self):
        xml = """
        <ENVELOPE><BODY><DATA><COLLECTION>
          <STOCKITEM NAME="Business Laptop"><NAME>Business Laptop</NAME><PARENT>&#4; Electronics</PARENT></STOCKITEM>
          <STOCKITEM NAME="27-inch Monitor"><PARENT>Peripherals</PARENT></STOCKITEM>
        </COLLECTION></DATA></BODY></ENVELOPE>
        """
        parsed = parse_stock_items_xml(xml)
        assert parsed == {"Business Laptop": "Electronics", "27-inch Monitor": "Peripherals"}

        client = MagicMock()
        client.export_data.return_value = xml
        fetched = fetch_existing_stock_items(client)
        assert fetched == parsed
        client.export_data.assert_called_once()
        client.import_data.assert_not_called()
        client.create_ledger.assert_not_called()
