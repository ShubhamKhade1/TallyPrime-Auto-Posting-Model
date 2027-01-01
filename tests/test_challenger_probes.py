"""Gate 2 Challenger regression probes capturing reproducible bugs found during adversarial testing."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
from unittest.mock import patch

import pytest

from src.auth import AuthManager, verify_password
from src.db import Database
from src.error_handler import ErrorLogger
from src.logger import AuditLogger
from src.staging import StagedVoucherInput, StagingService
from src.tally_client import TallyResponse, validate_tally_url


class TestChallengerProbes:
    @pytest.mark.parametrize(
        "bypass_url",
        [
            "http://[2002:0808:0808::1]:9000",  # 6to4 encapsulating public 8.8.8.8
            "http://[2001:0000:4136:e378:8000:63bf:3fff:fdd2]:9000",  # Teredo transition IPv6
            "http://user@evil.com@localhost:9000",  # Ambiguous userinfo '@' parser differential
        ],
    )
    def test_tally_url_guardrail_rejects_transition_ipv6_and_userinfo_bypasses(self, bypass_url):
        with pytest.raises(ValueError, match="Untrusted TallyPrime URL"):
            validate_tally_url(bypass_url)

    def test_verify_password_returns_false_on_oversized_scrypt_n(self):
        assert verify_password("Password123!", "scrypt$1073741824$8$1$AAAA$AAAA") is False

    def test_concurrent_staging_rejects_duplicate_active_ref_no(self, tmp_path):
        audit_dir = tmp_path / "audit"
        base_logger = AuditLogger(audit_dir=audit_dir)
        auth = AuthManager(base_logger.db, audit_logger=base_logger)
        admin = auth.bootstrap_admin("admin1", "AdminPass#1")
        prep = auth.create_user("prep1", "PrepPass#1", "preparer", actor=admin)
        base_logger.db.close()

        def _worker(_: int) -> str:
            db = Database(audit_dir / "tally_poster.db")
            al = AuditLogger(audit_dir=audit_dir, db=db, auto_migrate=False)
            el = ErrorLogger(audit_dir=audit_dir, db=db, auto_migrate=False)
            st = StagingService(db, al, error_logger=el)
            try:
                st.stage_vouchers(
                    [
                        StagedVoucherInput(
                            company="Acme Co",
                            mode="CORE",
                            ref_no="RACE-001",
                            voucher_type="Payment",
                            voucher_date="2026-04-01",
                            amount=100.0,
                            payload_json={
                                "ref_no": "RACE-001",
                                "date": "2026-04-01",
                                "voucher_type": "Payment",
                                "debit_ledger": "Rent",
                                "debit_group": "Indirect Expenses",
                                "credit_ledger": "Cash",
                                "credit_group": "Cash-in-Hand",
                                "amount": 100.0,
                                "narration": "race",
                            },
                        )
                    ],
                    actor=prep,
                )
                return "STAGED"
            except ValueError:
                return "REJECTED"
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_worker, range(4)))

        check_db = Database(audit_dir / "tally_poster.db")
        try:
            active_rows = check_db.fetchall(
                "SELECT id FROM staged_vouchers WHERE company = 'Acme Co' AND ref_no = 'RACE-001' "
                "AND status IN ('STAGED', 'APPROVED')"
            )
            assert len(active_rows) == 1, f"Expected 1 active staged row, got {len(active_rows)} ({results})"
        finally:
            check_db.close()

    def test_concurrent_post_approved_voucher_never_double_posts(self, tmp_path):
        audit_dir = tmp_path / "audit"
        al = AuditLogger(audit_dir=audit_dir)
        el = ErrorLogger(audit_dir=audit_dir, db=al.db)
        auth = AuthManager(al.db, audit_logger=al)
        st = StagingService(al.db, al, error_logger=el)
        admin = auth.bootstrap_admin("admin1", "AdminPass#1")
        prep = auth.create_user("prep1", "PrepPass#1", "preparer", actor=admin)
        appr = auth.create_user("appr1", "AppPass#1", "approver", actor=admin)

        staged = st.stage_vouchers(
            [
                StagedVoucherInput(
                    company="Acme Co",
                    mode="CORE",
                    ref_no="POST-RACE-1",
                    voucher_type="Payment",
                    voucher_date="2026-04-01",
                    amount=100.0,
                    payload_json={
                        "ref_no": "POST-RACE-1",
                        "date": "2026-04-01",
                        "voucher_type": "Payment",
                        "debit_ledger": "Rent",
                        "debit_group": "Indirect Expenses",
                        "credit_ledger": "Cash",
                        "credit_group": "Cash-in-Hand",
                        "amount": 100.0,
                        "narration": "race",
                    },
                    payload_xml="<VOUCHER VCHTYPE='Payment' ACTION='Create'/>",
                )
            ],
            actor=prep,
        )[0]
        st.approve_voucher(staged.id, actor=appr)
        al.db.close()

        import_calls = [0]
        lock = threading.Lock()

        class _SlowClient:
            def import_data(self, report_name: str, xml: str) -> TallyResponse:
                time.sleep(0.15)
                with lock:
                    import_calls[0] += 1
                return TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)

        def _post_worker(_: int) -> str:
            db2 = Database(audit_dir / "tally_poster.db")
            al2 = AuditLogger(audit_dir=audit_dir, db=db2, auto_migrate=False)
            el2 = ErrorLogger(audit_dir=audit_dir, db=db2, auto_migrate=False)
            st2 = StagingService(db2, al2, error_logger=el2)
            try:
                res = st2.post_approved_voucher(staged.id, actor=appr, client=_SlowClient())
                return str(res["status"])
            except ValueError:
                return "REJECTED"
            finally:
                db2.close()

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
            with ThreadPoolExecutor(max_workers=2) as pool:
                statuses = list(pool.map(_post_worker, range(2)))

        assert import_calls[0] == 1, f"Voucher was posted {import_calls[0]} times concurrently ({statuses})"

    def test_corrupt_audit_jsonl_line_does_not_crash_logger_startup(self, tmp_path):
        audit_dir = tmp_path / "audit"
        audit_dir.mkdir(parents=True)
        valid_line = json.dumps(
            {
                "timestamp": "2026-04-01T00:00:00+00:00",
                "company": "Acme Co",
                "ref_no": "A-001",
                "voucher_type": "Payment",
                "status": "POSTED",
            }
        )
        (audit_dir / "audit.jsonl").write_text(f"\n{valid_line}\n{{corrupt-json\n", encoding="utf-8")
        (audit_dir / "posted.json").write_text(json.dumps(["A-001"]), encoding="utf-8")
        (audit_dir / "errors.jsonl").write_text("\n{corrupt-err\n", encoding="utf-8")

        logger = AuditLogger(audit_dir=audit_dir)
        try:
            assert logger.is_posted("A-001", company="Acme Co")
            assert len(logger.read_events()) == 1
        finally:
            logger.db.close()
