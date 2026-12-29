"""Phase 7 negative tests (bad data, special chars, offline Tally) and reconciliation."""

from decimal import Decimal
from unittest.mock import MagicMock, patch
import xml.etree.ElementTree as ET

from src.cli import run_pipeline
from src.logger import AuditLogger
from src.reconcile import reconcile_file_with_audit
from src.tally_client import TallyResponse
from src.validator import RowValidationResult
from src.voucher_builder import build_core_voucher_from_row


class TestNegativeScenarios:
    def test_bad_data_file_aborts_without_posting(self, tmp_path):
        bad_csv = tmp_path / "bad.csv"
        bad_csv.write_text(
            "ref_no,date,voucher_type,debit_ledger,debit_group,credit_ledger,credit_group,amount,narration\n"
            "B001,2026-04-01,Payment,Office Rent,Indirect Expenses,Cash,Cash-in-Hand,-500,Negative\n"
            "B002,bad-date,Payment,Cash,Cash-in-Hand,Cash,Cash-in-Hand,0,Zero and same\n"
            "B001,2026-04-01,Payment,Office Rent,Indirect Expenses,Cash,Cash-in-Hand,100,\n",
            encoding="utf-8",
        )
        mock_client = MagicMock()
        code, summary = run_pipeline(bad_csv, audit_dir=tmp_path / "audit", client=mock_client)
        assert code == 2
        assert summary.total_invalid == 3
        assert summary.posted == 0
        mock_client.import_data.assert_not_called()

    def test_tally_offline_aborts_safely_before_archiving_or_posting(self, tmp_path):
        csv_file = tmp_path / "ok.csv"
        csv_file.write_text(
            "ref_no,date,voucher_type,debit_ledger,debit_group,credit_ledger,credit_group,amount,narration\n"
            "T001,2026-04-01,Payment,Office Rent,Indirect Expenses,Cash,Cash-in-Hand,15000,Rent\n",
            encoding="utf-8",
        )
        mock_client = MagicMock()
        mock_client.check_connection.return_value = {"reachable": False, "status_code": None, "message": "refused"}

        code, summary = run_pipeline(csv_file, audit_dir=tmp_path / "audit", client=mock_client)
        assert code == 3
        assert summary.posted == 0
        mock_client.import_data.assert_not_called()

    def test_master_conflict_blocks_voucher_posting(self, tmp_path):
        csv_file = tmp_path / "conflict.csv"
        csv_file.write_text(
            "ref_no,date,voucher_type,debit_ledger,debit_group,credit_ledger,credit_group,amount,narration\n"
            "T001,2026-04-01,Payment,office  rent,Indirect Expenses,Cash,Cash-in-Hand,15000,Rent\n",
            encoding="utf-8",
        )
        mock_client = MagicMock()
        mock_client.check_connection.return_value = {"reachable": True, "status_code": 200, "message": "OK"}

        with (
            patch("src.cli.fetch_existing_ledgers", return_value={"Office Rent": "Indirect Expenses", "Cash": "Cash-in-Hand"}),
            patch("src.cli.fetch_existing_groups", return_value={"Indirect Expenses", "Cash-in-Hand"}),
        ):
            code, summary = run_pipeline(csv_file, audit_dir=tmp_path / "audit", client=mock_client)

        assert code == 4
        assert summary.posted == 0
        mock_client.import_data.assert_not_called()

    def test_special_xml_characters_round_trip_safely(self):
        row = RowValidationResult(
            row_index=1,
            ref_no="T&1<2>",
            data={
                "ref_no": "T&1<2>",
                "date": "2026-04-01",
                "voucher_type": "Payment",
                "debit_ledger": 'R&D "Lab" <North>',
                "debit_group": "Indirect Expenses",
                "credit_ledger": "Cash & Bank",
                "credit_group": "Cash-in-Hand",
                "amount": 1234.56,
                "narration": 'Bill #42 & "Notes" <ok>',
            },
        )
        xml = build_core_voucher_from_row(row)
        root = ET.fromstring(xml)
        assert root.findtext("REFERENCE") == "T&1<2>"
        assert root.findtext("NARRATION") == 'Bill #42 & "Notes" <ok>'
        entries = root.findall("ALLLEDGERENTRIES.LIST")
        assert entries[0].findtext("LEDGERNAME") == 'R&D "Lab" <North>'
        assert entries[1].findtext("LEDGERNAME") == "Cash & Bank"


class TestReconciliation:
    def test_reconcile_detects_missing_and_matched_totals(self, tmp_path):
        csv_file = tmp_path / "batch.csv"
        csv_file.write_text(
            "ref_no,date,voucher_type,debit_ledger,debit_group,credit_ledger,credit_group,amount,narration\n"
            "R001,2026-04-01,Payment,Office Rent,Indirect Expenses,Cash,Cash-in-Hand,10000,Rent\n"
            "R002,2026-04-02,Payment,Electricity,Indirect Expenses,Cash,Cash-in-Hand,2500,Power\n",
            encoding="utf-8",
        )
        audit_dir = tmp_path / "audit"
        logger = AuditLogger(audit_dir=audit_dir)

        logger.record(
            ref_no="R001",
            voucher_type="Payment",
            status="POSTED",
            company="Test Co",
            response=TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1),
        )
        partial = reconcile_file_with_audit(csv_file, audit_dir)
        assert partial.is_matched is False
        assert partial.missing_refs == ["R002"]
        assert partial.input_total == Decimal("12500.00")
        assert partial.posted_total == Decimal("10000.00")

        logger.record(
            ref_no="R002",
            voucher_type="Payment",
            status="POSTED",
            company="Test Co",
            response=TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1),
        )
        full = reconcile_file_with_audit(csv_file, audit_dir)
        assert full.is_matched is True
        assert full.missing_refs == []
        assert full.posted_total == Decimal("12500.00")
