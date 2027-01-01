"""Unit tests for digital PDF GST invoice text parser."""

from src.pdf_extractor import parse_bank_statement_text, parse_gst_invoice_text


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


class TestPDFBankStatementParser:
    def test_parses_bank_statement_lines_with_dd_mm_yy_and_dr_cr(self):
        text = """
        ICICI Bank Statement
        01/04/26 NEFT-UTR20260401 Office Rent April  15,000.00 Dr  85,000.00 Cr
        05/04/26 NEFT CR-Apex Traders Invoice 101   25,000.00 Cr  1,10,000.00 Cr
        06-04-26 Electricity Bill March             3,200.00      1,06,800.00
        """
        rows = parse_bank_statement_text(text)
        assert len(rows) == 3

        assert rows[0]["date"] == "2026-04-01"
        assert rows[0]["withdrawal"] == 15000.0
        assert rows[0]["deposit"] == 0.0

        assert rows[1]["date"] == "2026-04-05"
        assert rows[1]["deposit"] == 25000.0
        assert rows[1]["withdrawal"] == 0.0

        assert rows[2]["date"] == "2026-04-06"
        assert rows[2]["withdrawal"] == 3200.0

    def test_parses_multiline_month_name_bank_statement(self):
        text = """
        01 Apr 2026
        NEFT/UTR12345678/OFFICE RENT
        15,000.00 Dr  85,000.00 Cr
        02-Apr-26  UPI CR-APEX TRADERS
        25,000.00 Cr  1,10,000.00 Cr
        """
        rows = parse_bank_statement_text(text)
        assert len(rows) == 2
        assert rows[0]["date"] == "2026-04-01"
        assert rows[0]["withdrawal"] == 15000.0
        assert rows[1]["date"] == "2026-04-02"
        assert rows[1]["deposit"] == 25000.0

    def test_parses_indian_bank_comma_delimited_pdf_text(self):
        text = """
        Indian Bank
        Customer Name , TEST PVT.LTD
        Account Number , Transaction Date , Credit Amount , Debit Amount , Closing Balance , Description
        7352897258 ,21/04/2026 , 100000 , , 100000.51 , NO BOOK DEPOSIT TRANSFER NEFT/SRCB/SRCBN52026042136554403/DAKE
        7352897258 ,21/04/2026 , , 65 , 99935.51 , MIN BAL SERV CHG
        7352897258 ,07/07/2026 , , 855.5 , 10205.01 , WITHDRAWAL TRANSFER RAZORPAY
        TOTAL RECORDS , 3
        END OF STATEMENTS - Indian Bank
        """
        rows = parse_bank_statement_text(text)
        assert len(rows) == 3

        assert rows[0]["date"] == "2026-04-21"
        assert rows[0]["deposit"] == 100000.0
        assert rows[0]["withdrawal"] == 0.0

        assert rows[1]["date"] == "2026-04-21"
        assert rows[1]["withdrawal"] == 65.0
        assert rows[1]["deposit"] == 0.0

        assert rows[2]["date"] == "2026-07-07"
        assert rows[2]["withdrawal"] == 855.5
        assert rows[2]["deposit"] == 0.0

    def test_parses_indian_bank_split_date_tabular_pdf_using_balance_math(self):
        text = """
        Closing Balance Description
        03/04/
        2026
        03/04/
        2026
        931 5687.29 UPI CREDIT
        UPI/602076839282/MAHARASHTRA
        06/04/
        2026
        06/04/
        2026
        5776 11463.29 CASH DEPOSIT
        Deposit by SELF
        06/04/
        2026
        06/04/
        2026
        38556 10907.29 WITHDRAWAL TRANSFER
        /IMPS/P2A/609613030663/
        """
        rows = parse_bank_statement_text(text)
        assert len(rows) == 3
        assert rows[0]["date"] == "2026-04-03" and rows[0]["deposit"] == 931.0
        assert rows[1]["date"] == "2026-04-06" and rows[1]["deposit"] == 5776.0
        assert rows[2]["date"] == "2026-04-06" and rows[2]["withdrawal"] == 38556.0

    def test_parses_zoho_gst_einvoice_with_hash_no_and_cgst9(self):
        text = """
        Sub Total 2,95,950.00
        CGST9 (9%) 26,635.50
        SGST9 (9%) 26,635.50
        Total ₹3,49,221.00
        Eszmeletlen Holding Co.
        GSTIN 27AAIFE0994M1ZW
        TAX INVOICE
        # : INV-20262743
        Invoice Date : 30/11/2026
        Bill To
        NETWORK18 MEDIA & INVESTMENTS LTD.
        """
        row = parse_gst_invoice_text(text, company_name="Eszmeletlen Holding Co.")
        assert row["bill_name"] == "INV-20262743"
        assert row["date"] == "2026-11-30"
        assert row["taxable_amount"] == 295950.0
        assert row["gst_type"] == "INTRA"
        assert row["gst_rate"] == 18.0
        assert row["party_ledger"] == "NETWORK18 MEDIA & INVESTMENTS LTD."
