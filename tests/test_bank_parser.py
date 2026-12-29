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

        by_ref = {r["ref_no"]: r for _, r in mapped.iterrows()}
        # HIGH confidence withdrawal -> READY, included, Bank Cr
        rent = by_ref["BNK-UTR20260401001"]
        assert rent["review_status"] == "READY"
        assert bool(rent["include"]) is True
        assert rent["debit_ledger"] == "Office Rent"
        assert rent["credit_ledger"] == "HDFC Bank"
        assert rent["voucher_type"] == "Payment"

        # ATM withdrawal -> Contra
        atm = by_ref["BNK-ATM00042"]
        assert atm["voucher_type"] == "Contra"
        assert atm["debit_ledger"] == "Cash"
        assert atm["credit_ledger"] == "HDFC Bank"

        # LOW confidence stationery -> NEEDS_REVIEW, unchecked
        stat = by_ref["BNK-POS9981"]
        assert stat["review_status"] == "NEEDS_REVIEW"
        assert bool(stat["include"]) is False

        # Unmatched deposit -> NEEDS_REVIEW, default Receipt, Bank Dr
        dep = by_ref["BNK-UTR20260402099"]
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
        mask = mapped["ref_no"] == "BNK-UTR20260402099"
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
