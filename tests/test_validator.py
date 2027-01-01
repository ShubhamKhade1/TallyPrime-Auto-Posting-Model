"""Unit tests for Phase 2 input validator."""

import pandas as pd

from src.validator import REQUIRED_COLUMNS, validate_dataframe, validate_file


def _valid_row(**overrides):
    row = {
        "ref_no": "T001",
        "date": "2026-04-01",
        "voucher_type": "Payment",
        "debit_ledger": "Office Rent",
        "debit_group": "Indirect Expenses",
        "credit_ledger": "Cash",
        "credit_group": "Cash-in-Hand",
        "amount": 15000,
        "narration": "Rent for April",
    }
    row.update(overrides)
    return row


class TestValidator:
    def test_valid_dataframe_passes(self):
        df = pd.DataFrame(
            [
                _valid_row(ref_no="T001", amount=15000),
                _valid_row(
                    ref_no="T002",
                    date="2026-04-02",
                    voucher_type="Receipt",
                    debit_ledger="HDFC Bank",
                    debit_group="Bank Accounts",
                    credit_ledger="ABC Traders",
                    credit_group="Sundry Debtors",
                    amount=25000.50,
                    narration="Payment received",
                ),
            ]
        )
        report = validate_dataframe(df)
        assert report.ok is True
        assert len(report.valid_rows) == 2
        assert len(report.invalid_rows) == 0
        assert report.valid_rows[0].data["date"] == "2026-04-01"
        assert report.valid_rows[1].data["amount"] == 25000.50

    def test_missing_columns_reported_as_file_error(self):
        df = pd.DataFrame([{"ref_no": "T001", "amount": 100}])
        report = validate_dataframe(df)
        assert report.ok is False
        assert len(report.file_errors) == 1
        assert "Missing required column" in report.file_errors[0]

    def test_empty_dataframe_reported_as_file_error(self):
        df = pd.DataFrame(columns=REQUIRED_COLUMNS)
        report = validate_dataframe(df)
        assert report.ok is False
        assert "zero transaction rows" in report.file_errors[0]

    def test_blank_cell_rejected(self):
        df = pd.DataFrame([_valid_row(narration="   ")])
        report = validate_dataframe(df)
        assert report.ok is False
        assert any("narration" in err for err in report.invalid_rows[0].errors)

    def test_non_positive_and_non_numeric_amounts_rejected(self):
        df = pd.DataFrame(
            [
                _valid_row(ref_no="T001", amount=0),
                _valid_row(ref_no="T002", amount=-500),
                _valid_row(ref_no="T003", amount="abc"),
            ]
        )
        report = validate_dataframe(df)
        assert len(report.invalid_rows) == 3
        assert "greater than zero" in report.invalid_rows[0].errors[0]
        assert "greater than zero" in report.invalid_rows[1].errors[0]
        assert "Invalid numeric amount" in report.invalid_rows[2].errors[0]

    def test_duplicate_ref_no_rejected(self):
        df = pd.DataFrame([_valid_row(ref_no="T001"), _valid_row(ref_no="t001")])
        report = validate_dataframe(df)
        assert len(report.valid_rows) == 1
        assert len(report.invalid_rows) == 1
        assert "Duplicate ref_no" in report.invalid_rows[0].errors[0]

    def test_same_debit_and_credit_ledger_rejected(self):
        df = pd.DataFrame([_valid_row(debit_ledger="Cash", credit_ledger="cash")])
        report = validate_dataframe(df)
        assert report.ok is False
        assert any("cannot be the same" in err for err in report.invalid_rows[0].errors)

    def test_invalid_date_rejected(self):
        df = pd.DataFrame([_valid_row(date="not-a-date")])
        report = validate_dataframe(df)
        assert report.ok is False
        assert any("Invalid date" in err for err in report.invalid_rows[0].errors)

    def test_educational_mode_date_warning(self):
        df = pd.DataFrame([_valid_row(date="2026-04-15")])
        report = validate_dataframe(df, educational_mode_warning=True)
        assert report.ok is True
        assert len(report.valid_rows[0].warnings) == 1
        assert "Educational mode" in report.valid_rows[0].warnings[0]

    def test_unsupported_voucher_type_rejected(self):
        df = pd.DataFrame([_valid_row(voucher_type="Payroll")])
        report = validate_dataframe(df)
        assert report.ok is False
        assert any("Unsupported voucher_type" in err for err in report.invalid_rows[0].errors)

    def test_missing_file_returns_file_error(self, tmp_path):
        report = validate_file(tmp_path / "does_not_exist.xlsx")
        assert report.ok is False
        assert len(report.file_errors) == 1

    def test_two_digit_year_dates_parsed_day_first(self):
        df = pd.DataFrame(
            [
                _valid_row(ref_no="T001", date="05/04/26"),
                _valid_row(ref_no="T002", date="05-04-26"),
            ]
        )
        report = validate_dataframe(df)
        assert report.ok is True
        assert report.valid_rows[0].data["date"] == "2026-04-05"
        assert report.valid_rows[1].data["date"] == "2026-04-05"
