"""Milestone 5 tests: DB Reconciliation Dashboard, Streamlit AppTest RBAC/UI, and Deployment checks."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
from unittest.mock import patch
import zlib

import pytest
from streamlit.testing.v1 import AppTest

from src.auth import AuthManager
from src.db import Database
from src.error_handler import ErrorLogger
from src.logger import AuditLogger
from src.reconcile import get_reconciliation_dashboard_data
from src.staging import StagedVoucherInput, StagingService
from src.tally_client import TallyResponse


PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_PATH = PROJECT_ROOT / "app.py"


def _make_digital_pdf_bytes(text_lines: list[str]) -> bytes:
    """Create a minimal valid single-page PDF with selectable text."""
    escaped = []
    for line in text_lines:
        safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        escaped.append(f"({safe}) Tj T*")
    stream_text = "BT\n/F1 12 Tf\n50 750 Td\n14 TL\n" + "\n".join(escaped) + "\nET\n"
    compressed = zlib.compress(stream_text.encode("latin-1"))

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
            + compressed
            + b"\nendstream\nendobj\n"
        ),
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


class TestDashboardReconciliation:
    def test_get_reconciliation_dashboard_data_and_filters(self, tmp_path):
        audit_dir = tmp_path / "audit"
        db = Database(audit_dir / "tally_poster.db")
        try:
            logger = AuditLogger(audit_dir=audit_dir, db=db)
            err_logger = ErrorLogger(audit_dir=audit_dir, db=db)
            auth = AuthManager(db=db, audit_logger=logger)
            staging = StagingService(db=db, audit_logger=logger, error_logger=err_logger)

            admin = auth.bootstrap_admin("admin1", "AdminPass123!")
            prep1 = auth.create_user("prep1", "PrepPass123!", "preparer", actor=admin)
            app1 = auth.create_user("app1", "AppPass123!", "approver", actor=admin)

            staged = staging.stage_vouchers(
                [
                    StagedVoucherInput(
                        company="Alpha Co",
                        mode="CORE",
                        ref_no="A-001",
                        voucher_type="Payment",
                        voucher_date="2026-04-01",
                        amount=1500.0,
                        payload_json={
                            "ref_no": "A-001",
                            "date": "2026-04-01",
                            "voucher_type": "Payment",
                            "debit_ledger": "Rent",
                            "debit_group": "Indirect Expenses",
                            "credit_ledger": "Cash",
                            "credit_group": "Cash-in-Hand",
                            "amount": 1500.0,
                            "narration": "April rent",
                        },
                    ),
                    StagedVoucherInput(
                        company="Beta Co",
                        mode="CORE",
                        ref_no="B-001",
                        voucher_type="Receipt",
                        voucher_date="2026-04-02",
                        amount=2500.0,
                        payload_json={
                            "ref_no": "B-001",
                            "date": "2026-04-02",
                            "voucher_type": "Receipt",
                            "debit_ledger": "Cash",
                            "debit_group": "Cash-in-Hand",
                            "credit_ledger": "Sales",
                            "credit_group": "Sales Accounts",
                            "amount": 2500.0,
                            "narration": "Receipt",
                        },
                    ),
                ],
                actor=prep1,
            )

            staging.approve_voucher(staged[0].id, actor=app1, note="Approved A-001")

            class _FakeClient:
                def import_data(self, report_name, xml):
                    return TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)

            with (
                patch(
                    "src.staging.fetch_existing_ledgers",
                    return_value={"Rent": "Indirect Expenses", "Cash": "Cash-in-Hand"},
                ),
                patch(
                    "src.staging.fetch_existing_groups",
                    return_value={"Indirect Expenses", "Cash-in-Hand"},
                ),
            ):
                res = staging.post_approved_voucher(staged[0].id, actor=app1, client=_FakeClient())
                assert res["status"] == "POSTED"

            err_logger.record(
                "Connection refused on localhost:9000",
                source="POST_VOUCHER",
                company="Beta Co",
                ref_no="B-001",
                actor_username="app1",
            )

            full = get_reconciliation_dashboard_data(db)
            assert full.posted_count == 1
            assert full.posted_total == Decimal("1500.00")
            assert full.staged_counts["POSTED"] == 1
            assert full.staged_counts["STAGED"] == 1
            assert full.error_count == 1
            assert full.error_counts_by_category["TALLY_OFFLINE"] == 1
            assert set(full.companies) == {"Alpha Co", "Beta Co"}
            assert {"prep1", "app1"}.issubset(set(full.actors))
            assert "actor_username" in full.audit_df.columns
            assert "actor_role" in full.audit_df.columns

            # Company filter
            alpha = get_reconciliation_dashboard_data(db, company="Alpha Co")
            assert alpha.posted_count == 1
            assert alpha.posted_total == Decimal("1500.00")
            assert alpha.error_count == 0
            assert len(alpha.staged_df) == 1

            # Actor filter
            prep_only = get_reconciliation_dashboard_data(db, actor_username="prep1")
            assert prep_only.posted_count == 0
            assert len(prep_only.audit_df) == 2
            assert all(prep_only.audit_df["actor_username"] == "prep1")

            # Status filter
            staged_only = get_reconciliation_dashboard_data(db, status="STAGED")
            assert len(staged_only.staged_df) == 1
            assert staged_only.staged_df.iloc[0]["ref_no"] == "B-001"
            assert staged_only.posted_count == 0
        finally:
            db.close()


class TestStreamlitAppAndDeployment:
    def test_no_deprecated_use_container_width_and_deployment_port_9000_safe(self):
        app_text = APP_PATH.read_text(encoding="utf-8")
        assert "use_container_width" not in app_text

        req_text = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")
        for pkg in ("pandas", "openpyxl", "requests", "streamlit", "pypdf", "pytest", "pillow", "opencv-python-headless", "numpy", "psycopg"):
            assert pkg in req_text

        compose_text = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        assert "TALLY_TRUSTED_HOSTS=host.docker.internal" in compose_text or "TALLY_TRUSTED_HOSTS: ${TALLY_TRUSTED_HOSTS:-host.docker.internal}" in compose_text
        assert "host.docker.internal:host-gateway" in compose_text
        assert "9000:9000" not in compose_text

        nginx_text = (PROJECT_ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
        assert "proxy_pass http://127.0.0.1:8501" in nginx_text
        assert "127.0.0.1:9000" not in nginx_text

        assert (PROJECT_ROOT / "Dockerfile").exists()
        assert (PROJECT_ROOT / "deploy" / "tally-auto-poster.service").exists()
        assert (PROJECT_ROOT / "deploy" / "README.md").exists()

    def test_auth_gate_bootstrap_login_and_untrusted_url_guardrail(self, tmp_path, monkeypatch):
        audit_dir = tmp_path / "audit"
        db_path = audit_dir / "tally_poster.db"
        monkeypatch.setenv("TALLY_AUDIT_DIR", str(audit_dir))
        monkeypatch.setenv("TALLY_DB_PATH", str(db_path))
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.delenv("TALLY_ADMIN_USER", raising=False)
        monkeypatch.delenv("TALLY_ADMIN_PASSWORD", raising=False)

        with patch("src.tally_client.TallyClient.check_connection") as mock_conn:
            at = AppTest.from_file(str(APP_PATH), default_timeout=60).run()
            assert not at.exception
            # Unauthenticated user must see setup form and zero sidebar/Tally calls
            mock_conn.assert_not_called()
            assert len(at.sidebar.button) == 0
            assert len(at.text_input(key="setup_username").value) == 0

            # Submit bootstrap admin form
            at.text_input(key="setup_username").set_value("sysadmin")
            at.text_input(key="setup_display_name").set_value("System Admin")
            at.text_input(key="setup_password").set_value("StrongPass123!")
            at.text_input(key="setup_confirm_password").set_value("StrongPass123!")
            at.form_submit_button[0].click().run()
            assert not at.exception
            mock_conn.assert_not_called()

            # Now login form should appear; test invalid password first
            at.text_input(key="login_username").set_value("sysadmin")
            at.text_input(key="login_password").set_value("WrongPassword")
            at.form_submit_button[0].click().run()
            assert not at.exception
            assert len(at.error) >= 1
            mock_conn.assert_not_called()

            # Sign in with valid password
            mock_conn.return_value = {"reachable": False, "status_code": None, "message": "offline"}
            at.text_input(key="login_username").set_value("sysadmin")
            at.text_input(key="login_password").set_value("StrongPass123!")
            at.form_submit_button[0].click().run()
            assert not at.exception
            assert mock_conn.called

            # Enter untrusted public TallyPrime URL -> friendly error without crashing
            at.sidebar.text_input(key="tally_url_input").set_value("http://8.8.8.8:9000").run()
            assert not at.exception
            assert any("localhost" in err.value.casefold() for err in at.error)

    def test_end_to_end_rbac_admin_preparer_approver_and_dashboard(self, tmp_path, monkeypatch):
        audit_dir = tmp_path / "audit"
        audit_dir.mkdir(parents=True, exist_ok=True)
        db_path = audit_dir / "tally_poster.db"

        # Seed legacy files to test admin migration trigger
        (audit_dir / "posted.json").write_text(json.dumps(["LEG-001"]), encoding="utf-8")
        (audit_dir / "audit.jsonl").write_text(
            json.dumps(
                {
                    "timestamp": "2026-04-01T00:00:00+00:00",
                    "company": "Test Company",
                    "ref_no": "LEG-001",
                    "voucher_type": "Payment",
                    "status": "POSTED",
                    "amount": 500.0,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (audit_dir / "errors.jsonl").write_text("", encoding="utf-8")

        monkeypatch.setenv("TALLY_AUDIT_DIR", str(audit_dir))
        monkeypatch.setenv("TALLY_DB_PATH", str(db_path))
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("TALLY_ADMIN_USER", "admin1")
        monkeypatch.setenv("TALLY_ADMIN_PASSWORD", "AdminPass123!")

        fake_conn = {"reachable": True, "status_code": 200, "message": "TallyPrime Server is Running"}
        fake_ledgers = {
            "Office Rent": "Indirect Expenses",
            "Cash": "Cash-in-Hand",
            "HDFC Bank": "Bank Accounts",
            "Electricity": "Indirect Expenses",
            "Apex Traders": "Sundry Debtors",
            "Sales": "Sales Accounts",
            "Sales - Hardware": "Sales Accounts",
            "Sales - Software": "Sales Accounts",
            "Sales - Exempt": "Sales Accounts",
            "Tech Distributors": "Sundry Creditors",
            "Purchase - Hardware": "Purchase Accounts",
            "Local Clinic": "Sundry Debtors",
            "Output CGST": "Duties & Taxes",
            "Output SGST": "Duties & Taxes",
            "Output IGST": "Duties & Taxes",
            "Input CGST": "Duties & Taxes",
            "Input SGST": "Duties & Taxes",
            "Input IGST": "Duties & Taxes",
        }
        fake_groups = {
            "Indirect Expenses",
            "Cash-in-Hand",
            "Bank Accounts",
            "Sundry Debtors",
            "Sundry Creditors",
            "Sales Accounts",
            "Purchase Accounts",
            "Duties & Taxes",
        }

        with (
            patch("src.tally_client.TallyClient.check_connection", return_value=fake_conn),
            patch("src.masters.fetch_existing_ledgers", return_value=fake_ledgers),
            patch("src.masters.fetch_existing_groups", return_value=fake_groups),
            patch("src.staging.fetch_existing_ledgers", return_value=fake_ledgers),
            patch("src.staging.fetch_existing_groups", return_value=fake_groups),
            patch(
                "src.tally_client.TallyClient.import_data",
                return_value=TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1),
            ),
        ):
            # 1. Admin signs in (env bootstrap provisioned admin1 automatically)
            at = AppTest.from_file(str(APP_PATH), default_timeout=60).run()
            assert not at.exception
            at.text_input(key="login_username").set_value("admin1")
            at.text_input(key="login_password").set_value("AdminPass123!")
            at.form_submit_button[0].click().run()
            assert not at.exception

            # Create preparer and approver via Admin UI
            at.text_input(key="admin_create_username").set_value("prep1")
            at.text_input(key="admin_create_display").set_value("Prep User")
            at.selectbox(key="admin_create_role").select("preparer")
            at.text_input(key="admin_create_password").set_value("PrepPass123!")
            at.form("admin_create_user_form").form_submit_button[0].click().run()
            assert not at.exception

            at.text_input(key="admin_create_username").set_value("app1")
            at.text_input(key="admin_create_display").set_value("Approver User")
            at.selectbox(key="admin_create_role").select("approver")
            at.text_input(key="admin_create_password").set_value("AppPass123!")
            at.form("admin_create_user_form").form_submit_button[0].click().run()
            assert not at.exception

            # Trigger legacy migration
            at.button(key="admin_run_migration_btn").click().run()
            assert not at.exception
            assert any("Migration complete" in s.value for s in at.success)

            # Sign out admin
            at.sidebar.button(key="sign_out_btn").click().run()
            assert not at.exception

            # 2. Preparer signs in -> stages Core CSV, Item-GST + Credit/Debit Notes CSV, and Multi-PDF batch
            at.text_input(key="login_username").set_value("prep1")
            at.text_input(key="login_password").set_value("PrepPass123!")
            at.form_submit_button[0].click().run()
            assert not at.exception

            # Verify preparer has NO posting or user management controls
            assert not any(b.key == "post_selected_btn" for b in at.button)
            assert not any(b.key == "admin_update_role_btn" for b in at.button)

            core_csv = (
                b"ref_no,date,voucher_type,debit_ledger,debit_group,credit_ledger,credit_group,amount,narration\n"
                b"C-101,2026-04-01,Payment,Office Rent,Indirect Expenses,Cash,Cash-in-Hand,5000,Office rent\n"
            )
            at.file_uploader(key="uploader_core").upload("core.csv", core_csv).run()
            assert not at.exception
            at.button(key="stage_core_btn").click().run()
            assert not at.exception
            assert any("Staged 1 voucher" in s.value for s in at.success)

            # Switch to GST / Item-Level / Notes mode and upload sample item-level CSV
            at.segmented_control(key="preparer_mode").set_value("GST / Item-Level / Notes").run()
            assert not at.exception
            item_csv_bytes = (PROJECT_ROOT / "data" / "samples" / "gst_item_invoices.csv").read_bytes()
            at.file_uploader(key="uploader_gst").upload("gst_item_invoices.csv", item_csv_bytes).run()
            assert not at.exception
            at.button(key="stage_gst_btn").click().run()
            assert not at.exception
            assert any("Staged 5 voucher" in s.value for s in at.success)

            # Switch to Multi-PDF Batch Upload mode
            at.segmented_control(key="preparer_mode").set_value("Multi-PDF Batch Upload").run()
            assert not at.exception  # empty [] upload handled cleanly

            good_pdf = _make_digital_pdf_bytes(
                [
                    "TAX INVOICE",
                    "Invoice No: PDF-901",
                    "Invoice Date: 2026-04-01",
                    "BILL TO / BUYER",
                    "Apex Traders",
                    "Taxable Value: 10000.00",
                    "CGST @ 9%: 900.00",
                    "SGST @ 9%: 900.00",
                    "Grand Total: 11800.00",
                ]
            )
            bad_pdf = b"not a valid pdf"
            uploader_pdf = at.file_uploader(key="uploader_pdf_batch")
            uploader_pdf.upload("good_inv.pdf", good_pdf)
            uploader_pdf.upload("broken.pdf", bad_pdf)
            uploader_pdf.run()
            assert not at.exception
            # One failed and one extracted cleanly without aborting batch
            assert at.metric[0].value == "2"
            assert at.metric[1].value == "1"
            assert at.metric[2].value == "1"
            at.button(key="stage_pdf_batch_btn").click().run()
            assert not at.exception

            # Sign out preparer
            at.sidebar.button(key="sign_out_btn").click().run()
            assert not at.exception

            # 3. Approver signs in -> reviews, rejects one, approves and posts another
            at.text_input(key="login_username").set_value("app1")
            at.text_input(key="login_password").set_value("AppPass123!")
            at.form_submit_button[0].click().run()
            assert not at.exception

            # Approver must have no file uploaders or user management buttons
            assert len(at.file_uploader) == 0
            assert not any(b.key == "admin_update_role_btn" for b in at.button)

            # First item is C-101 -> Approve and Post it
            at.text_input(key="approver_review_note").set_value("Verified rent receipt")
            at.button(key="approve_selected_btn").click().run()
            assert not at.exception

            # Select the approved item and post to TallyPrime
            at.segmented_control(key="approver_status_filter").set_value("APPROVED").run()
            assert not at.exception
            at.button(key="post_selected_btn").click().run()
            assert not at.exception

            # Reject one remaining STAGED item with a note
            at.segmented_control(key="approver_status_filter").set_value("STAGED").run()
            assert not at.exception
            at.text_input(key="approver_review_note").set_value("Needs manager sign-off")
            at.button(key="reject_selected_btn").click().run()
            assert not at.exception

            # 4. Reconciliation Dashboard check
            at.segmented_control(key="workspace_view_approver").set_value("Reconciliation Dashboard").run()
            assert not at.exception
            # Posted count includes LEG-001 (500) + C-101 (5000) = 2 posted
            assert at.metric[0].value == "2"
            assert "5,500.00" in at.metric[1].value
            assert len(at.download_button) >= 2
