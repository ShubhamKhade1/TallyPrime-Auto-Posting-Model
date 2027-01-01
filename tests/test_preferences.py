"""Unit tests for persistent user preferences and saving manual rules."""

import pandas as pd

from src.mapper import load_rules_csv, suggest_ledger
from src.preferences import (
    BankProfile,
    UserPreferences,
    clear_bank_draft,
    delete_bank_profile,
    extract_short_keyword,
    load_bank_draft,
    load_bank_profiles,
    load_preferences,
    save_bank_draft,
    save_bank_profile,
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

    def test_extract_short_keyword_skips_bank_boilerplate(self):
        assert extract_short_keyword("UPI/12345678/JIO/RECHARGE") == "Jio"
        assert extract_short_keyword("NEFT-AIRTEL BROADBAND APRIL") == "Airtel"
        assert extract_short_keyword("IMPS-SWIGGY INSTAMART") == "Swiggy"

    def test_bank_profile_save_load_and_delete(self, tmp_path):
        profile = BankProfile(
            name="ICICI Current",
            bank_ledger="ICICI Bank",
            bank_group="Bank Accounts",
            date_col="Transaction Date",
            desc_col="Transaction Remarks",
            debit_col="Withdrawal Amt (INR)",
            credit_col="Deposit Amt (INR)",
            ref_col="Cheque. No./Ref. No.",
        )
        save_bank_profile(profile, audit_dir=tmp_path)
        loaded = load_bank_profiles(audit_dir=tmp_path)
        assert loaded == {"ICICI Current": profile}

        assert delete_bank_profile("ICICI Current", audit_dir=tmp_path) is True
        assert delete_bank_profile("ICICI Current", audit_dir=tmp_path) is False
        assert load_bank_profiles(audit_dir=tmp_path) == {}

    def test_bank_draft_save_load_and_clear(self, tmp_path):
        assert load_bank_draft(audit_dir=tmp_path) is None
        save_bank_draft(
            filename="DetailedStatement.xlsx",
            bank_ledger="ICICI Bank",
            bank_group="Bank Accounts",
            rows=[{"ref_no": "BNK-1", "amount": 500.0, "counterparty_ledger": "Office Rent", "include": True}],
            audit_dir=tmp_path,
        )
        loaded = load_bank_draft(audit_dir=tmp_path)
        assert loaded is not None
        assert loaded["filename"] == "DetailedStatement.xlsx"
        assert loaded["bank_ledger"] == "ICICI Bank"
        assert len(loaded["rows"]) == 1

        assert clear_bank_draft(audit_dir=tmp_path) is True
        assert clear_bank_draft(audit_dir=tmp_path) is False
        assert load_bank_draft(audit_dir=tmp_path) is None
