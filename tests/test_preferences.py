"""Unit tests for persistent user preferences and saving manual rules."""

import pandas as pd

from src.mapper import load_rules_csv, suggest_ledger
from src.preferences import (
    UserPreferences,
    load_preferences,
    save_ledger_rule,
    save_preferences,
)


class TestPreferences:
    def test_save_and_load_round_trip(self, tmp_path):
        prefs = UserPreferences(
            company_name="Acme Pvt Ltd",
            bank_ledger="ICICI Bank",
            bank_group="Bank Accounts",
            output_cgst="CGST Output",
            output_sgst="SGST Output",
            output_igst="IGST Output",
            input_cgst="CGST Input",
            input_sgst="SGST Input",
            input_igst="IGST Input",
        )
        save_preferences(prefs, audit_dir=tmp_path)
        loaded = load_preferences(audit_dir=tmp_path)
        assert loaded == prefs

    def test_missing_or_corrupt_prefs_fall_back_to_defaults(self, tmp_path):
        assert load_preferences(audit_dir=tmp_path).bank_ledger == "HDFC Bank"
        (tmp_path / "preferences.json").write_text("{broken", encoding="utf-8")
        assert load_preferences(audit_dir=tmp_path).bank_ledger == "HDFC Bank"

    def test_save_ledger_rule_appends_and_deduplicates(self, tmp_path):
        rules_csv = tmp_path / "ledger_rules.csv"
        added_1 = save_ledger_rule(
            rules_csv,
            keyword="acme rent",
            voucher_type="Payment",
            debit_ledger="Office Rent",
            debit_group="Indirect Expenses",
            credit_ledger="ICICI Bank",
            credit_group="Bank Accounts",
            direction="WITHDRAWAL",
        )
        added_2 = save_ledger_rule(
            rules_csv,
            keyword="ACME RENT",
            voucher_type="Payment",
            debit_ledger="Office Rent",
            debit_group="Indirect Expenses",
            credit_ledger="ICICI Bank",
            credit_group="Bank Accounts",
            direction="WITHDRAWAL",
        )
        assert added_1 is True
        assert added_2 is False

        rules = load_rules_csv(rules_csv)
        assert len(rules) == 1
        sug = suggest_ledger("NEFT ACME RENT APRIL", rules, direction="WITHDRAWAL")
        assert sug.debit_ledger == "Office Rent"
        assert sug.needs_review is False
        # Direction guard prevents matching deposits
        assert suggest_ledger("NEFT ACME RENT REFUND", rules, direction="DEPOSIT").source == "UNMATCHED"
