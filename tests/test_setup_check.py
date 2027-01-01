"""Unit tests for startup Setup Check."""

from unittest.mock import MagicMock, patch

from src.setup_check import parse_open_companies_xml, run_setup_check


class TestSetupCheck:
    def test_parse_open_companies_xml_sanitizes_control_chars(self):
        xml = """
        <ENVELOPE><BODY><DATA><COLLECTION>
          <COMPANY NAME="Test Company"><NAME>&#4; Test Company</NAME></COMPANY>
          <COMPANY NAME="Live Co"><NAME>Live Co</NAME></COMPANY>
        </COLLECTION></DATA></BODY></ENVELOPE>
        """
        assert parse_open_companies_xml(xml) == ["Test Company", "Live Co"]

    def test_all_checks_pass(self):
        client = MagicMock(url="http://localhost:9000")
        client.check_connection.return_value = {"reachable": True, "status_code": 200, "message": "OK"}
        with (
            patch("src.setup_check.fetch_open_companies", return_value=["Test Company"]),
            patch(
                "src.setup_check.fetch_existing_ledgers",
                return_value={"Cash": "Cash-in-Hand", "Output CGST": "Duties & Taxes"},
            ),
        ):
            report = run_setup_check(client, "Test Company", required_ledgers=("Cash", "Output CGST"))

        assert report.all_ok is True
        assert report.passed_count == 3
        assert all(item.ok for item in report.items)

    def test_reports_unreachable_with_fix(self):
        client = MagicMock(url="http://localhost:9000")
        client.check_connection.return_value = {"reachable": False, "status_code": None, "message": "refused"}
        report = run_setup_check(client, "Test Company", required_ledgers=("Cash",))
        assert report.all_ok is False
        assert report.items[0].ok is False
        assert "port 9000" in report.items[0].fix.casefold()

    def test_reports_wrong_company_open(self):
        client = MagicMock(url="http://localhost:9000")
        client.check_connection.return_value = {"reachable": True, "status_code": 200, "message": "OK"}
        with patch("src.setup_check.fetch_open_companies", return_value=["Other Company"]):
            report = run_setup_check(client, "Test Company", required_ledgers=("Cash",))

        assert report.all_ok is False
        assert report.items[0].ok is True
        assert report.items[1].ok is False
        assert "Other Company" in report.items[1].detail
        assert "Test Company" in report.items[1].fix

    def test_reports_missing_required_ledgers(self):
        client = MagicMock(url="http://localhost:9000")
        client.check_connection.return_value = {"reachable": True, "status_code": 200, "message": "OK"}
        with (
            patch("src.setup_check.fetch_open_companies", return_value=["Test Company"]),
            patch("src.setup_check.fetch_existing_ledgers", return_value={"Cash": "Cash-in-Hand"}),
        ):
            report = run_setup_check(client, "Test Company", required_ledgers=("Cash", "Output CGST", "Output SGST"))

        assert report.all_ok is False
        assert report.items[0].ok is True
        assert report.items[1].ok is True
        assert report.items[2].ok is False
        assert "Output CGST" in report.items[2].detail
        assert "Output SGST" in report.items[2].detail
        assert report.items[2].fix != ""
