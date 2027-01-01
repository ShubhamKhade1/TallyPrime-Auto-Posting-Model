"""Unit tests for bank statement parser and rule-based mapper."""

import pandas as pd

from src.bank_parser import (
    auto_promote_bank_header,
    bank_review_df_to_vouchers_df,
    detect_bank_columns,
    map_bank_statement,
)
from src.mapper import load_rules_csv
from src.validator import validate_dataframe


class TestBankStatementParser:
    def test_detects_common_bank_columns(self):
        cols = ["Date", "Narration", "Chq./Ref.No.", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"]
        mapping = detect_bank_columns(cols)
        assert mapping.date_col == "Date"
        assert mapping.desc_col == "Narration"
        assert mapping.debit_col == "Withdrawal Amt."
        assert mapping.credit_col == "Deposit Amt."
        assert mapping.ref_col == "Chq./Ref.No."

    def test_maps_sample_bank_statement_and_flags_review_rows(self):
        df = pd.read_csv("data/samples/bank_statement.csv")
        mapping = detect_bank_columns(list(df.columns))
        rules = load_rules_csv("data/rules/ledger_rules.csv")

        mapped = map_bank_statement(df, mapping, bank_ledger="HDFC Bank", rules=rules)
        assert len(mapped) == 6

        by_narration = {r["narration"]: r for _, r in mapped.iterrows()}
        # HIGH confidence withdrawal -> READY, included, Bank Cr
        rent = by_narration["NEFT-Office Rent April 2026"]
        assert rent["ref_no"].startswith("BNK-20260401-UTR20260401001-")
        assert rent["review_status"] == "READY"
        assert bool(rent["include"]) is True
        assert rent["debit_ledger"] == "Office Rent"
        assert rent["credit_ledger"] == "HDFC Bank"
        assert rent["voucher_type"] == "Payment"

        # ATM withdrawal -> Contra
        atm = by_narration["ATM withdrawal cash"]
        assert atm["ref_no"].startswith("BNK-20260402-ATM00042-")
        assert atm["voucher_type"] == "Contra"
        assert atm["debit_ledger"] == "Cash"
        assert atm["credit_ledger"] == "HDFC Bank"

        # LOW confidence stationery -> NEEDS_REVIEW, unchecked
        stat = by_narration["Stationery purchase local store"]
        assert stat["ref_no"].startswith("BNK-20260402-POS9981-")
        assert stat["review_status"] == "NEEDS_REVIEW"
        assert bool(stat["include"]) is False

        # Unmatched deposit -> NEEDS_REVIEW, default Receipt, Bank Dr
        dep = by_narration["NEFT CR-Unknown Client Transfer"]
        assert dep["ref_no"].startswith("BNK-20260402-UTR20260402099-")
        assert dep["direction"] == "DEPOSIT"
        assert dep["voucher_type"] == "Receipt"
        assert dep["debit_ledger"] == "HDFC Bank"
        assert dep["review_status"] == "NEEDS_REVIEW"
        assert bool(dep["include"]) is False

    def test_deterministic_refs_without_bank_ref_column(self):
        df = pd.DataFrame(
            [
                {"Date": "2026-04-01", "Description": "Office Rent", "Debit": "15,000.00", "Credit": ""},
                {"Date": "2026-04-01", "Description": "Office Rent", "Debit": "15,000.00", "Credit": ""},
            ]
        )
        mapping = detect_bank_columns(list(df.columns))
        rules = load_rules_csv("data/rules/ledger_rules.csv")
        first = map_bank_statement(df, mapping, bank_ledger="HDFC Bank", rules=rules)
        second = map_bank_statement(df, mapping, bank_ledger="HDFC Bank", rules=rules)
        assert list(first["ref_no"]) == list(second["ref_no"])
        assert first["ref_no"].nunique() == 2

    def test_reviewed_rows_validate_cleanly_for_core_posting(self):
        df = pd.read_csv("data/samples/bank_statement.csv")
        mapping = detect_bank_columns(list(df.columns))
        rules = load_rules_csv("data/rules/ledger_rules.csv")
        mapped = map_bank_statement(df, mapping, bank_ledger="HDFC Bank", rules=rules)

        # User edits unknown deposit & opts to include it
        mask = mapped["ref_no"].str.startswith("BNK-20260402-UTR20260402099-")
        mapped.loc[mask, "counterparty_ledger"] = "Apex Traders"
        mapped.loc[mask, "counterparty_group"] = "Sundry Debtors"
        mapped.loc[mask, "include"] = True

        vouchers_df = bank_review_df_to_vouchers_df(mapped, bank_ledger="HDFC Bank")
        assert len(vouchers_df) == 5  # 4 HIGH-confidence + 1 user-reviewed
        report = validate_dataframe(vouchers_df)
        assert report.ok is True

    def test_auto_promotes_header_row_below_bank_metadata(self):
        # Simulates ICICI / HDFC / SBI Excel export with title/account rows on top
        raw = pd.DataFrame(
            [
                ["Account Statement", None, None, None, None],
                ["Account Name: Test Company", None, None, None, None],
                [None, None, None, None, None],
                ["Transaction Date", "Remarks", "Withdrawal Amount", "Deposit Amount", "Balance"],
                ["01/04/2026", "Office Rent April", "15000.00", "", "85000.00"],
                ["02/04/2026", "NEFT Deposit", "", "25000.00", "110000.00"],
            ],
            columns=["Unnamed: 0", "Unnamed: 1", "Unnamed: 2", "Unnamed: 3", "Unnamed: 4"],
        )
        promoted = auto_promote_bank_header(raw)
        mapping = detect_bank_columns(list(promoted.columns))
        assert mapping.date_col == "Transaction Date"
        assert mapping.desc_col == "Remarks"
        assert mapping.debit_col == "Withdrawal Amount"
        assert mapping.credit_col == "Deposit Amount"

        rules = load_rules_csv("data/rules/ledger_rules.csv")
        mapped = map_bank_statement(promoted, mapping, bank_ledger="HDFC Bank", rules=rules)
        assert len(mapped) == 2
        assert list(mapped["amount"]) == [15000.0, 25000.0]

    def test_duplicate_placeholder_ref_across_months_banks_direction_amount_stays_unique(self):
        rules = load_rules_csv("data/rules/ledger_rules.csv")
        df = pd.DataFrame(
            [
                {"Date": "2026-04-01", "Narration": "Office Rent", "Ref No": "000000000000", "Withdrawal": "15000", "Deposit": ""},
                {"Date": "2026-05-01", "Narration": "Office Rent", "Ref No": "000000000000", "Withdrawal": "15000", "Deposit": ""},
                {"Date": "2026-04-01", "Narration": "Office Rent", "Ref No": "000000000000", "Withdrawal": "16000", "Deposit": ""},
                {"Date": "2026-04-01", "Narration": "Office Rent", "Ref No": "000000000000", "Withdrawal": "", "Deposit": "15000"},
            ]
        )
        mapping = detect_bank_columns(list(df.columns))
        hdfc_1 = map_bank_statement(df, mapping, bank_ledger="HDFC Bank", rules=rules)
        hdfc_2 = map_bank_statement(df, mapping, bank_ledger="HDFC Bank", rules=rules)
        icici = map_bank_statement(df.iloc[[0]], mapping, bank_ledger="ICICI Bank", rules=rules)

        assert hdfc_1["ref_no"].nunique() == 4
        assert list(hdfc_1["ref_no"]) == list(hdfc_2["ref_no"])
        assert icici.iloc[0]["ref_no"] != hdfc_1.iloc[0]["ref_no"]

    def test_unreadable_amount_is_flagged_as_error_instead_of_dropped(self):
        rules = load_rules_csv("data/rules/ledger_rules.csv")
        df = pd.DataFrame(
            [
                {"Date": "2026-04-01", "Narration": "Office Rent", "Withdrawal": "INR 1,200.00", "Deposit": ""},
                {"Date": "2026-04-02", "Narration": "Opening balance", "Withdrawal": "-", "Deposit": ""},
                {"Date": "2026-04-02", "Narration": "Electricity", "Withdrawal": "3,200.00", "Deposit": ""},
            ]
        )
        mapping = detect_bank_columns(list(df.columns))
        mapped = map_bank_statement(df, mapping, bank_ledger="HDFC Bank", rules=rules)

        assert len(mapped) == 2
        err_row = mapped[mapped["narration"] == "Office Rent"].iloc[0]
        assert err_row["review_status"] == "ERROR"
        assert bool(err_row["include"]) is False
        assert "INR 1,200.00" in err_row["rule_source"]

        ok_row = mapped[mapped["narration"] == "Electricity"].iloc[0]
        assert ok_row["review_status"] == "READY"
        assert ok_row["amount"] == 3200.0

    def test_deposit_salary_reversal_does_not_match_payment_rule(self):
        rules = load_rules_csv("data/rules/ledger_rules.csv")
        df = pd.DataFrame(
            [
                {"Date": "2026-04-01", "Narration": "SALARY REVERSAL", "Withdrawal": "", "Deposit": "25000.00"},
                {"Date": "2026-04-01", "Narration": "SALARY APRIL", "Withdrawal": "25000.00", "Deposit": ""},
            ]
        )
        mapping = detect_bank_columns(list(df.columns))
        mapped = map_bank_statement(df, mapping, bank_ledger="HDFC Bank", rules=rules)

        rev = mapped[mapped["narration"] == "SALARY REVERSAL"].iloc[0]
        assert rev["direction"] == "DEPOSIT"
        assert rev["voucher_type"] == "Receipt"
        assert rev["review_status"] == "NEEDS_REVIEW"
        assert rev["confidence"] == "NONE"
        assert rev["rule_source"] == "UNMATCHED"
        assert rev["counterparty_ledger"] == ""
        assert bool(rev["include"]) is False

        sal = mapped[mapped["narration"] == "SALARY APRIL"].iloc[0]
        assert sal["direction"] == "WITHDRAWAL"
        assert sal["voucher_type"] == "Payment"
        assert sal["review_status"] == "READY"
        assert sal["debit_ledger"] == "Salaries & Wages"
        assert sal["credit_ledger"] == "HDFC Bank"
