"""Unit tests for Phase 3 AuditLogger and CLI pipeline."""

from unittest.mock import MagicMock, patch

from src.cli import run_pipeline
from src.logger import AuditLogger
from src.tally_client import TallyResponse


class TestAuditLogger:
    def test_records_events_and_persists_posted_refs(self, tmp_path):
        logger = AuditLogger(audit_dir=tmp_path)
        assert not logger.is_posted("T001")

        ok_resp = TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)
        logger.record(
            ref_no="T001",
            voucher_type="Payment",
            status="POSTED",
            company="Test Co",
            payload_xml="<VOUCHER/>",
            response=ok_resp,
        )
        assert logger.is_posted("T001")

        # Reload from disk to verify persistence across runs
        reloaded = AuditLogger(audit_dir=tmp_path)
        assert reloaded.is_posted("T001")
        events = reloaded.read_events()
        assert len(events) == 1
        assert events[0]["status"] == "POSTED"
        assert events[0]["created"] == 1
        assert len(events[0]["payload_sha256"]) == 64

    def test_failed_status_does_not_mark_ref_as_posted(self, tmp_path):
        logger = AuditLogger(audit_dir=tmp_path)
        fail_resp = TallyResponse(raw_xml="<ERRORS>1</ERRORS>", errors=1)
        logger.record(
            ref_no="T002",
            voucher_type="Receipt",
            status="FAILED",
            company="Test Co",
            response=fail_resp,
        )
        assert not logger.is_posted("T002")

    def test_archive_input_file_creates_timestamped_copy(self, tmp_path):
        src = tmp_path / "sample.csv"
        src.write_text("a,b\n1,2\n", encoding="utf-8")
        logger = AuditLogger(audit_dir=tmp_path / "audit")
        dest = logger.archive_input_file(src)
        assert dest.exists()
        assert dest.name.endswith("_sample.csv")
        assert dest.read_text(encoding="utf-8") == "a,b\n1,2\n"


class TestCliPipeline:
    def test_dry_run_on_sample_csv(self, tmp_path):
        code, summary = run_pipeline(
            "data/samples/transactions.csv",
            audit_dir=tmp_path / "audit",
            dry_run=True,
        )
        assert code == 0
        assert summary.total_valid == 5
        assert summary.dry_run == 5
        assert summary.posted == 0

    def test_live_pipeline_with_mock_client_is_idempotent(self, tmp_path):
        csv_file = tmp_path / "tx.csv"
        csv_file.write_text(
            "ref_no,date,voucher_type,debit_ledger,debit_group,credit_ledger,credit_group,amount,narration\n"
            "T001,2026-04-01,Payment,Office Rent,Indirect Expenses,Cash,Cash-in-Hand,15000,Rent\n",
            encoding="utf-8",
        )
        mock_client = MagicMock()
        mock_client.check_connection.return_value = {"reachable": True, "status_code": 200, "message": "OK"}
        mock_client.create_ledger.return_value = TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)
        mock_client.import_data.return_value = TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)

        with (
            patch("src.cli.fetch_existing_ledgers", return_value={"Cash": "Cash-in-Hand"}),
            patch("src.cli.fetch_existing_groups", return_value={"Cash-in-Hand", "Indirect Expenses"}),
        ):
            code1, sum1 = run_pipeline(csv_file, audit_dir=tmp_path / "audit", client=mock_client)
            code2, sum2 = run_pipeline(csv_file, audit_dir=tmp_path / "audit", client=mock_client)

        assert code1 == 0
        assert sum1.ledgers_created == 1
        assert sum1.posted == 1
        assert mock_client.import_data.call_count == 1

        # Second run must skip T001 and NOT call import_data again
        assert code2 == 0
        assert sum2.skipped == 1
        assert sum2.posted == 0
        assert mock_client.import_data.call_count == 1

    def test_posted_log_is_scoped_by_company_plus_ref_no(self, tmp_path):
        audit_dir = tmp_path / "audit"
        logger = AuditLogger(audit_dir=audit_dir)
        ok_resp = TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)

        logger.record(
            ref_no="T001",
            voucher_type="Payment",
            status="POSTED",
            company="Test Company",
            payload_xml="<VOUCHER/>",
            response=ok_resp,
        )

        assert logger.is_posted("T001", company="Test Company") is True
        assert logger.is_posted("T001", company="Live Company") is False

        csv_file = tmp_path / "tx.csv"
        csv_file.write_text(
            "ref_no,date,voucher_type,debit_ledger,debit_group,credit_ledger,credit_group,amount,narration\n"
            "T001,2026-04-01,Payment,Office Rent,Indirect Expenses,Cash,Cash-in-Hand,15000,Rent\n",
            encoding="utf-8",
        )
        mock_client = MagicMock()
        mock_client.check_connection.return_value = {"reachable": True, "status_code": 200, "message": "OK"}
        mock_client.create_ledger.return_value = ok_resp
        mock_client.import_data.return_value = ok_resp

        with (
            patch("src.cli.fetch_existing_ledgers", return_value={"Cash": "Cash-in-Hand", "Office Rent": "Indirect Expenses"}),
            patch("src.cli.fetch_existing_groups", return_value={"Cash-in-Hand", "Indirect Expenses"}),
        ):
            code_live, sum_live = run_pipeline(
                csv_file, company="Live Company", audit_dir=audit_dir, client=mock_client
            )
            code_test, sum_test = run_pipeline(
                csv_file, company="Test Company", audit_dir=audit_dir, client=mock_client
            )

        assert code_live == 0 and sum_live.posted == 1 and sum_live.skipped == 0
        assert code_test == 0 and sum_test.posted == 0 and sum_test.skipped == 1
