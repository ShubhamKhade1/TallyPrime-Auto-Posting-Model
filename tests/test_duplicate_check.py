"""Unit tests for TallyPrime possible-duplicate detection."""

from src.duplicate_check import (
    find_possible_duplicates,
    parse_tally_vouchers_xml,
)


class TestDuplicateCheck:
    def test_parse_tally_vouchers_xml_and_sanitize(self):
        xml = """
        <ENVELOPE><BODY><DATA><COLLECTION>
          <VOUCHER VCHTYPE="Payment">
            <DATE>20260401</DATE>
            <VOUCHERTYPENAME>&#4; Payment</VOUCHERTYPENAME>
            <REFERENCE>T001</REFERENCE>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>Office Rent</LEDGERNAME>
              <AMOUNT>-15000.00</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>Cash</LEDGERNAME>
              <AMOUNT>15000.00</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
          </VOUCHER>
        </COLLECTION></DATA></BODY></ENVELOPE>
        """
        vouchers = parse_tally_vouchers_xml(xml)
        assert len(vouchers) == 1
        v = vouchers[0]
        assert v.date == "2026-04-01"
        assert v.voucher_type == "Payment"
        assert v.amount == 15000.0
        assert "office rent" in v.ledgers
        assert "cash" in v.ledgers

    def test_detects_matching_date_amount_and_ledger_only(self):
        xml = """
        <ENVELOPE><BODY><DATA><COLLECTION>
          <VOUCHER VCHTYPE="Payment">
            <DATE>20260401</DATE>
            <VOUCHERTYPENAME>Payment</VOUCHERTYPENAME>
            <REFERENCE>OLD-1</REFERENCE>
            <ALLLEDGERENTRIES.LIST><LEDGERNAME>Office Rent</LEDGERNAME><AMOUNT>-15000.00</AMOUNT></ALLLEDGERENTRIES.LIST>
            <ALLLEDGERENTRIES.LIST><LEDGERNAME>HDFC Bank</LEDGERNAME><AMOUNT>15000.00</AMOUNT></ALLLEDGERENTRIES.LIST>
          </VOUCHER>
        </COLLECTION></DATA></BODY></ENVELOPE>
        """
        existing = parse_tally_vouchers_xml(xml)
        candidates = [
            ("NEW-1", "2026-04-01", 15000.00, ("Office Rent", "HDFC Bank")),  # match
            ("NEW-2", "2026-04-02", 15000.00, ("Office Rent", "HDFC Bank")),  # different date
            ("NEW-3", "2026-04-01", 16000.00, ("Office Rent", "HDFC Bank")),  # different amount
            ("NEW-4", "2026-04-01", 15000.00, ("Electricity", "ICICI Bank")),  # different ledgers
        ]
        matches = find_possible_duplicates(candidates, existing)
        assert len(matches) == 1
        assert matches[0].ref_no == "NEW-1"
        assert matches[0].existing_reference == "OLD-1"
