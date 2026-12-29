"""Unit tests for Phase 1 TallyPrime XML client."""

from unittest.mock import MagicMock, patch
import xml.etree.ElementTree as ET

import pytest
import requests

from src.tally_client import (
    TallyClient,
    TallyConnectionError,
    build_export_envelope,
    build_import_envelope,
    build_ledger_xml,
    build_simple_voucher_xml,
    escape_xml_attr,
    escape_xml_text,
    parse_tally_response,
)


class TestEscapingAndEnvelopes:
    def test_escape_xml_text(self):
        assert escape_xml_text("A & B <Co>") == "A &amp; B &lt;Co&gt;"

    def test_escape_xml_attr(self):
        assert escape_xml_attr('Rent "April" & \'May\'') == "Rent &quot;April&quot; &amp; &apos;May&apos;"

    def test_import_envelope_is_well_formed_xml(self):
        body = build_ledger_xml('Rent & "Utilities"', "Indirect Expenses")
        envelope = build_import_envelope("All Masters", body, "Test & Demo Co")
        root = ET.fromstring(envelope)
        assert root.findtext(".//TALLYREQUEST") == "Import Data"
        assert root.findtext(".//REPORTNAME") == "All Masters"
        assert root.findtext(".//SVCURRENTCOMPANY") == "Test & Demo Co"
        ledger = root.find(".//LEDGER")
        assert ledger is not None
        assert ledger.attrib["NAME"] == 'Rent & "Utilities"'
        assert ledger.attrib["ACTION"] == "Create"
        assert ledger.findtext("PARENT") == "Indirect Expenses"

    def test_export_envelope_is_well_formed_xml(self):
        envelope = build_export_envelope(
            export_id="All Ledgers",
            company="Test Company",
            extra_vars={"SVEXPORTFORMAT": "$$SysName:XML"},
        )
        root = ET.fromstring(envelope)
        assert root.findtext(".//TALLYREQUEST") == "Export"
        assert root.findtext(".//TYPE") == "Collection"
        assert root.findtext(".//ID") == "All Ledgers"
        assert root.findtext(".//SVEXPORTFORMAT") == "$$SysName:XML"


class TestVoucherBuilder:
    def test_simple_voucher_sign_convention(self):
        xml = build_simple_voucher_xml(
            voucher_type="Payment",
            voucher_date="2026-04-01",
            debit_ledger="Office Rent",
            credit_ledger="Cash",
            amount=15000,
            narration="Rent for April & May",
        )
        root = ET.fromstring(xml)
        assert root.attrib["VCHTYPE"] == "Payment"
        assert root.attrib["ACTION"] == "Create"
        assert root.findtext("DATE") == "20260401"
        assert root.findtext("VOUCHERTYPENAME") == "Payment"
        assert root.findtext("NARRATION") == "Rent for April & May"

        entries = root.findall("ALLLEDGERENTRIES.LIST")
        assert len(entries) == 2

        dr, cr = entries
        assert dr.findtext("LEDGERNAME") == "Office Rent"
        assert dr.findtext("ISDEEMEDPOSITIVE") == "Yes"
        assert dr.findtext("AMOUNT") == "-15000.00"

        assert cr.findtext("LEDGERNAME") == "Cash"
        assert cr.findtext("ISDEEMEDPOSITIVE") == "No"
        assert cr.findtext("AMOUNT") == "15000.00"

    @pytest.mark.parametrize("bad_amount", [0, -100, -0.01])
    def test_rejects_non_positive_amount(self, bad_amount):
        with pytest.raises(ValueError, match="positive"):
            build_simple_voucher_xml("Payment", "2026-04-01", "Office Rent", "Cash", bad_amount)

    def test_rejects_same_debit_and_credit_ledger(self):
        with pytest.raises(ValueError, match="different"):
            build_simple_voucher_xml("Journal", "2026-04-01", "Cash", "cash", 500)

    def test_rejects_bad_date(self):
        with pytest.raises(ValueError, match="Unsupported date format"):
            build_simple_voucher_xml("Payment", "not-a-date", "Office Rent", "Cash", 100)


class TestResponseParser:
    def test_parses_success_response(self):
        raw = "<RESPONSE><CREATED>1</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS></RESPONSE>"
        res = parse_tally_response(raw)
        assert res.ok is True
        assert res.posted is True
        assert res.created == 1
        assert res.errors == 0
        assert res.line_errors == []

    def test_parses_line_error_even_when_errors_tag_zero(self):
        raw = (
            "<RESPONSE><CREATED>0</CREATED><ERRORS>0</ERRORS>"
            "<LINEERROR>Ledger &apos;Office Rent&apos; does not exist!</LINEERROR>"
            "</RESPONSE>"
        )
        res = parse_tally_response(raw)
        assert res.ok is False
        assert res.posted is False
        assert res.line_errors == ["Ledger 'Office Rent' does not exist!"]

    def test_parses_error_count_failure(self):
        raw = "<RESPONSE><CREATED>0</CREATED><ALTERED>0</ALTERED><ERRORS>1</ERRORS><EXCEPTIONS>0</EXCEPTIONS></RESPONSE>"
        res = parse_tally_response(raw)
        assert res.ok is False
        assert res.posted is False
        assert res.errors == 1

    def test_empty_response_is_not_posted(self):
        res = parse_tally_response("")
        assert res.ok is True
        assert res.posted is False
        assert res.created == 0


class TestTallyClient:
    def test_check_connection_success(self):
        mock_resp = MagicMock(ok=True, status_code=200, text="TallyPrime Server is Running")
        client = TallyClient(url="http://localhost:9000", company="Test Company")
        with patch("src.tally_client.requests.get", return_value=mock_resp) as mock_get:
            result = client.check_connection()
        mock_get.assert_called_once()
        assert result["reachable"] is True
        assert result["status_code"] == 200
        assert "Running" in result["message"]

    def test_check_connection_failure(self):
        client = TallyClient(url="http://localhost:9000", company="Test Company")
        with patch("src.tally_client.requests.get", side_effect=requests.ConnectionError("refused")):
            result = client.check_connection()
        assert result["reachable"] is False
        assert result["status_code"] is None

    def test_post_simple_voucher_sends_utf8_xml(self):
        mock_resp = MagicMock(
            text="<RESPONSE><CREATED>1</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS></RESPONSE>"
        )
        mock_resp.raise_for_status.return_value = None
        client = TallyClient(url="http://localhost:9000", company="Test Company")
        with patch("src.tally_client.requests.post", return_value=mock_resp) as mock_post:
            res = client.post_simple_voucher(
                voucher_type="Payment",
                voucher_date="2026-04-01",
                debit_ledger="Office Rent",
                credit_ledger="Cash",
                amount=15000,
                narration="Rent for April",
            )
        assert res.posted is True
        call_kwargs = mock_post.call_args.kwargs
        assert isinstance(call_kwargs["data"], bytes)
        assert b"<SVCURRENTCOMPANY>Test Company</SVCURRENTCOMPANY>" in call_kwargs["data"]

    def test_send_xml_wraps_connection_error(self):
        client = TallyClient(url="http://localhost:9000", company="Test Company")
        with patch("src.tally_client.requests.post", side_effect=requests.Timeout("timed out")):
            with pytest.raises(TallyConnectionError, match="Failed to communicate"):
                client.send_xml("<ENVELOPE/>")
