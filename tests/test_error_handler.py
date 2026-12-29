"""Unit tests for plain-language error handler and persistent ErrorLogger."""

from src.error_handler import ErrorLogger, explain_error


class TestErrorHandler:
    def test_explains_educational_mode_date_error(self):
        friendly = explain_error("Voucher date is not allowed in Educational Mode")
        assert friendly.category == "DATE_RESTRICTED"
        assert "1st, 2nd, or 31st" in friendly.suggested_fix

    def test_explains_tally_offline_error(self):
        friendly = explain_error("Failed to communicate with TallyPrime at http://localhost:9000: Connection refused")
        assert friendly.category == "TALLY_OFFLINE"
        assert "port 9000" in friendly.suggested_fix.casefold()

    def test_explains_missing_ledger_and_scanned_pdf(self):
        assert explain_error("Ledger 'Office Rent' does not exist!").category == "MISSING_LEDGER"
        assert explain_error("No selectable text found in PDF. It may be scanned.").category == "SCANNED_PDF"

    def test_unknown_error_uses_safe_friendly_fallback(self):
        friendly = explain_error("WeirdInternalError: 0xDEADBEEF")
        assert friendly.category == "GENERAL"
        assert friendly.raw_error == "WeirdInternalError: 0xDEADBEEF"

    def test_error_logger_persists_to_errors_jsonl(self, tmp_path):
        logger = ErrorLogger(audit_dir=tmp_path)
        friendly = logger.record(
            "Read timed out (read timeout=30)",
            source="MASTERS_CORE",
            company="Test Company",
            ref_no="T001",
        )
        assert friendly.category == "TALLY_TIMEOUT"

        events = logger.read_events()
        assert len(events) == 1
        assert events[0]["category"] == "TALLY_TIMEOUT"
        assert events[0]["ref_no"] == "T001"
        assert events[0]["source"] == "MASTERS_CORE"
        assert "popup" in events[0]["suggested_fix"].casefold()
