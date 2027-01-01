"""Unit and integration tests for M2: Auth, RBAC, Staged Workflow & CLI actor attribution."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from src.auth import (
    ROLE_PERMISSIONS,
    VALID_ROLES,
    AuthError,
    AuthManager,
    AuthorizationError,
    User,
    hash_password,
    require_permission,
    verify_password,
)
from src.cli import main as cli_main
from src.cli import run_pipeline
from src.db import Database
from src.error_handler import ErrorLogger
from src.logger import AuditLogger
from src.staging import StagedVoucherInput, StagingService
from src.tally_client import TallyResponse


def _make_services(tmp_path):
    audit_logger = AuditLogger(audit_dir=tmp_path)
    error_logger = ErrorLogger(audit_dir=tmp_path, db=audit_logger.db)
    auth = AuthManager(audit_logger.db, audit_logger=audit_logger)
    staging = StagingService(audit_logger.db, audit_logger, error_logger=error_logger)
    return audit_logger, error_logger, auth, staging


def _read_jsonl(path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class TestScryptHashing:
    def test_hash_and_verify_salted_scrypt(self):
        h1 = hash_password("SecretPass#123")
        h2 = hash_password("SecretPass#123")
        assert h1.startswith("scrypt$16384$8$1$")
        assert h1 != h2  # unique random salt per hash
        assert verify_password("SecretPass#123", h1) is True
        assert verify_password("SecretPass#123", h2) is True
        assert verify_password("WrongPass#123", h1) is False
        assert verify_password("", h1) is False
        assert verify_password("SecretPass#123", "") is False
        assert verify_password("SecretPass#123", "not-a-valid-hash") is False
        assert verify_password("SecretPass#123", "scrypt$bad$8$1$aa$bb") is False

    def test_hash_password_validates_length(self):
        with pytest.raises(AuthError):
            hash_password("")
        with pytest.raises(AuthError):
            hash_password("short")

    @pytest.mark.parametrize(
        "malformed_hash",
        [
            "scrypt$1073741824$8$1$AAAA$AAAA",  # oversized N (> 2**20)
            "scrypt$16385$8$1$AAAA$AAAA",  # non-power-of-two N
            "scrypt$16384$65$1$AAAA$AAAA",  # r > 64
            "scrypt$16384$8$17$AAAA$AAAA",  # p > 16
            "scrypt$999999999999999999999999999$8$1$AAAA$AAAA",  # huge integer
        ],
    )
    def test_verify_password_safely_rejects_oversized_or_out_of_bounds_params(self, malformed_hash):
        assert verify_password("Password123!", malformed_hash) is False


class TestAuthAndRBAC:
    def test_bootstrap_admin_and_authenticate_logs_without_plaintext_password(self, tmp_path):
        audit_logger, _, auth, _ = _make_services(tmp_path)
        assert auth.count_users() == 0

        admin = auth.bootstrap_admin("RootAdmin", "AdminPass#99", display_name="Root Admin")
        assert admin.username == "rootadmin"
        assert admin.role == "admin"
        assert admin.is_active is True
        assert not hasattr(admin, "password_hash")
        assert auth.count_users() == 1

        # Bootstrap cannot be called again once any user exists
        with pytest.raises(AuthError, match="no users exist"):
            auth.bootstrap_admin("second_admin", "AdminPass#99")

        # Successful login
        authed = auth.authenticate("ROOTADMIN", "AdminPass#99")
        assert authed is not None
        assert authed.username == "rootadmin"
        assert not hasattr(authed, "password_hash")

        # Failed login
        assert auth.authenticate("rootadmin", "WrongPassword") is None
        assert auth.authenticate("nonexistent", "AdminPass#99") is None

        # Verify DB and audit.jsonl contain LOGIN_SUCCESS and LOGIN_FAILED, never plaintext password
        db_events = audit_logger.read_events()
        jsonl_events = _read_jsonl(audit_logger.log_path)
        assert len(db_events) == len(jsonl_events) == 4
        assert [e["status"] for e in db_events] == [
            "USER_CREATED",
            "LOGIN_SUCCESS",
            "LOGIN_FAILED",
            "LOGIN_FAILED",
        ]
        assert db_events[1]["actor_username"] == "rootadmin"
        assert jsonl_events[1]["actor_username"] == "rootadmin"
        raw_log_text = audit_logger.log_path.read_text(encoding="utf-8")
        assert "AdminPass#99" not in raw_log_text
        assert "WrongPassword" not in raw_log_text

    def test_rbac_separation_of_duties_matrix(self, tmp_path):
        _, _, auth, _ = _make_services(tmp_path)
        admin = auth.bootstrap_admin("admin1", "StrongPass#1")
        prep = auth.create_user("prep1", "StrongPass#2", "preparer", actor=admin)
        appr = auth.create_user("appr1", "StrongPass#3", "approver", actor=admin)

        assert VALID_ROLES == frozenset({"preparer", "approver", "admin"})
        assert set(ROLE_PERMISSIONS.keys()) == {
            "stage_voucher",
            "approve_voucher",
            "reject_voucher",
            "post_voucher",
            "manage_users",
            "view_reconciliation",
        }

        # Unauthenticated user blocked everywhere
        for perm in ROLE_PERMISSIONS:
            with pytest.raises(AuthorizationError):
                require_permission(None, perm)

        # Preparer permissions
        assert require_permission(prep, "stage_voucher") == prep
        assert require_permission(prep, "view_reconciliation") == prep
        for forbidden in ("approve_voucher", "reject_voucher", "post_voucher", "manage_users"):
            with pytest.raises(AuthorizationError):
                require_permission(prep, forbidden)

        # Approver permissions
        for allowed in ("approve_voucher", "reject_voucher", "post_voucher", "view_reconciliation"):
            assert require_permission(appr, allowed) == appr
        for forbidden in ("stage_voucher", "manage_users"):
            with pytest.raises(AuthorizationError):
                require_permission(appr, forbidden)

        # Admin permissions
        for allowed in ("manage_users", "view_reconciliation"):
            assert require_permission(admin, allowed) == admin
        for forbidden in ("stage_voucher", "approve_voucher", "reject_voucher", "post_voucher"):
            with pytest.raises(AuthorizationError):
                require_permission(admin, forbidden)

    def test_user_management_last_admin_and_self_deactivation_protection(self, tmp_path):
        _, _, auth, _ = _make_services(tmp_path)
        admin1 = auth.bootstrap_admin("admin1", "StrongPass#1")
        prep = auth.create_user("prep1", "StrongPass#2", "preparer", actor=admin1)

        # Non-admin cannot create or list users
        with pytest.raises(AuthorizationError):
            auth.create_user("x", "StrongPass#9", "preparer", actor=prep)
        with pytest.raises(AuthorizationError):
            auth.list_users(actor=prep)

        # Cannot demote or deactivate the last active admin or self
        with pytest.raises(AuthError, match="last active admin"):
            auth.update_user_role("admin1", "preparer", actor=admin1)
        with pytest.raises(AuthError, match="own active account"):
            auth.set_user_active("admin1", False, actor=admin1)

        # Add second admin; now admin1 cannot still deactivate self,
        # but admin2 CAN demote or deactivate admin1
        admin2 = auth.create_user("admin2", "StrongPass#3", "admin", actor=admin1)
        demoted = auth.update_user_role("admin1", "approver", actor=admin2)
        assert demoted.role == "approver"

        # Now admin2 is the last active admin and cannot be demoted
        with pytest.raises(AuthError, match="last active admin"):
            auth.update_user_role("admin2", "preparer", actor=admin2)

        # Deactivating user blocks authentication
        disabled = auth.set_user_active("prep1", False, actor=admin2)
        assert disabled.is_active is False
        assert auth.authenticate("prep1", "StrongPass#2") is None

        # Password reset: self allowed, admin allowed, other non-admin blocked
        auth.reset_password("admin1", "NewPass#111", actor=demoted)
        assert auth.authenticate("admin1", "NewPass#111") is not None
        with pytest.raises(AuthorizationError):
            auth.reset_password("admin2", "Hacked#111", actor=demoted)
        auth.reset_password("prep1", "AdminReset#1", actor=admin2)
        auth.set_user_active("prep1", True, actor=admin2)
        assert auth.authenticate("prep1", "AdminReset#1") is not None

        users = auth.list_users(actor=admin2)
        assert [u.username for u in users] == ["admin1", "prep1", "admin2"]
        assert all(isinstance(u, User) and not hasattr(u, "password_hash") for u in users)


class TestStagingWorkflow:
    def _setup_actors(self, auth: AuthManager):
        admin = auth.bootstrap_admin("admin1", "StrongPass#1")
        prep = auth.create_user("prep1", "StrongPass#2", "preparer", actor=admin)
        appr = auth.create_user("appr1", "StrongPass#3", "approver", actor=admin)
        return admin, prep, appr

    def _core_input(self, ref_no: str = "C001", company: str = "Acme Co") -> StagedVoucherInput:
        payload = {
            "ref_no": ref_no,
            "date": "2026-04-01",
            "voucher_type": "Payment",
            "debit_ledger": "Office Rent",
            "debit_group": "Indirect Expenses",
            "credit_ledger": "Cash",
            "credit_group": "Cash-in-Hand",
            "amount": 15000.0,
            "narration": "April office rent",
        }
        return StagedVoucherInput(
            company=company,
            mode="CORE",
            ref_no=ref_no,
            voucher_type="Payment",
            voucher_date="2026-04-01",
            amount=15000.0,
            payload_json=payload,
            payload_xml="<VOUCHER VCHTYPE='Payment' ACTION='Create'><REFERENCE>C001</REFERENCE></VOUCHER>",
        )

    def _item_gst_input(
        self,
        ref_no: str = "GST-001",
        company: str = "Acme Co",
        mode: str = "ITEM_GST",
        voucher_type: str = "Sales",
    ) -> StagedVoucherInput:
        payload = {
            "ref_no": ref_no,
            "date": "2026-04-01",
            "voucher_type": voucher_type,
            "party_ledger": "Alpha Traders",
            "base_ledger": "Sales Accounts",
            "taxable_amount": 2000.0,
            "gst_type": "INTRA",
            "gst_rate": 18,
            "narration": "Goods sold",
            "bill_ref_type": "New Ref",
            "bill_name": ref_no,
            "cgst_ledger": "Output CGST",
            "sgst_ledger": "Output SGST",
            "igst_ledger": "",
            "items": [
                {
                    "item_name": "Widget A",
                    "hsn_sac": "8471",
                    "quantity": "2",
                    "unit": "Nos",
                    "rate": "1000.00",
                    "gst_rate": "18",
                    "base_ledger": "Sales Accounts",
                }
            ],
        }
        return StagedVoucherInput(
            company=company,
            mode=mode,
            ref_no=ref_no,
            voucher_type=voucher_type,
            voucher_date="2026-04-01",
            amount=2360.0,
            payload_json=payload,
            payload_xml="<VOUCHER VCHTYPE='Sales' ACTION='Create'><ISINVOICE>Yes</ISINVOICE></VOUCHER>",
        )

    def test_stage_validation_duplicates_and_restaging_after_rejection(self, tmp_path):
        audit_logger, _, auth, staging = _make_services(tmp_path)
        admin, prep, appr = self._setup_actors(auth)

        # Only preparer can stage
        with pytest.raises(AuthorizationError):
            staging.stage_vouchers([self._core_input()], actor=appr)
        with pytest.raises(AuthorizationError):
            staging.stage_vouchers([self._core_input()], actor=admin)

        # Reject blank ref_no and duplicate ref_no in batch
        with pytest.raises(ValueError, match="blank"):
            staging.stage_vouchers([self._core_input(ref_no="  ")], actor=prep)
        with pytest.raises(ValueError, match="Duplicate ref_no"):
            staging.stage_vouchers(
                [self._core_input(ref_no="DUP-1"), self._core_input(ref_no="dup-1")],
                actor=prep,
            )

        staged = staging.stage_vouchers([self._core_input(ref_no="C001")], actor=prep)
        assert len(staged) == 1
        s1 = staged[0]
        assert s1.status == "STAGED"
        assert s1.staged_by == "prep1"

        # Active STAGED row blocks duplicate staging for same (company, ref_no)
        with pytest.raises(ValueError, match="active STAGED"):
            staging.stage_vouchers([self._core_input(ref_no="C001")], actor=prep)

        # Approver approves -> still active APPROVED, blocks duplicate staging
        approved = staging.approve_voucher(s1.id, actor=appr, note="Looks good")
        assert approved.status == "APPROVED"
        assert approved.reviewed_by == "appr1"
        with pytest.raises(ValueError, match="active APPROVED"):
            staging.stage_vouchers([self._core_input(ref_no="C001")], actor=prep)

        # Approver rejects -> now re-staging the same (company, ref_no) is allowed
        rejected = staging.reject_voucher(s1.id, actor=appr, note="Fix narration")
        assert rejected.status == "REJECTED"
        restaged = staging.stage_vouchers([self._core_input(ref_no="C001")], actor=prep)
        assert len(restaged) == 1
        assert restaged[0].id != s1.id
        assert restaged[0].status == "STAGED"

        # Verify audit attribution in both DB and audit.jsonl
        db_events = [e for e in audit_logger.read_events() if e["ref_no"] == "C001"]
        jsonl_events = [e for e in _read_jsonl(audit_logger.log_path) if e["ref_no"] == "C001"]
        assert [e["status"] for e in db_events] == ["STAGED", "APPROVED", "REJECTED", "STAGED"]
        assert [e["status"] for e in jsonl_events] == ["STAGED", "APPROVED", "REJECTED", "STAGED"]
        assert db_events[0]["actor_username"] == "prep1"
        assert db_events[0]["actor_role"] == "preparer"
        assert db_events[0]["staged_voucher_id"] == s1.id
        assert db_events[1]["actor_username"] == "appr1"
        assert db_events[1]["actor_role"] == "approver"

    def test_core_lifecycle_post_creates_missing_ledgers_and_records_posted(self, tmp_path):
        audit_logger, _, auth, staging = _make_services(tmp_path)
        _, prep, appr = self._setup_actors(auth)

        s1 = staging.stage_vouchers([self._core_input(ref_no="C100")], actor=prep)[0]

        mock_client = MagicMock()
        # Cannot bypass approval
        with pytest.raises(ValueError, match="APPROVED"):
            staging.post_approved_voucher(s1.id, actor=appr, client=mock_client)

        staging.approve_voucher(s1.id, actor=appr)

        # Preparer & admin cannot post
        with pytest.raises(AuthorizationError):
            staging.post_approved_voucher(s1.id, actor=prep, client=mock_client)

        mock_client.create_ledger.return_value = TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)
        mock_client.import_data.return_value = TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)

        with (
            patch("src.staging.fetch_existing_ledgers", return_value={"Cash": "Cash-in-Hand"}),
            patch("src.staging.fetch_existing_groups", return_value={"Cash-in-Hand", "Indirect Expenses"}),
        ):
            res = staging.post_approved_voucher(s1.id, actor=appr, client=mock_client)

        assert res["status"] == "POSTED"
        mock_client.create_ledger.assert_called_once_with("Office Rent", "Indirect Expenses")
        mock_client.import_data.assert_called_once()
        assert audit_logger.is_posted("C100", company="Acme Co")

        posted_rows = staging.list_staged(status="POSTED", company="Acme Co")
        assert len(posted_rows) == 1
        assert posted_rows[0].posted_at != ""

        posted_json = json.loads(audit_logger.posted_path.read_text(encoding="utf-8"))
        assert "C100" in posted_json

        db_events = [e for e in audit_logger.read_events(status="POSTED") if e["ref_no"] == "C100"]
        jsonl_events = [
            e for e in _read_jsonl(audit_logger.log_path) if e["ref_no"] == "C100" and e["status"] == "POSTED"
        ]
        assert len(db_events) == len(jsonl_events) == 1
        assert db_events[0]["actor_username"] == "appr1"
        assert db_events[0]["actor_role"] == "approver"
        assert jsonl_events[0]["actor_username"] == "appr1"

        # Already-posted ref_no cannot be staged again for same company
        with pytest.raises(ValueError, match="already posted"):
            staging.stage_vouchers([self._core_input(ref_no="C100")], actor=prep)

    def test_gst_and_credit_note_prepost_check_never_autocreats_ledgers(self, tmp_path):
        audit_logger, error_logger, auth, staging = _make_services(tmp_path)
        _, prep, appr = self._setup_actors(auth)

        inv_item = self._item_gst_input(ref_no="IGST-1", mode="ITEM_GST", voucher_type="Sales")
        cn_item = self._item_gst_input(ref_no="CN-1", mode="CREDIT_NOTE", voucher_type="Credit Note")
        s_ok, s_fail = staging.stage_vouchers([inv_item, cn_item], actor=prep)

        staging.approve_voucher(s_ok.id, actor=appr)
        staging.approve_voucher(s_fail.id, actor=appr)

        mock_client = MagicMock()
        mock_client.import_data.return_value = TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)

        all_gst_ledgers = {
            "Alpha Traders": "Sundry Debtors",
            "Sales Accounts": "Sales Accounts",
            "Output CGST": "Duties & Taxes",
            "Output SGST": "Duties & Taxes",
        }

        # 1. All masters exist -> posts cleanly without ever calling create_ledger
        with patch("src.staging.fetch_existing_ledgers", return_value=all_gst_ledgers):
            ok_res = staging.post_approved_voucher(s_ok.id, actor=appr, client=mock_client)

        assert ok_res["status"] == "POSTED"
        mock_client.create_ledger.assert_not_called()
        assert mock_client.import_data.call_count == 1

        # 2. Missing Output SGST on Credit Note -> fails with friendly error, NEVER auto-creates
        missing_sgst = {
            "Alpha Traders": "Sundry Debtors",
            "Sales Accounts": "Sales Accounts",
            "Output CGST": "Duties & Taxes",
        }
        with patch("src.staging.fetch_existing_ledgers", return_value=missing_sgst):
            fail_res = staging.post_approved_voucher(s_fail.id, actor=appr, client=mock_client)

        assert fail_res["status"] == "FAILED"
        assert "Output SGST" in fail_res["friendly_error"].raw_error
        mock_client.create_ledger.assert_not_called()
        assert mock_client.import_data.call_count == 1  # NOT called for s_fail

        failed_rows = staging.list_staged(status="FAILED")
        assert [r.ref_no for r in failed_rows] == ["CN-1"]
        err_events = error_logger.read_events()
        assert len(err_events) == 1
        assert err_events[0]["ref_no"] == "CN-1"
        assert err_events[0]["actor_username"] == "appr1"

        failed_audit = [
            e for e in audit_logger.read_events(status="FAILED") if e["ref_no"] == "CN-1"
        ]
        assert len(failed_audit) == 1
        assert failed_audit[0]["actor_username"] == "appr1"

    def test_skip_when_already_posted_between_approve_and_post(self, tmp_path):
        audit_logger, _, auth, staging = _make_services(tmp_path)
        _, prep, appr = self._setup_actors(auth)

        s1 = staging.stage_vouchers([self._core_input(ref_no="SKP-1")], actor=prep)[0]
        staging.approve_voucher(s1.id, actor=appr)

        # Simulate ref_no posted externally before approver hits post
        audit_logger.record(
            ref_no="SKP-1",
            voucher_type="Payment",
            status="POSTED",
            company="Acme Co",
            response=TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1),
        )

        mock_client = MagicMock()
        res = staging.post_approved_voucher(s1.id, actor=appr, client=mock_client)
        assert res["status"] == "SKIPPED"
        mock_client.import_data.assert_not_called()

        skipped = audit_logger.read_events(status="SKIPPED")
        assert len(skipped) == 1
        assert skipped[0]["actor_username"] == "appr1"
        assert skipped[0]["actor_role"] == "approver"

    def test_core_conflict_tally_error_debit_note_and_restage_after_failed(self, tmp_path):
        audit_logger, error_logger, auth, staging = _make_services(tmp_path)
        _, prep, appr = self._setup_actors(auth)

        # 1. CORE near-duplicate conflict marks FAILED and allows re-staging afterward
        s_conflict = staging.stage_vouchers([self._core_input(ref_no="CONF-1")], actor=prep)[0]
        staging.approve_voucher(s_conflict.id, actor=appr)
        mock_client = MagicMock()
        with (
            patch(
                "src.staging.fetch_existing_ledgers",
                return_value={"office  rent": "Indirect Expenses", "Cash": "Cash-in-Hand"},
            ),
            patch(
                "src.staging.fetch_existing_groups",
                return_value={"Indirect Expenses", "Cash-in-Hand"},
            ),
        ):
            conflict_res = staging.post_approved_voucher(s_conflict.id, actor=appr, client=mock_client)
        assert conflict_res["status"] == "FAILED"
        mock_client.import_data.assert_not_called()
        mock_client.create_ledger.assert_not_called()

        # Re-staging after FAILED is permitted
        restaged = staging.stage_vouchers([self._core_input(ref_no="CONF-1")], actor=prep)
        assert len(restaged) == 1 and restaged[0].status == "STAGED"

        # 2. Tally XML LINEERROR response marks FAILED and logs friendly error
        s_err = staging.stage_vouchers([self._core_input(ref_no="TERR-1")], actor=prep)[0]
        staging.approve_voucher(s_err.id, actor=appr)
        mock_client.import_data.return_value = TallyResponse(
            raw_xml="<ERRORS>1</ERRORS><LINEERROR>Voucher date is outside Educational Mode</LINEERROR>",
            errors=1,
            line_errors=["Voucher date is outside Educational Mode"],
        )
        with (
            patch(
                "src.staging.fetch_existing_ledgers",
                return_value={"Office Rent": "Indirect Expenses", "Cash": "Cash-in-Hand"},
            ),
            patch(
                "src.staging.fetch_existing_groups",
                return_value={"Indirect Expenses", "Cash-in-Hand"},
            ),
        ):
            err_res = staging.post_approved_voucher(s_err.id, actor=appr, client=mock_client)
        assert err_res["status"] == "FAILED"
        assert err_res["friendly_error"].category == "DATE_RESTRICTED"

        # 3. DEBIT_NOTE pre-post check checks Input GST ledgers without auto-creating
        dn_payload = {
            "ref_no": "DN-1",
            "date": "2026-04-01",
            "voucher_type": "Debit Note",
            "party_ledger": "Vendor Ltd",
            "base_ledger": "Purchase Accounts",
            "taxable_amount": 1000.0,
            "gst_type": "INTER",
            "gst_rate": 18,
            "narration": "Purchase return",
            "bill_ref_type": "Agst Ref",
            "bill_name": "PUR-1",
            "cgst_ledger": "",
            "sgst_ledger": "",
            "igst_ledger": "Input IGST",
            "items": [],
        }
        s_dn = staging.stage_vouchers(
            [
                StagedVoucherInput(
                    company="Acme Co",
                    mode="DEBIT_NOTE",
                    ref_no="DN-1",
                    voucher_type="Debit Note",
                    voucher_date="2026-04-01",
                    amount=1180.0,
                    payload_json=dn_payload,
                    payload_xml="<VOUCHER VCHTYPE='Debit Note' ACTION='Create'/>",
                )
            ],
            actor=prep,
        )[0]
        staging.approve_voucher(s_dn.id, actor=appr)
        mock_client.reset_mock()
        with patch(
            "src.staging.fetch_existing_ledgers",
            return_value={"Vendor Ltd": "Sundry Creditors", "Purchase Accounts": "Purchase Accounts"},
        ):
            dn_res = staging.post_approved_voucher(s_dn.id, actor=appr, client=mock_client)
        assert dn_res["status"] == "FAILED"
        assert "Input IGST" in dn_res["friendly_error"].raw_error
        mock_client.create_ledger.assert_not_called()
        mock_client.import_data.assert_not_called()
        assert len(error_logger.read_events()) == 3
        assert len(audit_logger.read_events(status="FAILED")) == 3

    def test_concurrent_staging_and_posting_and_exception_cleanup(self, tmp_path):
        audit_dir = tmp_path / "audit"
        al = AuditLogger(audit_dir=audit_dir)
        el = ErrorLogger(audit_dir=audit_dir, db=al.db)
        auth = AuthManager(al.db, audit_logger=al)
        st = StagingService(al.db, al, error_logger=el)
        admin = auth.bootstrap_admin("admin1", "StrongPass#1")
        prep = auth.create_user("prep1", "StrongPass#2", "preparer", actor=admin)
        appr = auth.create_user("appr1", "StrongPass#3", "approver", actor=admin)

        # 1. Unexpected exception during post leaves status as FAILED, never stranded in POSTING
        s_exc = st.stage_vouchers([self._core_input(ref_no="EXC-1")], actor=prep)[0]
        st.approve_voucher(s_exc.id, actor=appr)
        boom_client = MagicMock()
        boom_client.import_data.side_effect = RuntimeError("Unexpected transport boom")
        with (
            patch(
                "src.staging.fetch_existing_ledgers",
                return_value={"Office Rent": "Indirect Expenses", "Cash": "Cash-in-Hand"},
            ),
            patch(
                "src.staging.fetch_existing_groups",
                return_value={"Indirect Expenses", "Cash-in-Hand"},
            ),
        ):
            exc_res = st.post_approved_voucher(s_exc.id, actor=appr, client=boom_client)
        assert exc_res["status"] == "FAILED"
        assert st.list_staged(status="POSTING") == []
        assert [r.ref_no for r in st.list_staged(status="FAILED")] == ["EXC-1"]

        # 2. Concurrent staging serializes cleanly -> only 1 active row
        al.db.close()

        def _stage_worker(_: int) -> str:
            db_w = Database(audit_dir / "tally_poster.db")
            al_w = AuditLogger(audit_dir=audit_dir, db=db_w, auto_migrate=False)
            el_w = ErrorLogger(audit_dir=audit_dir, db=db_w, auto_migrate=False)
            st_w = StagingService(db_w, al_w, error_logger=el_w)
            try:
                st_w.stage_vouchers([self._core_input(ref_no="CONC-STAGE-1")], actor=prep)
                return "STAGED"
            except ValueError:
                return "REJECTED"
            finally:
                db_w.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            stage_outcomes = list(pool.map(_stage_worker, range(4)))
        assert stage_outcomes.count("STAGED") == 1
        assert stage_outcomes.count("REJECTED") == 3

        # 3. Concurrent posting of approved voucher -> import_data called once
        db_mgr = Database(audit_dir / "tally_poster.db")
        al_mgr = AuditLogger(audit_dir=audit_dir, db=db_mgr, auto_migrate=False)
        el_mgr = ErrorLogger(audit_dir=audit_dir, db=db_mgr, auto_migrate=False)
        st_mgr = StagingService(db_mgr, al_mgr, error_logger=el_mgr)
        staged_row = st_mgr.list_staged(status="STAGED")[0]
        st_mgr.approve_voucher(staged_row.id, actor=appr)
        db_mgr.close()

        import_calls = [0]
        lock = threading.Lock()

        class _SlowClient:
            def import_data(self, report_name: str, xml: str) -> TallyResponse:
                time.sleep(0.1)
                with lock:
                    import_calls[0] += 1
                return TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)

        def _post_worker(_: int) -> str:
            db_w = Database(audit_dir / "tally_poster.db")
            al_w = AuditLogger(audit_dir=audit_dir, db=db_w, auto_migrate=False)
            el_w = ErrorLogger(audit_dir=audit_dir, db=db_w, auto_migrate=False)
            st_w = StagingService(db_w, al_w, error_logger=el_w)
            try:
                return str(
                    st_w.post_approved_voucher(staged_row.id, actor=appr, client=_SlowClient())["status"]
                )
            except ValueError:
                return "REJECTED"
            finally:
                db_w.close()

        with (
            patch(
                "src.staging.fetch_existing_ledgers",
                return_value={"Office Rent": "Indirect Expenses", "Cash": "Cash-in-Hand"},
            ),
            patch(
                "src.staging.fetch_existing_groups",
                return_value={"Indirect Expenses", "Cash-in-Hand"},
            ),
        ):
            with ThreadPoolExecutor(max_workers=3) as pool:
                post_outcomes = list(pool.map(_post_worker, range(3)))

        assert import_calls[0] == 1
        assert post_outcomes.count("POSTED") == 1
        assert post_outcomes.count("REJECTED") == 2


class TestCliActorAttribution:
    def test_run_pipeline_and_cli_main_pass_actor_attribution(self, tmp_path, monkeypatch):
        csv_file = tmp_path / "tx.csv"
        csv_file.write_text(
            "ref_no,date,voucher_type,debit_ledger,debit_group,credit_ledger,credit_group,amount,narration\n"
            "CLI-01,2026-04-01,Payment,Office Rent,Indirect Expenses,Cash,Cash-in-Hand,5000,Rent\n",
            encoding="utf-8",
        )
        audit_dir = tmp_path / "audit"
        mock_client = MagicMock()
        mock_client.check_connection.return_value = {"reachable": True, "status_code": 200, "message": "OK"}
        mock_client.import_data.return_value = TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)

        with (
            patch("src.cli.fetch_existing_ledgers", return_value={"Office Rent": "Indirect Expenses", "Cash": "Cash-in-Hand"}),
            patch("src.cli.fetch_existing_groups", return_value={"Indirect Expenses", "Cash-in-Hand"}),
        ):
            code1, sum1 = run_pipeline(csv_file, audit_dir=audit_dir, client=mock_client, actor="cli_alice")
            code2, sum2 = run_pipeline(csv_file, audit_dir=audit_dir, client=mock_client, actor="cli_alice")

        assert code1 == 0 and sum1.posted == 1
        assert code2 == 0 and sum2.skipped == 1

        logger = AuditLogger(audit_dir=audit_dir)
        db_events = logger.read_events()
        jsonl_events = _read_jsonl(logger.log_path)
        assert [e["status"] for e in db_events] == ["POSTED", "SKIPPED"]
        assert all(e["actor_username"] == "cli_alice" for e in db_events)
        assert all(e["actor_role"] == "cli" for e in db_events)
        assert all(e["actor_username"] == "cli_alice" for e in jsonl_events)
        assert all(e["actor_role"] == "cli" for e in jsonl_events)

        # Verify CLI --actor flag parsing via main()
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "src.cli",
                str(csv_file),
                "--audit-dir",
                str(audit_dir),
                "--dry-run",
                "--actor",
                "cli_bob",
            ],
        )
        assert cli_main() == 0
