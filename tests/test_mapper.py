"""Unit tests for Phase 6 rules-first ledger suggestion engine."""

from src.mapper import LedgerRule, LedgerSuggestion, load_rules_csv, suggest_batch, suggest_ledger


class TestLedgerMapper:
    def test_loads_sample_rules_and_matches_high_confidence(self):
        rules = load_rules_csv("data/rules/ledger_rules.csv")
        assert len(rules) >= 5

        sug = suggest_ledger("April Office Rent paid via NEFT", rules)
        assert sug.debit_ledger == "Office Rent"
        assert sug.credit_ledger == "HDFC Bank"
        assert sug.voucher_type == "Payment"
        assert sug.confidence == "HIGH"
        assert sug.needs_review is False
        assert sug.source == "RULE:office rent"

    def test_low_confidence_rule_requires_human_review(self):
        rules = load_rules_csv("data/rules/ledger_rules.csv")
        sug = suggest_ledger("Purchased stationery items", rules)
        assert sug.debit_ledger == "Printing & Stationery"
        assert sug.confidence == "LOW"
        assert sug.needs_review is True

    def test_unmatched_narration_flagged_for_review(self):
        rules = load_rules_csv("data/rules/ledger_rules.csv")
        sug = suggest_ledger("NEFT transfer to unknown entity XYZ", rules)
        assert sug.confidence == "NONE"
        assert sug.needs_review is True
        assert sug.source == "UNMATCHED"
        assert sug.debit_ledger == ""

    def test_ai_fallback_is_always_forced_to_human_review(self):
        def fake_ai(_text: str) -> LedgerSuggestion:
            return LedgerSuggestion(
                narration=_text,
                voucher_type="Payment",
                debit_ledger="Software Subscriptions",
                debit_group="Indirect Expenses",
                credit_ledger="HDFC Bank",
                credit_group="Bank Accounts",
                confidence="HIGH",  # Even if AI claims HIGH, mapper forces LOW + review
                needs_review=False,
                source="AI",
            )

        sug = suggest_ledger("Annual SaaS renewal", [], fallback_suggester=fake_ai)
        assert sug.debit_ledger == "Software Subscriptions"
        assert sug.confidence == "LOW"
        assert sug.needs_review is True
        assert sug.source == "AI_FALLBACK"

    def test_priority_orders_more_specific_rule_first(self):
        rules = [
            LedgerRule("rent", "Payment", "General Rent", "Indirect Expenses", "Cash", "Cash-in-Hand", "LOW", 50),
            LedgerRule("office rent", "Payment", "Office Rent", "Indirect Expenses", "HDFC Bank", "Bank Accounts", "HIGH", 10),
        ]
        # Sort just like load_rules_csv does
        rules.sort(key=lambda r: (r.priority, -len(r.keyword)))
        results = suggest_batch(["Office rent April", "Warehouse rent"], rules)
        assert results[0].debit_ledger == "Office Rent"
        assert results[1].debit_ledger == "General Rent"

    def test_direction_prevents_payment_rule_matching_deposit(self):
        rules = load_rules_csv("data/rules/ledger_rules.csv")
        dep = suggest_ledger("SALARY REVERSAL", rules, direction="DEPOSIT")
        assert dep.needs_review is True
        assert dep.source == "UNMATCHED"

        wd = suggest_ledger("SALARY APRIL", rules, direction="WITHDRAWAL")
        assert wd.needs_review is False
        assert wd.debit_ledger == "Salaries & Wages"

        explicit = [
            LedgerRule("cash", "Contra", "Cash", "Cash-in-Hand", "HDFC Bank", "Bank Accounts", "HIGH", 10, direction="WITHDRAWAL"),
        ]
        assert suggest_ledger("cash deposit", explicit, direction="DEPOSIT").source == "UNMATCHED"
        assert suggest_ledger("cash withdrawn", explicit, direction="WITHDRAWAL").source == "RULE:cash"
