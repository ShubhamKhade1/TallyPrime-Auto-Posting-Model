"""Unit tests for Phase 2 existing-master sync and near-duplicate detection."""

from unittest.mock import MagicMock

import pytest

from src.masters import (
    build_master_sync_plan,
    create_missing_ledgers,
    parse_groups_xml,
    parse_ledgers_xml,
    resolve_group_name,
)
from src.tally_client import TallyResponse
from src.validator import RowValidationResult


def _row(idx, dr, dr_grp, cr, cr_grp):
    return RowValidationResult(
        row_index=idx,
        ref_no=f"T{idx:03d}",
        data={
            "debit_ledger": dr,
            "debit_group": dr_grp,
            "credit_ledger": cr,
            "credit_group": cr_grp,
        },
    )


class TestMasterParsers:
    def test_parse_ledgers_xml(self):
        xml = """
        <ENVELOPE><BODY><DATA><COLLECTION>
          <LEDGER NAME="Cash"><NAME>Cash</NAME><PARENT>Cash-in-Hand</PARENT></LEDGER>
          <LEDGER NAME="Office Rent"><PARENT>Indirect Expenses</PARENT></LEDGER>
        </COLLECTION></DATA></BODY></ENVELOPE>
        """
        ledgers = parse_ledgers_xml(xml)
        assert ledgers == {"Cash": "Cash-in-Hand", "Office Rent": "Indirect Expenses"}

    def test_parse_groups_xml(self):
        xml = """
        <ENVELOPE><BODY><DATA><COLLECTION>
          <GROUP NAME="Cash-in-Hand"><PARENT>Current Assets</PARENT></GROUP>
          <GROUP NAME="Indirect Expenses"><PARENT>Primary</PARENT></GROUP>
        </COLLECTION></DATA></BODY></ENVELOPE>
        """
        groups = parse_groups_xml(xml)
        assert groups == {"Cash-in-Hand", "Indirect Expenses"}

    def test_invalid_xml_raises(self):
        with pytest.raises(ValueError, match="Failed to parse"):
            parse_ledgers_xml("<BROKEN")

    def test_sanitizes_tally_illegal_char_refs(self):
        xml = """
        <ENVELOPE><BODY><DATA><COLLECTION>
          <LEDGER NAME="Profit &amp; Loss A/c">
            <NAME>Profit &amp; Loss A/c</NAME>
            <PARENT>&#4; Primary</PARENT>
          </LEDGER>
          <LEDGER NAME="Cash">
            <PARENT>&#x04; Cash-in-Hand</PARENT>
          </LEDGER>
        </COLLECTION></DATA></BODY></ENVELOPE>
        """
        ledgers = parse_ledgers_xml(xml)
        assert ledgers == {
            "Profit & Loss A/c": "Primary",
            "Cash": "Cash-in-Hand",
        }


class TestMasterSyncPlan:
    def test_skips_existing_and_creates_missing(self):
        rows = [_row(1, "Electricity", "Indirect Expenses", "Cash", "Cash-in-Hand")]
        existing_ledgers = {"Cash": "Cash-in-Hand"}
        existing_groups = {"Cash-in-Hand", "Indirect Expenses"}

        plan = build_master_sync_plan(rows, existing_ledgers, existing_groups)
        assert not plan.has_conflicts
        assert [i.name for i in plan.existing] == ["Cash"]
        assert [i.name for i in plan.to_create] == ["Electricity"]

    def test_flags_near_duplicate(self):
        rows = [_row(1, "office  rent", "Indirect Expenses", "Cash", "Cash-in-Hand")]
        existing_ledgers = {"Cash": "Cash-in-Hand", "Office Rent": "Indirect Expenses"}
        existing_groups = {"Cash-in-Hand", "Indirect Expenses"}

        plan = build_master_sync_plan(rows, existing_ledgers, existing_groups)
        assert plan.has_conflicts
        assert plan.conflicts[0].status == "NEAR_DUPLICATE"
        assert plan.conflicts[0].matched_existing == "Office Rent"
        assert plan.to_create == []

    def test_flags_invalid_group(self):
        rows = [_row(1, "Internet", "Misc Expense", "Cash", "Cash-in-Hand")]
        existing_ledgers = {"Cash": "Cash-in-Hand"}
        existing_groups = {"Cash-in-Hand", "Indirect Expenses"}

        plan = build_master_sync_plan(rows, existing_ledgers, existing_groups)
        assert plan.has_conflicts
        assert plan.conflicts[0].status == "INVALID_GROUP"
        assert plan.to_create == []

    def test_flags_group_conflict_within_input(self):
        rows = [
            _row(1, "Travel", "Indirect Expenses", "Cash", "Cash-in-Hand"),
            _row(2, "Travel", "Direct Expenses", "Cash", "Cash-in-Hand"),
        ]
        existing_ledgers = {"Cash": "Cash-in-Hand"}
        existing_groups = {"Cash-in-Hand", "Indirect Expenses", "Direct Expenses"}

        plan = build_master_sync_plan(rows, existing_ledgers, existing_groups)
        assert plan.has_conflicts
        assert plan.conflicts[0].status == "GROUP_CONFLICT"

    def test_create_missing_ledgers_refuses_when_conflicts_exist(self):
        rows = [_row(1, "Internet", "Wrong Group", "Cash", "Cash-in-Hand")]
        plan = build_master_sync_plan(rows, {"Cash": "Cash-in-Hand"}, {"Cash-in-Hand"})
        client = MagicMock()
        with pytest.raises(ValueError, match="Resolve master conflicts"):
            create_missing_ledgers(client, plan)
        client.create_ledger.assert_not_called()

    def test_create_missing_ledgers_calls_client_only_for_missing(self):
        rows = [_row(1, "Electricity", "Indirect Expenses", "Cash", "Cash-in-Hand")]
        plan = build_master_sync_plan(
            rows,
            {"Cash": "Cash-in-Hand"},
            {"Cash-in-Hand", "Indirect Expenses"},
        )
        client = MagicMock()
        client.create_ledger.return_value = TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)

        results = create_missing_ledgers(client, plan)
        client.create_ledger.assert_called_once_with("Electricity", "Indirect Expenses")
        assert len(results) == 1
        assert results[0][1].posted is True


class TestResolveGroupName:
    def test_normalizes_common_singular_and_typo_aliases(self):
        groups = {"Sundry Creditors", "Sundry Debtors", "Current Liabilities", "Loans (Liability)", "Capital Account"}
        assert resolve_group_name("Sundry Creditor", groups) == ("Sundry Creditors", True)
        assert resolve_group_name("Sundry Debtor", groups) == ("Sundry Debtors", True)
        assert resolve_group_name("Current Liability", groups) == ("Current Liabilities", True)
        assert resolve_group_name("Loan Liability", groups) == ("Loans (Liability)", True)
        assert resolve_group_name("Current Capital", groups) == ("Capital Account", True)
        assert resolve_group_name("Salary Payable", groups) == ("Current Liabilities", True)

    def test_preserves_custom_group_when_it_exists_in_tally(self):
        groups = {"Current Liabilities", "Salary Payable"}
        assert resolve_group_name("Salary Payable", groups) == ("Salary Payable", False)
