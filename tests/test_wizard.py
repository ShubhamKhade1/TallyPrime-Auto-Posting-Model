"""Unit tests for the 7-step guided wizard gating rules."""

from src.wizard import WIZARD_STEPS, evaluate_step_gate, format_step_bar


class TestWizardGates:
    def test_step_names_and_order(self):
        assert WIZARD_STEPS == (
            "Connect",
            "Choose type",
            "Upload",
            "Fix errors",
            "Check ledgers",
            "Approve",
            "Result",
        )

    def test_connect_step_requires_tally_and_company(self):
        g1 = evaluate_step_gate(0, tally_reachable=False, company_open=False)
        assert not g1.can_next and "port 9000" in g1.reason.casefold()

        g2 = evaluate_step_gate(0, tally_reachable=True, company_open=False)
        assert not g2.can_next and "company" in g2.reason.casefold()

        g3 = evaluate_step_gate(0, tally_reachable=True, company_open=True)
        assert g3.can_next

    def test_choose_type_and_upload_gates(self):
        assert not evaluate_step_gate(1, voucher_mode="").can_next
        assert evaluate_step_gate(1, voucher_mode="Core 2-Line").can_next

        assert not evaluate_step_gate(2, has_upload=False).can_next
        assert not evaluate_step_gate(2, has_upload=True, row_count=0).can_next
        assert evaluate_step_gate(2, has_upload=True, row_count=3).can_next

    def test_fix_errors_ledger_check_and_approve_gates(self):
        err_gate = evaluate_step_gate(3, error_count=2)
        assert not err_gate.can_next and "2 error(s)" in err_gate.reason
        assert evaluate_step_gate(3, error_count=0).can_next

        assert not evaluate_step_gate(4, ledgers_checked=False).can_next
        led_gate = evaluate_step_gate(4, ledgers_checked=True, ledgers_ok=False, ledger_issue_count=1)
        assert not led_gate.can_next and "1 ledger issue" in led_gate.reason
        assert evaluate_step_gate(4, ledgers_checked=True, ledgers_ok=True).can_next

        assert not evaluate_step_gate(5, approved=False).can_next
        assert evaluate_step_gate(5, approved=True).can_next

    def test_step_bar_highlights_current_step(self):
        bar = format_step_bar(2)
        assert "✅ 1. Connect" in bar
        assert "✅ 2. Choose type" in bar
        assert "**▶ 3. Upload**" in bar
        assert "7. Result" in bar
