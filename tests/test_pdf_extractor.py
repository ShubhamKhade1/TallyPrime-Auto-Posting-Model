"""Unit tests for digital PDF GST invoice text parser."""

from src.pdf_extractor import parse_gst_invoice_text


class TestPDFInvoiceParser:
    def test_parses_intra_state_sales_invoice_text(self):
        text = """
        TAX INVOICE (SALES)
        SELLER / SUPPLIER
        Test Company
        101 Business Park, Pune
        GSTIN: 27AABCT1234F1Z5
        INVOICE DETAILS
        Invoice No:   INV-2026-001
        Invoice Date: 2026-04-01
        Ref No:       S001
        BILL TO / BUYER
        Apex Traders
        45 Market Road, Mumbai
        Taxable Value INR 10,000.00
        Output CGST @ 9% INR 900.00
        Output SGST @ 9% INR 900.00
        Grand Total INR 11,800.00
        Narration: Intra-state sale of services
        """
        row = parse_gst_invoice_text(text, company_name="Test Company")
        assert row["voucher_type"] == "Sales"
        assert row["ref_no"] == "S001"
        assert row["bill_name"] == "INV-2026-001"
        assert row["date"] == "2026-04-01"
        assert row["party_ledger"] == "Apex Traders"
        assert row["taxable_amount"] == 10000.0
        assert row["gst_type"] == "INTRA"
        assert row["gst_rate"] == 18.0
        assert row["narration"] == "Intra-state sale of services"

    def test_parses_inter_state_purchase_bill_text(self):
        text = """
        TAX INVOICE (PURCHASE BILL)
        SELLER / SUPPLIER
        Cloud Infra Pvt Ltd
        88 Tech Tower, Bengaluru
        INVOICE DETAILS
        Invoice No: BILL-882
        Invoice Date: 2026-04-02
        Ref No: P002
        BILL TO / BUYER
        Test Company
        Taxable Value INR 12,000.00
        Input IGST @ 5% INR 600.00
        Grand Total INR 12,600.00
        Narration: Inter-state hosting invoice
        """
        row = parse_gst_invoice_text(text, company_name="Test Company")
        assert row["voucher_type"] == "Purchase"
        assert row["ref_no"] == "P002"
        assert row["bill_name"] == "BILL-882"
        assert row["date"] == "2026-04-02"
        assert row["party_ledger"] == "Cloud Infra Pvt Ltd"
        assert row["taxable_amount"] == 12000.0
        assert row["gst_type"] == "INTER"
        assert row["gst_rate"] == 5.0

    def test_infers_exempt_and_taxable_from_grand_total(self):
        text = """
        TAX INVOICE (SALES)
        BILL TO / BUYER
        Local Clinic
        Invoice No: INV-EX-01
        Invoice Date: 2026-04-02
        Grand Total: Rs. 8,000.00
        """
        row = parse_gst_invoice_text(text)
        assert row["gst_type"] == "EXEMPT"
        assert row["gst_rate"] == 0.0
        assert row["taxable_amount"] == 8000.0
        assert row["party_ledger"] == "Local Clinic"
