"""TallyPrime Auto-Poster — Production Streamlit UI with RBAC, Staging, Batch PDF OCR & Reconciliation.

Role-based workflow:
- ``preparer``: upload spreadsheets / multi-PDF batches (digital or offline OCR) / bank
  statements, validate rows, check TallyPrime masters (never auto-creating GST/party/base
  ledgers), archive input files, and stage vouchers for approval.
- ``approver``: review staged vouchers, inspect Tally XML, approve/reject with notes,
  and post approved vouchers to TallyPrime with pre-post master checks.
- ``admin``: manage user accounts/roles and run legacy JSON/JSONL audit migration.
- All authenticated roles: inspect the DB-backed Reconciliation Dashboard.
"""

from __future__ import annotations

from dataclasses import asdict
from io import BytesIO
import os
from pathlib import Path
import tempfile
from typing import Any
import warnings

import pandas as pd
import streamlit as st

from config import (
    AUDIT_DIR,
    AUTH_BOOTSTRAP_ADMIN_PASSWORD,
    AUTH_BOOTSTRAP_ADMIN_USER,
    MAX_UPLOAD_MB,
    OCR_ENGINE,
    RULES_DIR,
    SAMPLES_DIR,
    TALLY_COMPANY,
    TALLY_URL,
)
from src.auth import AuthError, AuthManager, AuthorizationError, User, VALID_ROLES
from src.bank_parser import (
    BankColumnMapping,
    auto_promote_bank_header,
    bank_review_df_to_vouchers_df,
    detect_bank_columns,
    map_bank_statement,
)
from src.db import Database, migrate_legacy_audit_dir
from src.error_handler import ErrorLogger
from src.gst_vouchers import (
    GSTDefaults,
    GSTInvoice,
    build_gst_voucher_xml,
    check_gst_masters,
    validate_gst_dataframe,
)
from src.logger import AuditLogger
from src.mapper import load_rules_csv
from src.masters import (
    build_master_sync_plan,
    fetch_existing_groups,
    fetch_existing_ledgers,
    resolve_group_name,
)
from src.pdf_extractor import extract_gst_invoices_batch
from src.preferences import (
    UserPreferences,
    load_preferences,
    save_ledger_rule,
    save_preferences,
)
from src.reconcile import get_reconciliation_dashboard_data
from src.setup_check import run_setup_check
from src.wizard import WIZARD_STEPS, evaluate_step_gate, format_step_bar
from src.staging import StagedVoucherInput, StagingService
from src.tally_client import TallyClient, TallyConnectionError
from src.validator import ValidationReport, validate_dataframe
from src.voucher_builder import CORE_VOUCHER_TYPES, build_core_voucher_from_row

st.set_page_config(
    page_title="TallyPrime Auto-Poster",
    page_icon=":material/account_balance:",
    layout="wide",
)

MODE_CORE = "Core 2-Line Vouchers"
MODE_GST = "GST / Item-Level / Notes"
MODE_PDF_BATCH = "Multi-PDF Batch Upload"
MODE_BANK = "Bank Statement Auto-Map"

VIEW_PREPARE = "Stage Vouchers"
VIEW_APPROVE = "Approval & Posting Queue"
VIEW_ADMIN = "User Management"
VIEW_RECONCILE = "Reconciliation Dashboard"


def _resolve_audit_dir() -> Path:
    env_audit = os.getenv("TALLY_AUDIT_DIR", "").strip()
    return Path(env_audit) if env_audit else Path(AUDIT_DIR)


_TEMPLATE_SPECS: dict[str, dict[str, Any]] = {
    MODE_CORE: {
        "filename": "transactions.csv",
        "path": SAMPLES_DIR / "transactions.csv",
        "hints": [
            ("ref_no", "Unique transaction ID (e.g., `T001`) used to block duplicates."),
            ("date", "Voucher date (`YYYY-MM-DD`, `DD/MM/YYYY`, or `DD/MM/YY`; EDU mode allows 1, 2, 31)."),
            ("voucher_type", "One of `Payment`, `Receipt`, `Journal`, or `Contra`."),
            ("debit_ledger", "Account to debit (exact TallyPrime ledger name)."),
            ("debit_group", "Exact TallyPrime parent group for the debit ledger."),
            ("credit_ledger", "Account to credit (must differ from debit ledger)."),
            ("credit_group", "Exact TallyPrime parent group for the credit ledger."),
            ("amount", "Positive number greater than zero (e.g., `15000` or `15000.50`)."),
            ("narration", "Short description saved on the TallyPrime voucher."),
        ],
    },
    MODE_GST: {
        "filename": "gst_invoices.csv",
        "path": SAMPLES_DIR / "gst_invoices.csv",
        "hints": [
            ("ref_no", "Unique invoice reference ID (e.g., `S001`, `P001`)."),
            ("date", "Invoice date (`YYYY-MM-DD`, `DD/MM/YYYY`, or `DD/MM/YY`)."),
            ("voucher_type", "`Sales`, `Purchase`, `Credit Note`, or `Debit Note`."),
            ("party_ledger", "Customer/supplier ledger name (must already exist in TallyPrime)."),
            ("base_ledger", "Income/expense ledger (e.g., `Sales` or `Purchase`)."),
            ("taxable_amount", "Amount before GST (positive number)."),
            ("gst_type", "`INTRA` (CGST+SGST), `INTER` (IGST), or `EXEMPT` (0% tax)."),
            ("gst_rate", "Total GST % (`0` for EXEMPT, e.g., `5`, `12`, `18`, `28`)."),
            ("narration", "Invoice description shown in TallyPrime Day Book."),
        ],
    },
    MODE_BANK: {
        "filename": "bank_statement.csv",
        "path": SAMPLES_DIR / "bank_statement.csv",
        "hints": [
            ("Date", "Transaction date (top metadata rows above headers are skipped automatically)."),
            ("Narration", "Bank description used by `ledger_rules.csv` to suggest accounts."),
            ("Chq./Ref.No.", "Optional reference/UTR (combined with bank, date, direction & amount)."),
            ("Withdrawal Amt.", "Money going out (`Payment` / `Contra` — bank is credited)."),
            ("Deposit Amt.", "Money coming in (`Receipt` / `Contra` — bank is debited)."),
        ],
    },
}


def _render_upload_with_template(
    mode_label: str,
    *,
    uploader_label: str,
    allowed_types: list[str],
    key: str,
) -> Any:
    """Render a file uploader with a side-by-side 'Download sample template' button and field hints."""
    spec = _TEMPLATE_SPECS.get(mode_label, _TEMPLATE_SPECS[MODE_CORE])
    col_up, col_dl = st.columns([3, 1], vertical_alignment="bottom")
    uploaded = col_up.file_uploader(
        uploader_label,
        type=allowed_types,
        key=key,
        max_upload_size=MAX_UPLOAD_MB,
    )
    sample_path: Path = spec["path"]
    if sample_path.exists():
        col_dl.download_button(
            "Download sample template",
            data=sample_path.read_bytes(),
            file_name=spec["filename"],
            mime="text/csv",
            key=f"dl_tpl_{key}",
            width="stretch",
        )
    with st.expander("Field hints", expanded=False):
        for field_name, hint in spec["hints"]:
            st.caption(f"**`{field_name}`** — {hint}")
    return uploaded


def _load_uploaded_df(uploaded_file: Any, dtype_cols: dict[str, object]) -> pd.DataFrame:
    name = uploaded_file.name.casefold()
    raw = BytesIO(uploaded_file.getvalue())
    if name.endswith(".csv"):
        df = pd.read_csv(raw, dtype=dtype_cols)
    else:
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message="Workbook contains no default style.*",
                category=UserWarning,
                module="openpyxl",
            )
            df = pd.read_excel(raw, dtype=dtype_cols)
    df.columns = [str(c).strip().casefold() for c in df.columns]
    return df


def _save_temp_bytes(filename: str, content: bytes) -> Path:
    suffix = Path(filename).suffix or ".dat"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.write(content)
    tmp.close()
    return Path(tmp.name)


def _archive_uploaded_bytes(logger: AuditLogger, filename: str, content: bytes) -> Path:
    temp_path = _save_temp_bytes(filename, content)
    try:
        # Preserve original uploaded filename inside archive
        named_dir = temp_path.parent / f"stage_{temp_path.stem}"
        named_dir.mkdir(parents=True, exist_ok=True)
        named_path = named_dir / Path(filename).name
        named_path.write_bytes(content)
        try:
            return logger.archive_input_file(named_path)
        finally:
            named_path.unlink(missing_ok=True)
            try:
                named_dir.rmdir()
            except OSError:
                pass
    finally:
        temp_path.unlink(missing_ok=True)


def _show_friendly_error(
    raw_error: object,
    error_logger: ErrorLogger,
    *,
    source: str,
    company: str = "",
    ref_no: str = "",
    context: str = "",
    actor_username: str = "",
) -> None:
    """Log any error to DB + errors.jsonl and display a plain-language alert."""
    friendly = error_logger.record(
        raw_error,
        source=source,
        company=company,
        ref_no=ref_no,
        context=context,
        actor_username=actor_username,
    )
    st.error(
        f"{friendly.message}\n\n**Suggested fix:** {friendly.suggested_fix}",
        title=friendly.title,
    )
    if friendly.raw_error:
        with st.expander("Technical details (for administrators)"):
            st.code(friendly.raw_error, language="text")


def _build_core_preview_df(
    report: ValidationReport,
    logger: AuditLogger,
    company_name: str,
) -> pd.DataFrame:
    records = []
    for row in report.rows:
        if not row.is_valid:
            status = "INVALID"
        elif logger.is_posted(row.ref_no, company=company_name):
            status = "SKIP (Already Posted)"
        else:
            status = "READY TO STAGE"
        records.append(
            {
                "Row": row.row_index,
                "Status": status,
                "ref_no": row.ref_no,
                "date": row.data.get("date", ""),
                "voucher_type": row.data.get("voucher_type", ""),
                "debit_ledger": row.data.get("debit_ledger", ""),
                "credit_ledger": row.data.get("credit_ledger", ""),
                "amount": row.data.get("amount", ""),
                "narration": row.data.get("narration", ""),
                "Issues": " | ".join(row.errors + row.warnings),
            }
        )
    return pd.DataFrame(records)


def _build_gst_preview_df(
    report: Any,
    logger: AuditLogger,
    company_name: str,
) -> pd.DataFrame:
    records = []
    for row in report.rows:
        if not row.is_valid:
            status = "INVALID"
        elif logger.is_posted(row.ref_no, company=company_name):
            status = "SKIP (Already Posted)"
        else:
            status = "READY TO STAGE"
        inv = row.invoice
        brk = row.breakdown
        records.append(
            {
                "Row": row.row_index,
                "Status": status,
                "ref_no": row.ref_no,
                "date": inv.date if inv else row.raw_data.get("date", ""),
                "voucher_type": inv.voucher_type if inv else row.raw_data.get("voucher_type", ""),
                "party_ledger": inv.party_ledger if inv else row.raw_data.get("party_ledger", ""),
                "gst_type": inv.gst_type if inv else row.raw_data.get("gst_type", ""),
                "items": len(inv.items) if inv and inv.items else 0,
                "taxable": float(brk.taxable) if brk else row.raw_data.get("taxable_amount", ""),
                "cgst": float(brk.cgst) if brk else "",
                "sgst": float(brk.sgst) if brk else "",
                "igst": float(brk.igst) if brk else "",
                "total": float(brk.total) if brk else "",
                "bill_ref": f"{inv.bill_ref_type}: {inv.effective_bill_name}" if inv else "",
                "Issues": " | ".join(row.errors + row.warnings),
            }
        )
    return pd.DataFrame(records)


def _gst_invoice_to_payload(inv: GSTInvoice) -> dict[str, Any]:
    return {
        "ref_no": inv.ref_no,
        "date": inv.date,
        "voucher_type": inv.voucher_type,
        "party_ledger": inv.party_ledger,
        "base_ledger": inv.base_ledger,
        "taxable_amount": str(inv.taxable_amount),
        "gst_type": inv.gst_type,
        "gst_rate": str(inv.gst_rate),
        "narration": inv.narration,
        "bill_ref_type": inv.bill_ref_type,
        "bill_name": inv.bill_name,
        "cgst_ledger": inv.cgst_ledger,
        "sgst_ledger": inv.sgst_ledger,
        "igst_ledger": inv.igst_ledger,
        "items": [
            {
                "item_name": it.item_name,
                "hsn_sac": it.hsn_sac,
                "quantity": str(it.quantity),
                "unit": it.unit,
                "rate": str(it.rate),
                "gst_rate": str(it.gst_rate) if it.gst_rate is not None else None,
                "base_ledger": it.base_ledger,
            }
            for it in inv.items
        ],
    }


def _gst_staging_mode(inv: GSTInvoice) -> str:
    if inv.voucher_type == "Credit Note":
        return "CREDIT_NOTE"
    if inv.voucher_type == "Debit Note":
        return "DEBIT_NOTE"
    if inv.items:
        return "ITEM_GST"
    return "GST"


def _render_auth_gate(
    auth: AuthManager,
    db: Database,
    error_logger: ErrorLogger,
) -> User:
    """Enforce initial admin setup and sign-in before rendering any app content."""
    if auth.count_users() == 0:
        env_admin = os.getenv("TALLY_ADMIN_USER", AUTH_BOOTSTRAP_ADMIN_USER).strip()
        env_pw = os.getenv("TALLY_ADMIN_PASSWORD", AUTH_BOOTSTRAP_ADMIN_PASSWORD)
        if env_admin and env_pw:
            try:
                auth.bootstrap_admin(env_admin, env_pw)
                st.info(
                    f"Initial administrator `{env_admin}` was provisioned from environment configuration. Sign in below.",
                    title="Administrator account ready",
                )
            except AuthError as exc:
                _show_friendly_error(exc, error_logger, source="AUTH_BOOTSTRAP")
                st.stop()
        else:
            st.title("TallyPrime Auto-Poster")
            st.caption("Initial security setup — create the first administrator account before continuing.")
            with st.form("bootstrap_admin_form"):
                setup_user = st.text_input("Administrator username", key="setup_username")
                setup_display = st.text_input(
                    "Display name", value="Administrator", key="setup_display_name"
                )
                setup_pw = st.text_input(
                    "Password (minimum 8 characters)", type="password", key="setup_password"
                )
                setup_pw2 = st.text_input(
                    "Confirm password", type="password", key="setup_confirm_password"
                )
                submitted = st.form_submit_button(
                    "Create administrator account",
                    type="primary",
                    width="stretch",
                )
            if submitted:
                if setup_pw != setup_pw2:
                    st.error("Passwords do not match.", title="Setup validation error")
                else:
                    try:
                        created = auth.bootstrap_admin(
                            setup_user, setup_pw, display_name=setup_display
                        )
                        st.success(
                            f"Created administrator account `{created.username}`. Please sign in.",
                            title="Setup complete",
                        )
                        st.rerun()
                    except AuthError as exc:
                        _show_friendly_error(exc, error_logger, source="AUTH_BOOTSTRAP")
            st.stop()

    session_user = st.session_state.get("auth_user")
    if isinstance(session_user, User):
        fresh = db.fetchone(
            """
            SELECT id, username, display_name, role, is_active, created_at, updated_at
            FROM users
            WHERE id = ?
            """,
            (session_user.id,),
        )
        if fresh is not None and bool(int(fresh["is_active"])):
            refreshed = User(
                id=int(fresh["id"]),
                username=str(fresh["username"]),
                display_name=str(fresh.get("display_name", "")),
                role=str(fresh["role"]),
                is_active=True,
                created_at=str(fresh["created_at"]),
                updated_at=str(fresh["updated_at"]),
            )
            st.session_state["auth_user"] = refreshed
            return refreshed
        st.session_state["auth_user"] = None

    st.title("TallyPrime Auto-Poster")
    st.caption("Sign in with your accounting team credentials to access voucher staging, approvals, and audit logs.")
    with st.form("login_form"):
        username = st.text_input("Username", key="login_username")
        password = st.text_input("Password", type="password", key="login_password")
        submitted = st.form_submit_button("Sign in", type="primary", width="stretch")

    if submitted:
        authenticated = auth.authenticate(username, password)
        if authenticated is None:
            _show_friendly_error(
                "Invalid username or password, or account is disabled.",
                error_logger,
                source="AUTH",
                context=username.strip(),
            )
        else:
            st.session_state["auth_user"] = authenticated
            st.rerun()

    st.stop()


def _render_reconciliation_dashboard(
    db: Database,
    current_user: User,
) -> None:
    st.subheader("Reconciliation Dashboard")
    st.caption(
        "Database-backed overview of posted vouchers, staged queue items, user-attributed audit events, and recorded errors."
    )

    baseline = get_reconciliation_dashboard_data(db)
    f1, f2, f3 = st.columns(3)
    company_filter = f1.selectbox(
        "Company filter",
        options=["All"] + baseline.companies,
        key="recon_company_filter",
    )
    status_options = [
        "All",
        "STAGED",
        "APPROVED",
        "REJECTED",
        "POSTED",
        "FAILED",
        "SKIPPED",
        "LOGIN_SUCCESS",
        "LOGIN_FAILED",
        "USER_CREATED",
        "USER_UPDATED",
    ]
    status_filter = f2.selectbox(
        "Status filter",
        options=status_options,
        key="recon_status_filter",
    )
    actor_filter = f3.selectbox(
        "Actor filter",
        options=["All"] + baseline.actors,
        key="recon_actor_filter",
    )

    summary = get_reconciliation_dashboard_data(
        db,
        company=None if company_filter == "All" else company_filter,
        status=None if status_filter == "All" else status_filter,
        actor_username=None if actor_filter == "All" else actor_filter,
    )

    pending_approval = summary.staged_counts.get("STAGED", 0) + summary.staged_counts.get(
        "APPROVED", 0
    )
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Posted Vouchers", summary.posted_count, border=True, height="stretch")
    k2.metric(
        "Posted Total (INR)",
        f"₹ {summary.posted_total:,.2f}",
        border=True,
        height="stretch",
    )
    k3.metric("Pending Approval", pending_approval, border=True, height="stretch")
    k4.metric("Recorded Errors", summary.error_count, border=True, height="stretch")

    c1, c2 = st.columns(2)
    with c1:
        st.markdown("**Audit Events by Status**")
        if summary.status_breakdown_df.empty:
            st.info("No audit status events match the selected filters.")
        else:
            st.bar_chart(
                summary.status_breakdown_df,
                x="status",
                y="count",
                width="stretch",
                alt="Bar chart showing audit event counts grouped by workflow and posting status",
            )
    with c2:
        st.markdown("**Activity by Voucher Type**")
        if summary.voucher_type_breakdown_df.empty:
            st.info("No voucher activity matches the selected filters.")
        else:
            st.bar_chart(
                summary.voucher_type_breakdown_df,
                x="voucher_type",
                y="count",
                width="stretch",
                alt="Bar chart showing voucher event counts grouped by TallyPrime voucher type",
            )

    tab_posted, tab_staged, tab_audit, tab_errors = st.tabs(
        ["Posted Summary", "Staged Queue Snapshot", "Audit Log", "Errors Log"]
    )
    with tab_posted:
        if summary.posted_df.empty:
            st.info("No posted vouchers recorded for the selected filters.")
        else:
            st.dataframe(
                summary.posted_df,
                width="stretch",
                hide_index=True,
                alt="Table of posted vouchers persisted in the database",
            )
            st.download_button(
                "Download Posted Summary (CSV)",
                data=summary.posted_df.to_csv(index=False).encode("utf-8"),
                file_name="posted_summary.csv",
                mime="text/csv",
                width="stretch",
                key=f"dl_posted_{current_user.role}",
            )

    with tab_staged:
        if summary.staged_df.empty:
            st.info("No staged vouchers match the selected filters.")
        else:
            st.dataframe(
                summary.staged_df,
                width="stretch",
                hide_index=True,
                alt="Table of staged, approved, rejected, posted, and failed queue items",
            )

    with tab_audit:
        if summary.audit_df.empty:
            st.info("No audit events match the selected filters.")
        else:
            st.dataframe(
                summary.audit_df,
                width="stretch",
                hide_index=True,
                alt="User-attributed audit log showing actor username, role, status, and timestamps",
            )
            st.download_button(
                "Download Audit Log (CSV)",
                data=summary.audit_df.to_csv(index=False).encode("utf-8"),
                file_name="audit_log.csv",
                mime="text/csv",
                width="stretch",
                key=f"dl_audit_{current_user.role}",
            )

    with tab_errors:
        if summary.errors_df.empty:
            st.success("No errors recorded for the selected filters.")
        else:
            st.dataframe(
                summary.errors_df,
                width="stretch",
                hide_index=True,
                alt="Table of recorded plain-language errors and suggested fixes",
            )
            st.download_button(
                "Download Error Log (CSV)",
                data=summary.errors_df.to_csv(index=False).encode("utf-8"),
                file_name="error_log.csv",
                mime="text/csv",
                width="stretch",
                key=f"dl_errors_{current_user.role}",
            )


def _render_preparer_core(
    *,
    current_user: User,
    company_name: str,
    edu_warnings: bool,
    conn: dict[str, Any],
    client: TallyClient | None,
    logger: AuditLogger,
    error_logger: ErrorLogger,
    staging: StagingService,
) -> None:
    uploaded = _render_upload_with_template(
        MODE_CORE,
        uploader_label="Upload core transactions file (.xlsx, .xls, or .csv)",
        allowed_types=["xlsx", "xls", "csv"],
        key="uploader_core",
    )
    if uploaded is None:
        return

    try:
        df = _load_uploaded_df(uploaded, dtype_cols={"ref_no": str})
    except Exception as exc:
        _show_friendly_error(
            exc,
            error_logger,
            source="FILE_UPLOAD",
            company=company_name,
            actor_username=current_user.username,
        )
        return

    report = validate_dataframe(
        df,
        allowed_voucher_types=CORE_VOUCHER_TYPES,
        educational_mode_warning=edu_warnings,
    )
    if report.file_errors:
        for err in report.file_errors:
            st.error(err)
        return

    preview_df = _build_core_preview_df(report, logger, company_name)
    pending_rows = [
        r for r in report.valid_rows if not logger.is_posted(r.ref_no, company=company_name)
    ]
    skipped_count = len(report.valid_rows) - len(pending_rows)

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total Rows", len(report.rows), border=True, height="stretch")
    c2.metric("Valid", len(report.valid_rows), border=True, height="stretch")
    c3.metric("Invalid", len(report.invalid_rows), border=True, height="stretch")
    c4.metric("Already Posted", skipped_count, border=True, height="stretch")
    c5.metric("Ready to Stage", len(pending_rows), border=True, height="stretch")

    master_plan = None
    if client is not None and conn["reachable"] and pending_rows:
        try:
            existing_ledgers = fetch_existing_ledgers(client)
            existing_groups = fetch_existing_groups(client)
            master_plan = build_master_sync_plan(pending_rows, existing_ledgers, existing_groups)
        except (TallyConnectionError, ValueError) as exc:
            _show_friendly_error(
                exc,
                error_logger,
                source="MASTERS_CHECK",
                company=company_name,
                actor_username=current_user.username,
            )

    tab_tx, tab_totals, tab_masters = st.tabs(
        ["Transactions Preview", "Totals by Voucher Type", "Masters Preview"]
    )
    with tab_tx:
        st.dataframe(
            preview_df,
            width="stretch",
            hide_index=True,
            alt="Preview of validated core voucher rows and readiness status",
        )
    with tab_totals:
        if pending_rows:
            totals_df = pd.DataFrame(
                [
                    {
                        "voucher_type": r.data["voucher_type"],
                        "amount": float(r.data["amount"]),
                    }
                    for r in pending_rows
                ]
            )
            grouped = totals_df.groupby("voucher_type", as_index=False).agg(
                count=("amount", "count"),
                total_amount=("amount", "sum"),
            )
            st.dataframe(
                grouped,
                width="stretch",
                hide_index=True,
                alt="Voucher counts and totals grouped by core voucher type",
            )
            st.write(f"**Grand Total (Pending):** ₹ {grouped['total_amount'].sum():,.2f}")
        else:
            st.info("No pending vouchers to summarize.")
    with tab_masters:
        if master_plan is None:
            st.info("Connect to TallyPrime to preview master ledger checks before staging.")
        else:
            st.write(f"**Master Sync Plan:** `{master_plan.summary()}`")
            master_df = pd.DataFrame(
                [
                    {
                        "Ledger": i.name,
                        "Group": i.group,
                        "Status": i.status,
                        "Details": i.reason,
                    }
                    for i in master_plan.items
                ]
            )
            st.dataframe(
                master_df,
                width="stretch",
                hide_index=True,
                alt="Master ledger check status against TallyPrime",
            )
            if master_plan.has_conflicts:
                st.error(
                    "Resolve all NEAR_DUPLICATE, INVALID_GROUP, or GROUP_CONFLICT items before staging."
                )

    st.divider()
    can_stage = (
        not report.invalid_rows
        and len(pending_rows) > 0
        and (master_plan is None or not master_plan.has_conflicts)
    )
    if report.invalid_rows:
        st.error("Fix invalid rows in the input file before staging.")
    elif not pending_rows:
        st.info("All valid rows have already been posted (idempotent skip).")

    if st.button(
        "Stage Vouchers for Approval",
        type="primary",
        width="stretch",
        disabled=not can_stage,
        key="stage_core_btn",
    ):
        try:
            archived = _archive_uploaded_bytes(logger, uploaded.name, uploaded.getvalue())
            items = [
                StagedVoucherInput(
                    company=company_name,
                    mode="CORE",
                    ref_no=row.ref_no,
                    voucher_type=str(row.data["voucher_type"]),
                    voucher_date=str(row.data["date"]),
                    amount=float(row.data["amount"]),
                    payload_json=row.data,
                    payload_xml=build_core_voucher_from_row(row),
                )
                for row in pending_rows
            ]
            staged = staging.stage_vouchers(items, actor=current_user)
            st.success(
                f"Staged {len(staged)} voucher(s) for approver review. Input archived to `{archived}`.",
                title="Staging complete",
            )
            st.dataframe(
                pd.DataFrame([asdict(s) for s in staged])[
                    ["id", "batch_id", "ref_no", "voucher_type", "voucher_date", "amount", "status", "staged_by"]
                ],
                width="stretch",
                hide_index=True,
                alt="Newly staged core vouchers awaiting approver review",
            )
        except (ValueError, AuthorizationError) as exc:
            _show_friendly_error(
                exc,
                error_logger,
                source="STAGE_CORE",
                company=company_name,
                actor_username=current_user.username,
            )


def _render_gst_validation_and_staging(
    *,
    df: pd.DataFrame,
    archive_sources: list[tuple[str, bytes]],
    gst_defaults: GSTDefaults,
    company_name: str,
    edu_warnings: bool,
    conn: dict[str, Any],
    client: TallyClient | None,
    logger: AuditLogger,
    error_logger: ErrorLogger,
    staging: StagingService,
    current_user: User,
    button_key: str,
    button_label: str,
) -> None:
    gst_report = validate_gst_dataframe(
        df,
        defaults=gst_defaults,
        educational_mode_warning=edu_warnings,
    )
    if gst_report.file_errors:
        for err in gst_report.file_errors:
            st.error(err)
        return

    preview_df = _build_gst_preview_df(gst_report, logger, company_name)
    pending_gst = [
        r for r in gst_report.valid_rows if not logger.is_posted(r.ref_no, company=company_name)
    ]
    skipped_count = len(gst_report.valid_rows) - len(pending_gst)

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total Vouchers", len(gst_report.rows), border=True, height="stretch")
    c2.metric("Valid", len(gst_report.valid_rows), border=True, height="stretch")
    c3.metric("Invalid", len(gst_report.invalid_rows), border=True, height="stretch")
    c4.metric("Already Posted", skipped_count, border=True, height="stretch")
    c5.metric("Ready to Stage", len(pending_gst), border=True, height="stretch")

    gst_master_items = None
    gst_master_blocked = False
    if client is not None and conn["reachable"] and pending_gst:
        try:
            existing_ledgers = fetch_existing_ledgers(client)
            gst_master_items = check_gst_masters(
                [r.invoice for r in pending_gst if r.invoice],
                existing_ledgers,
            )
            gst_master_blocked = any(i.status != "EXISTS" for i in gst_master_items)
        except (TallyConnectionError, ValueError) as exc:
            _show_friendly_error(
                exc,
                error_logger,
                source="MASTERS_CHECK",
                company=company_name,
                actor_username=current_user.username,
            )

    tab_tx, tab_totals, tab_masters = st.tabs(
        ["GST & Notes Preview", "Tax Totals Summary", "Ledger Check (No Auto-Create)"]
    )
    with tab_tx:
        st.dataframe(
            preview_df,
            width="stretch",
            hide_index=True,
            alt="Preview of validated GST invoices, item-level invoices, and Credit/Debit Notes",
        )
    with tab_totals:
        if pending_gst:
            totals_df = pd.DataFrame(
                [
                    {
                        "voucher_type": r.invoice.voucher_type,
                        "taxable": float(r.breakdown.taxable),
                        "cgst": float(r.breakdown.cgst),
                        "sgst": float(r.breakdown.sgst),
                        "igst": float(r.breakdown.igst),
                        "total": float(r.breakdown.total),
                    }
                    for r in pending_gst
                    if r.invoice is not None and r.breakdown is not None
                ]
            )
            grouped = totals_df.groupby("voucher_type", as_index=False).sum(numeric_only=True)
            st.dataframe(
                grouped,
                width="stretch",
                hide_index=True,
                alt="Taxable, CGST, SGST, IGST, and total amounts grouped by voucher type",
            )
            st.write(f"**Grand Total (Pending):** ₹ {grouped['total'].sum():,.2f}")
        else:
            st.info("No pending GST vouchers to summarize.")
    with tab_masters:
        if gst_master_items is None:
            st.info(
                "Connect to TallyPrime to verify GST, party, and base ledgers (auto-creation is disabled for GST ledgers)."
            )
        else:
            mdf = pd.DataFrame(
                [
                    {
                        "Ledger": i.ledger,
                        "Create Under Group": i.suggested_group,
                        "Status": i.status,
                        "Details": i.details,
                    }
                    for i in gst_master_items
                ]
            )
            st.dataframe(
                mdf,
                width="stretch",
                hide_index=True,
                alt="Verification of party, base, and GST ledgers without auto-creation",
            )
            if gst_master_blocked:
                st.error(
                    "One or more GST/Party/Base ledgers are MISSING or NEAR_DUPLICATE. "
                    "Create them in TallyPrime first (never auto-created)."
                )

    st.divider()
    can_stage = (
        not gst_report.invalid_rows
        and len(pending_gst) > 0
        and not gst_master_blocked
    )
    if gst_report.invalid_rows:
        st.error("Fix invalid GST / item-level / note rows before staging.")
    elif not pending_gst:
        st.info("All valid GST vouchers have already been posted (idempotent skip).")

    if st.button(
        button_label,
        type="primary",
        width="stretch",
        disabled=not can_stage,
        key=button_key,
    ):
        try:
            archived_paths = [
                str(_archive_uploaded_bytes(logger, fname, raw_bytes))
                for fname, raw_bytes in archive_sources
            ]
            items: list[StagedVoucherInput] = []
            for row in pending_gst:
                assert row.invoice is not None and row.breakdown is not None
                inv = row.invoice
                items.append(
                    StagedVoucherInput(
                        company=company_name,
                        mode=_gst_staging_mode(inv),
                        ref_no=inv.ref_no,
                        voucher_type=inv.voucher_type,
                        voucher_date=inv.date,
                        amount=float(row.breakdown.total),
                        payload_json=_gst_invoice_to_payload(inv),
                        payload_xml=build_gst_voucher_xml(inv),
                    )
                )
            staged = staging.stage_vouchers(items, actor=current_user)
            st.success(
                f"Staged {len(staged)} voucher(s) for approver review. Archived {len(archived_paths)} input file(s).",
                title="Staging complete",
            )
            st.dataframe(
                pd.DataFrame([asdict(s) for s in staged])[
                    ["id", "batch_id", "mode", "ref_no", "voucher_type", "voucher_date", "amount", "status", "staged_by"]
                ],
                width="stretch",
                hide_index=True,
                alt="Newly staged GST, item-level, and Credit/Debit Note vouchers awaiting approval",
            )
        except (ValueError, AuthorizationError) as exc:
            _show_friendly_error(
                exc,
                error_logger,
                source="STAGE_GST",
                company=company_name,
                actor_username=current_user.username,
            )


def _render_preparer_gst(
    *,
    current_user: User,
    company_name: str,
    edu_warnings: bool,
    gst_defaults: GSTDefaults,
    conn: dict[str, Any],
    client: TallyClient | None,
    logger: AuditLogger,
    error_logger: ErrorLogger,
    staging: StagingService,
) -> None:
    uploaded = _render_upload_with_template(
        MODE_GST,
        uploader_label="Upload GST, Item-Level GST, or Credit/Debit Note spreadsheet (.xlsx, .xls, or .csv)",
        allowed_types=["xlsx", "xls", "csv"],
        key="uploader_gst",
    )
    if uploaded is None:
        return

    try:
        df = _load_uploaded_df(
            uploaded,
            dtype_cols={"ref_no": str, "bill_name": str, "hsn_sac": str},
        )
    except Exception as exc:
        _show_friendly_error(
            exc,
            error_logger,
            source="FILE_UPLOAD",
            company=company_name,
            actor_username=current_user.username,
        )
        return

    _render_gst_validation_and_staging(
        df=df,
        archive_sources=[(uploaded.name, uploaded.getvalue())],
        gst_defaults=gst_defaults,
        company_name=company_name,
        edu_warnings=edu_warnings,
        conn=conn,
        client=client,
        logger=logger,
        error_logger=error_logger,
        staging=staging,
        current_user=current_user,
        button_key="stage_gst_btn",
        button_label="Stage GST Vouchers for Approval",
    )


def _render_preparer_pdf_batch(
    *,
    current_user: User,
    company_name: str,
    edu_warnings: bool,
    gst_defaults: GSTDefaults,
    conn: dict[str, Any],
    client: TallyClient | None,
    logger: AuditLogger,
    error_logger: ErrorLogger,
    staging: StagingService,
) -> None:
    ocr_options = ["auto", "builtin", "rapidocr", "tesseract", "easyocr"]
    default_idx = ocr_options.index(OCR_ENGINE) if OCR_ENGINE in ocr_options else 0
    ocr_engine = st.selectbox(
        "Local offline OCR engine",
        options=ocr_options,
        index=default_idx,
        key="pdf_ocr_engine",
        help="All OCR runs strictly locally with zero external API or network calls.",
    )
    uploaded_pdfs = st.file_uploader(
        "Upload one or more GST invoice PDFs (digital or scanned)",
        type=["pdf"],
        accept_multiple_files=True,
        key="uploader_pdf_batch",
        max_upload_size=MAX_UPLOAD_MB,
    )
    if not uploaded_pdfs:
        st.info(
            "Select one or more `.pdf` invoices. Digital PDFs extract directly; scanned/image PDFs "
            "run through the local offline OCR pipeline without sending data outside this machine."
        )
        return

    sources = [(f.name, f.getvalue()) for f in uploaded_pdfs]
    batch = extract_gst_invoices_batch(
        sources,
        company_name=company_name,
        ocr_engine=ocr_engine,
        error_logger=error_logger,
        actor_username=current_user.username,
    )

    m1, m2, m3 = st.columns(3)
    m1.metric("Total PDFs", batch.total, border=True, height="stretch")
    m2.metric("Extracted", batch.succeeded, border=True, height="stretch")
    m3.metric("Failed", batch.failed, border=True, height="stretch")

    status_rows = [
        {
            "filename": r.filename,
            "status": "OK" if r.ok else "FAILED",
            "method": r.extraction_method or "-",
            "ocr_engine": r.ocr_engine_used or "-",
            "warnings": " | ".join(r.warnings),
            "error": r.error.format_inline() if r.error else "",
        }
        for r in batch.results
    ]
    st.dataframe(
        pd.DataFrame(status_rows),
        width="stretch",
        hide_index=True,
        alt="Per-file PDF extraction and offline OCR status summary",
    )

    if batch.errors:
        for err_item in batch.errors:
            if err_item.error is not None:
                st.error(
                    f"**{err_item.filename}**: {err_item.error.message}\n\n"
                    f"**Suggested fix:** {err_item.error.suggested_fix}",
                    title=err_item.error.title,
                )

    if not batch.valid_rows:
        st.warning("No valid invoice rows were extracted from this PDF batch.")
        return

    st.info(
        "Review and edit extracted fields below before validation and staging.",
        title="Verify extracted PDF invoices",
    )
    edited_pdf_df = st.data_editor(
        pd.DataFrame(batch.valid_rows),
        width="stretch",
        hide_index=True,
        key="pdf_batch_editor",
        alt="Editable table of extracted GST invoice fields from the uploaded PDF batch",
        column_config={
            "voucher_type": st.column_config.SelectboxColumn(
                "Voucher Type",
                options=["Sales", "Purchase", "Credit Note", "Debit Note"],
            ),
            "gst_type": st.column_config.SelectboxColumn(
                "GST Type",
                options=["INTRA", "INTER", "EXEMPT"],
            ),
            "bill_ref_type": st.column_config.SelectboxColumn(
                "Bill Ref Type",
                options=["New Ref", "Agst Ref", "Advance", "On Account"],
            ),
        },
    )

    ok_filenames = {r.filename for r in batch.results if r.ok}
    archive_sources = [(fname, raw) for fname, raw in sources if fname in ok_filenames]

    _render_gst_validation_and_staging(
        df=edited_pdf_df,
        archive_sources=archive_sources,
        gst_defaults=gst_defaults,
        company_name=company_name,
        edu_warnings=edu_warnings,
        conn=conn,
        client=client,
        logger=logger,
        error_logger=error_logger,
        staging=staging,
        current_user=current_user,
        button_key="stage_pdf_batch_btn",
        button_label="Stage Extracted PDF Invoices for Approval",
    )


def _render_preparer_bank(
    *,
    current_user: User,
    company_name: str,
    edu_warnings: bool,
    conn: dict[str, Any],
    client: TallyClient | None,
    logger: AuditLogger,
    error_logger: ErrorLogger,
    staging: StagingService,
) -> None:
    uploaded = _render_upload_with_template(
        MODE_BANK,
        uploader_label="Upload bank statement (.xlsx, .xls, or .csv)",
        allowed_types=["xlsx", "xls", "csv"],
        key="uploader_bank",
    )
    if uploaded is None:
        return

    try:
        df = _load_uploaded_df(uploaded, dtype_cols={})
        df = auto_promote_bank_header(df)
    except Exception as exc:
        _show_friendly_error(
            exc,
            error_logger,
            source="FILE_UPLOAD",
            company=company_name,
            actor_username=current_user.username,
        )
        return

    saved_prefs = load_preferences(logger.audit_dir)
    st.subheader("Bank Account & Column Mapping")
    b1, b2 = st.columns(2)
    bank_ledger = b1.text_input("Bank account ledger in TallyPrime", value=saved_prefs.bank_ledger, key="bank_ledger_input")
    bank_group = b2.text_input("Bank parent group", value=saved_prefs.bank_group, key="bank_group_input")
    if bank_ledger != saved_prefs.bank_ledger or bank_group != saved_prefs.bank_group:
        save_preferences(
            UserPreferences(
                company_name=saved_prefs.company_name,
                bank_ledger=bank_ledger,
                bank_group=bank_group,
                output_cgst=saved_prefs.output_cgst,
                output_sgst=saved_prefs.output_sgst,
                output_igst=saved_prefs.output_igst,
                input_cgst=saved_prefs.input_cgst,
                input_sgst=saved_prefs.input_sgst,
                input_igst=saved_prefs.input_igst,
            ),
            audit_dir=logger.audit_dir,
        )

    detected = detect_bank_columns(list(df.columns))
    all_cols = list(df.columns)
    opt_cols = ["(None)"] + all_cols

    def _idx(col_list: list[str], target: str | None) -> int:
        return col_list.index(target) if target in col_list else 0

    with st.expander("Adjust auto-detected columns", expanded=True):
        mc1, mc2, mc3, mc4, mc5 = st.columns(5)
        date_col = mc1.selectbox("Date column", options=all_cols, index=_idx(all_cols, detected.date_col), key="bank_date_col")
        desc_col = mc2.selectbox("Description / narration", options=all_cols, index=_idx(all_cols, detected.desc_col), key="bank_desc_col")
        debit_col = mc3.selectbox("Withdrawal / debit", options=opt_cols, index=_idx(opt_cols, detected.debit_col), key="bank_debit_col")
        credit_col = mc4.selectbox("Deposit / credit", options=opt_cols, index=_idx(opt_cols, detected.credit_col), key="bank_credit_col")
        ref_col = mc5.selectbox("Ref / cheque no. (optional)", options=opt_cols, index=_idx(opt_cols, detected.ref_col), key="bank_ref_col")

    mapping = BankColumnMapping(
        date_col=date_col,
        desc_col=desc_col,
        debit_col="" if debit_col == "(None)" else debit_col,
        credit_col="" if credit_col == "(None)" else credit_col,
        ref_col=None if ref_col == "(None)" else ref_col,
    )

    rules_path = RULES_DIR / "ledger_rules.csv"
    try:
        rules = load_rules_csv(rules_path) if rules_path.exists() else []
    except Exception as exc:
        st.warning(f"Could not load {rules_path}: {exc}. Proceeding with manual review.")
        rules = []

    mapped_df = map_bank_statement(df, mapping, bank_ledger=bank_ledger, rules=rules, bank_group=bank_group)
    if mapped_df.empty:
        st.warning("No non-zero dated bank transactions found with the selected column mapping.")
        return

    tally_groups_set: set[str] = set()
    if client is not None and conn["reachable"]:
        try:
            tally_groups_set = fetch_existing_groups(client)
        except (TallyConnectionError, ValueError):
            tally_groups_set = set()
    group_options = sorted(tally_groups_set)

    mapped_df["already_posted"] = mapped_df["ref_no"].apply(
        lambda r: logger.is_posted(str(r), company=company_name)
    )
    mapped_df.loc[mapped_df["already_posted"], "include"] = False
    mapped_df.loc[mapped_df["already_posted"], "review_status"] = "ALREADY_POSTED"

    error_rows = mapped_df[mapped_df["review_status"] == "ERROR"]
    error_count = len(error_rows)

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Parsed Rows", len(mapped_df), border=True, height="stretch")
    m2.metric("Auto-Ready", int((mapped_df["review_status"] == "READY").sum()), border=True, height="stretch")
    m3.metric("Needs Review", int((mapped_df["review_status"] == "NEEDS_REVIEW").sum()), border=True, height="stretch")
    m4.metric("Errors", error_count, border=True, height="stretch")
    m5.metric("Already Posted", int(mapped_df["already_posted"].sum()), border=True, height="stretch")

    if error_count > 0:
        sample_errs = "; ".join(
            f"{r['date']} ({r['rule_source']})" for _, r in error_rows.head(5).iterrows()
        )
        st.error(
            f"{error_count} row(s) have unreadable amount values and were flagged as ERROR instead of being skipped: "
            f"{sample_errs}"
        )

    editor_cols = [
        "include",
        "review_status",
        "confidence",
        "ref_no",
        "date",
        "direction",
        "amount",
        "voucher_type",
        "counterparty_ledger",
        "counterparty_group",
        "narration",
        "rule_source",
    ]
    col_cfg: dict[str, Any] = {
        "include": st.column_config.CheckboxColumn("Include"),
        "voucher_type": st.column_config.SelectboxColumn(
            "Voucher Type", options=["Payment", "Receipt", "Contra", "Journal"]
        ),
    }
    if group_options:
        col_cfg["counterparty_group"] = st.column_config.SelectboxColumn(
            "Counterparty Group (Tally Exact)", options=group_options
        )

    edited_df = st.data_editor(
        mapped_df[editor_cols],
        width="stretch",
        hide_index=True,
        disabled=["review_status", "confidence", "ref_no", "date", "direction", "amount", "rule_source"],
        column_config=col_cfg,
        key="bank_statement_editor",
        alt="Editable bank statement mapping table for counterparty ledgers and groups",
    )

    vouchers_df = bank_review_df_to_vouchers_df(edited_df, bank_ledger=bank_ledger, bank_group=bank_group)

    with st.expander("Save a ledger correction as a reusable rule", expanded=False):
        rule_candidates = edited_df[
            edited_df["counterparty_ledger"].astype(str).str.strip().ne("")
            & edited_df["counterparty_group"].astype(str).str.strip().ne("")
        ]
        if rule_candidates.empty:
            st.caption("Edit a row's counterparty ledger and group above to save it as a rule.")
        else:
            options = list(range(len(rule_candidates)))
            pick = st.selectbox(
                "Pick a corrected row",
                options=options,
                format_func=lambda i: (
                    f"{rule_candidates.iloc[i]['date']} | {rule_candidates.iloc[i]['direction']} | "
                    f"{rule_candidates.iloc[i]['narration'][:45]} -> {rule_candidates.iloc[i]['counterparty_ledger']}"
                ),
                key="save_rule_row_pick",
            )
            chosen_row = rule_candidates.iloc[pick]
            default_kw = str(chosen_row["narration"]).strip()[:30]
            rule_kw = st.text_input("Keyword to match next time", value=default_kw, key="save_rule_kw")
            if st.button("Save Correction as Rule", key="save_rule_btn"):
                direction = str(chosen_row["direction"]).strip().upper()
                cp_ledger = str(chosen_row["counterparty_ledger"]).strip()
                cp_group = str(chosen_row["counterparty_group"]).strip()
                if direction == "WITHDRAWAL":
                    dr_l, dr_g, cr_l, cr_g = cp_ledger, cp_group, bank_ledger, bank_group
                else:
                    dr_l, dr_g, cr_l, cr_g = bank_ledger, bank_group, cp_ledger, cp_group
                try:
                    added = save_ledger_rule(
                        RULES_DIR / "ledger_rules.csv",
                        keyword=rule_kw,
                        voucher_type=str(chosen_row["voucher_type"]),
                        debit_ledger=dr_l,
                        debit_group=dr_g,
                        credit_ledger=cr_l,
                        credit_group=cr_g,
                        direction=direction,
                    )
                    if added:
                        st.success(f"Saved rule for `{rule_kw}` ({direction}) → `{cp_ledger}`.")
                    else:
                        st.info(f"A rule for `{rule_kw}` ({direction}) already exists.")
                except ValueError as exc:
                    st.error(str(exc))

    if vouchers_df.empty:
        st.info("Select at least one row (`Include`) above to validate and stage.")
        return

    auto_fixed: dict[str, str] = {}
    groups_arg = tally_groups_set or None
    for col in ("debit_group", "credit_group"):
        updated_vals = []
        for val in vouchers_df[col]:
            resolved, changed = resolve_group_name(str(val or ""), existing_groups=groups_arg)
            if changed:
                auto_fixed[str(val).strip()] = resolved
            updated_vals.append(resolved)
        vouchers_df[col] = updated_vals
    if auto_fixed:
        fixes_text = ", ".join(f"`{k}` → `{v}`" for k, v in sorted(auto_fixed.items()))
        st.info(f"Auto-normalized Tally group name(s): {fixes_text}")

    report = validate_dataframe(
        vouchers_df,
        allowed_voucher_types=CORE_VOUCHER_TYPES,
        educational_mode_warning=edu_warnings,
    )
    pending_bank = [
        r for r in report.valid_rows if not logger.is_posted(r.ref_no, company=company_name)
    ]

    bank_master_plan = None
    if client is not None and conn["reachable"] and pending_bank and not report.invalid_rows:
        try:
            existing_ledgers = fetch_existing_ledgers(client)
            existing_groups = fetch_existing_groups(client)
            bank_master_plan = build_master_sync_plan(pending_bank, existing_ledgers, existing_groups)
        except (TallyConnectionError, ValueError) as exc:
            _show_friendly_error(
                exc,
                error_logger,
                source="MASTERS_CHECK",
                company=company_name,
                actor_username=current_user.username,
            )

    tab_val, tab_masters = st.tabs(["Selected Vouchers Validation", "Masters Preview"])
    with tab_val:
        st.dataframe(
            _build_core_preview_df(report, logger, company_name),
            width="stretch",
            hide_index=True,
            alt="Validation preview of selected bank statement transactions",
        )
    with tab_masters:
        if bank_master_plan is None:
            st.info("Connect to TallyPrime with valid selected rows to inspect masters.")
        else:
            st.write(f"**Master Sync Plan:** `{bank_master_plan.summary()}`")
            st.dataframe(
                pd.DataFrame(
                    [
                        {"Ledger": i.name, "Group": i.group, "Status": i.status, "Details": i.reason}
                        for i in bank_master_plan.items
                    ]
                ),
                width="stretch",
                hide_index=True,
                alt="Bank statement master ledger check status",
            )
            if bank_master_plan.has_conflicts:
                st.error("Resolve all master conflicts before staging.")

    can_stage = (
        not report.invalid_rows
        and len(pending_bank) > 0
        and (bank_master_plan is None or not bank_master_plan.has_conflicts)
    )
    if report.invalid_rows:
        st.error("Some selected rows are missing a counterparty ledger/group or have validation errors.")

    if st.button(
        "Stage Bank Vouchers for Approval",
        type="primary",
        width="stretch",
        disabled=not can_stage,
        key="stage_bank_btn",
    ):
        try:
            archived = _archive_uploaded_bytes(logger, uploaded.name, uploaded.getvalue())
            items = [
                StagedVoucherInput(
                    company=company_name,
                    mode="BANK",
                    ref_no=row.ref_no,
                    voucher_type=str(row.data["voucher_type"]),
                    voucher_date=str(row.data["date"]),
                    amount=float(row.data["amount"]),
                    payload_json=row.data,
                    payload_xml=build_core_voucher_from_row(row),
                )
                for row in pending_bank
            ]
            staged = staging.stage_vouchers(items, actor=current_user)
            st.success(
                f"Staged {len(staged)} bank voucher(s) for approver review. Archived to `{archived}`.",
                title="Staging complete",
            )
        except (ValueError, AuthorizationError) as exc:
            _show_friendly_error(
                exc,
                error_logger,
                source="STAGE_BANK",
                company=company_name,
                actor_username=current_user.username,
            )


def _render_approver_view(
    *,
    current_user: User,
    company_name: str,
    conn: dict[str, Any],
    client: TallyClient | None,
    staging: StagingService,
    error_logger: ErrorLogger,
) -> None:
    st.subheader("Approval & Posting Queue")
    st.caption(
        "Review staged vouchers, inspect generated TallyPrime XML, approve or reject with notes, "
        "and post approved vouchers to TallyPrime."
    )

    f1, f2 = st.columns(2)
    status_filter = f1.segmented_control(
        "Queue status",
        options=["Active (STAGED & APPROVED)", "STAGED", "APPROVED", "ALL"],
        default="Active (STAGED & APPROVED)",
        key="approver_status_filter",
    )
    company_scope = f2.text_input(
        "Filter by company (leave blank for all)",
        value="",
        key="approver_company_filter",
    )
    comp_arg = company_scope.strip() or None

    if status_filter == "Active (STAGED & APPROVED)":
        items = staging.list_staged(status="STAGED", company=comp_arg) + staging.list_staged(
            status="APPROVED", company=comp_arg
        )
        items.sort(key=lambda item: item.id)
    elif status_filter in {"STAGED", "APPROVED"}:
        items = staging.list_staged(status=status_filter, company=comp_arg)
    else:
        items = staging.list_staged(company=comp_arg)

    staged_cnt = sum(1 for i in items if i.status == "STAGED")
    approved_cnt = sum(1 for i in items if i.status == "APPROVED")
    total_amt = sum(i.amount for i in items if i.status in {"STAGED", "APPROVED"})

    k1, k2, k3 = st.columns(3)
    k1.metric("Awaiting Review (STAGED)", staged_cnt, border=True, height="stretch")
    k2.metric("Ready to Post (APPROVED)", approved_cnt, border=True, height="stretch")
    k3.metric("Active Queue Total (INR)", f"₹ {total_amt:,.2f}", border=True, height="stretch")

    if not items:
        st.info("No vouchers found in the queue for the selected filter.")
        return

    queue_df = pd.DataFrame(
        [
            {
                "id": v.id,
                "batch_id": v.batch_id,
                "company": v.company,
                "mode": v.mode,
                "ref_no": v.ref_no,
                "voucher_type": v.voucher_type,
                "voucher_date": v.voucher_date,
                "amount": round(v.amount, 2),
                "status": v.status,
                "staged_by": v.staged_by,
                "staged_at": v.staged_at,
                "reviewed_by": v.reviewed_by,
                "review_note": v.review_note,
            }
            for v in items
        ]
    )
    st.dataframe(
        queue_df,
        width="stretch",
        hide_index=True,
        alt="Approval and posting queue showing staged and approved vouchers",
    )

    by_id = {v.id: v for v in items}
    selected_id = st.selectbox(
        "Select voucher to inspect or act on",
        options=[v.id for v in items],
        format_func=lambda vid: (
            f"#{vid} | {by_id[vid].ref_no} | {by_id[vid].voucher_type} | "
            f"₹{by_id[vid].amount:,.2f} | {by_id[vid].status}"
        ),
        key="approver_selected_id",
    )
    selected = by_id[selected_id]

    with st.expander(f"TallyPrime XML preview for {selected.ref_no} (#{selected.id})", expanded=False):
        st.code(selected.payload_xml or "(XML will be generated on post)", language="xml")

    review_note = st.text_input(
        "Review note (saved on approve or reject)",
        value="",
        key="approver_review_note",
    )

    b1, b2, b3 = st.columns(3)
    with b1:
        if st.button(
            "Approve Selected",
            type="primary",
            width="stretch",
            disabled=selected.status != "STAGED",
            key="approve_selected_btn",
        ):
            try:
                updated = staging.approve_voucher(
                    selected.id, actor=current_user, note=review_note
                )
                st.success(f"Approved voucher #{updated.id} ({updated.ref_no}).")
                st.rerun()
            except (ValueError, AuthorizationError) as exc:
                _show_friendly_error(
                    exc,
                    error_logger,
                    source="APPROVE_VOUCHER",
                    company=selected.company,
                    ref_no=selected.ref_no,
                    actor_username=current_user.username,
                )

    with b2:
        if st.button(
            "Reject Selected",
            width="stretch",
            disabled=selected.status not in {"STAGED", "APPROVED"},
            key="reject_selected_btn",
        ):
            try:
                updated = staging.reject_voucher(
                    selected.id, actor=current_user, note=review_note
                )
                st.warning(f"Rejected voucher #{updated.id} ({updated.ref_no}).")
                st.rerun()
            except (ValueError, AuthorizationError) as exc:
                _show_friendly_error(
                    exc,
                    error_logger,
                    source="REJECT_VOUCHER",
                    company=selected.company,
                    ref_no=selected.ref_no,
                    actor_username=current_user.username,
                )

    with b3:
        can_post_one = (
            selected.status == "APPROVED"
            and client is not None
            and bool(conn["reachable"])
        )
        if st.button(
            "Post Selected to TallyPrime",
            type="primary",
            width="stretch",
            disabled=not can_post_one,
            key="post_selected_btn",
        ):
            assert client is not None
            res = staging.post_approved_voucher(
                selected.id, actor=current_user, client=client
            )
            if res["status"] == "POSTED":
                st.success(f"Posted voucher #{selected.id} ({selected.ref_no}) to TallyPrime.")
                st.rerun()
            elif res["status"] == "SKIPPED":
                st.info(f"Skipped voucher #{selected.id} ({selected.ref_no}): {res.get('note', '')}")
            else:
                st.error(
                    res.get("error", f"Failed posting voucher #{selected.id}"),
                    title="Posting failed",
                )

    def _run_batch(targets: list[Any], *, retry: bool = False) -> list[dict[str, Any]]:
        assert client is not None
        progress = st.progress(0)
        outcomes: list[dict[str, Any]] = []
        total = max(len(targets), 1)
        for idx, item in enumerate(targets, start=1):
            if retry:
                res = staging.retry_failed_voucher(item["id"], actor=current_user, client=client)
                ref_no = item["ref_no"]
                vtype = item["voucher_type"]
                amt = item["amount"]
                vid = item["id"]
            else:
                res = staging.post_approved_voucher(item.id, actor=current_user, client=client)
                ref_no = item.ref_no
                vtype = item.voucher_type
                amt = item.amount
                vid = item.id
            status = str(res["status"])
            if status == "FAILED":
                friendly = explain_error(res.get("error") or "Unknown posting error")
                reason = friendly.title
                suggested_fix = friendly.suggested_fix
            elif status == "SKIPPED":
                reason = str(res.get("note") or "Already posted")
                suggested_fix = ""
            else:
                reason = "Posted to TallyPrime"
                suggested_fix = ""
            outcomes.append(
                {
                    "id": vid,
                    "ref_no": ref_no,
                    "voucher_type": vtype,
                    "amount": amt,
                    "status": status,
                    "reason": reason,
                    "suggested_fix": suggested_fix,
                }
            )
            progress.progress(idx / total)
        return outcomes

    approved_items = [v for v in items if v.status == "APPROVED"]
    st.divider()
    can_post_batch = bool(approved_items) and client is not None and bool(conn["reachable"])
    if st.button(
        f"Post All Approved Vouchers ({len(approved_items)})",
        type="primary",
        width="stretch",
        disabled=not can_post_batch,
        key="post_all_approved_btn",
    ):
        st.session_state["last_batch_results"] = _run_batch(approved_items, retry=False)

    last_results: list[dict[str, Any]] = st.session_state.get("last_batch_results", [])
    if last_results:
        posted_n = sum(1 for r in last_results if r["status"] == "POSTED")
        failed_rows = [r for r in last_results if r["status"] == "FAILED"]
        failed_n = len(failed_rows)
        skipped_n = sum(1 for r in last_results if r["status"] == "SKIPPED")

        summary_parts = [f"{posted_n} posted", f"{failed_n} failed"]
        if skipped_n:
            summary_parts.append(f"{skipped_n} skipped")
        headline = ", ".join(summary_parts)

        if failed_n:
            st.warning(f"**Result:** {headline}")
        else:
            st.success(f"**Result:** {headline}")

        st.dataframe(
            pd.DataFrame(last_results),
            width="stretch",
            hide_index=True,
            alt="Batch posting outcome with plain-English reasons and suggested fixes",
        )

        if failed_rows:
            can_retry = client is not None and bool(conn["reachable"])
            if st.button(
                f"Retry Failed Rows ({failed_n})",
                key="retry_failed_batch_btn",
                disabled=not can_retry,
            ):
                retried = _run_batch(failed_rows, retry=True)
                still_ok = [r for r in last_results if r["status"] != "FAILED"]
                st.session_state["last_batch_results"] = still_ok + retried
                st.rerun()

        if posted_n:
            st.info(
                "Reminder: Open TallyPrime → **Day Book** (`Alt+G` → `Day Book`) to verify "
                "your posted entries and totals."
            )


def _render_admin_view(
    *,
    current_user: User,
    auth: AuthManager,
    db: Database,
    audit_dir: Path,
    error_logger: ErrorLogger,
) -> None:
    st.subheader("User & Role Management")
    st.caption(
        "Create accounts, assign roles (`preparer`, `approver`, `admin`), toggle access, "
        "reset passwords, and run idempotent legacy audit migration."
    )

    try:
        users = auth.list_users(actor=current_user)
    except AuthorizationError as exc:
        _show_friendly_error(
            exc, error_logger, source="USER_ADMIN", actor_username=current_user.username
        )
        return

    users_df = pd.DataFrame(
        [
            {
                "id": u.id,
                "username": u.username,
                "display_name": u.display_name,
                "role": u.role,
                "active": u.is_active,
                "created_at": u.created_at,
                "updated_at": u.updated_at,
            }
            for u in users
        ]
    )
    st.dataframe(
        users_df,
        width="stretch",
        hide_index=True,
        alt="Registered user accounts, roles, and active status",
    )

    col_create, col_manage = st.columns(2)
    with col_create:
        st.markdown("#### Create New User")
        with st.form("admin_create_user_form"):
            new_username = st.text_input("Username", key="admin_create_username")
            new_display = st.text_input("Display name", key="admin_create_display")
            new_role = st.selectbox(
                "Role",
                options=sorted(VALID_ROLES),
                index=sorted(VALID_ROLES).index("preparer"),
                key="admin_create_role",
            )
            new_password = st.text_input(
                "Temporary password (min 8 chars)",
                type="password",
                key="admin_create_password",
            )
            create_sub = st.form_submit_button(
                "Create user", type="primary", width="stretch"
            )
        if create_sub:
            try:
                created = auth.create_user(
                    new_username,
                    new_password,
                    new_role,
                    display_name=new_display,
                    actor=current_user,
                )
                st.success(f"Created user `{created.username}` with role `{created.role}`.")
                st.rerun()
            except (AuthError, AuthorizationError) as exc:
                _show_friendly_error(
                    exc, error_logger, source="USER_ADMIN", actor_username=current_user.username
                )

    with col_manage:
        st.markdown("#### Update Existing User")
        usernames = [u.username for u in users]
        selected_username = st.selectbox(
            "Select user",
            options=usernames,
            key="admin_target_user",
        )
        target_user = next(u for u in users if u.username == selected_username)

        role_options = sorted(VALID_ROLES)
        target_role_idx = role_options.index(target_user.role)
        updated_role = st.selectbox(
            "Role",
            options=role_options,
            index=target_role_idx,
            key="admin_update_role_select",
        )
        u1, u2 = st.columns(2)
        with u1:
            if st.button("Update role", key="admin_update_role_btn", width="stretch"):
                try:
                    updated = auth.update_user_role(
                        target_user.username, updated_role, actor=current_user
                    )
                    st.success(f"Updated `{updated.username}` role to `{updated.role}`.")
                    st.rerun()
                except (AuthError, AuthorizationError) as exc:
                    _show_friendly_error(
                        exc, error_logger, source="USER_ADMIN", actor_username=current_user.username
                    )
        with u2:
            toggle_label = "Deactivate user" if target_user.is_active else "Activate user"
            if st.button(toggle_label, key="admin_toggle_active_btn", width="stretch"):
                try:
                    updated = auth.set_user_active(
                        target_user.username, not target_user.is_active, actor=current_user
                    )
                    state_txt = "activated" if updated.is_active else "deactivated"
                    st.success(f"User `{updated.username}` {state_txt}.")
                    st.rerun()
                except (AuthError, AuthorizationError) as exc:
                    _show_friendly_error(
                        exc, error_logger, source="USER_ADMIN", actor_username=current_user.username
                    )

        with st.form("admin_reset_pw_form"):
            reset_pw = st.text_input(
                "New password (min 8 chars)",
                type="password",
                key="admin_reset_password_input",
            )
            reset_sub = st.form_submit_button("Reset password", width="stretch")
        if reset_sub:
            try:
                auth.reset_password(target_user.username, reset_pw, actor=current_user)
                st.success(f"Password reset for `{target_user.username}`.")
            except (AuthError, AuthorizationError) as exc:
                _show_friendly_error(
                    exc, error_logger, source="USER_ADMIN", actor_username=current_user.username
                )

    st.divider()
    st.markdown("#### Legacy Audit Migration")
    st.caption(
        "Idempotently import existing `posted.json`, `audit.jsonl`, and `errors.jsonl` records into the unified database."
    )
    if st.button(
        "Run Legacy Migration",
        key="admin_run_migration_btn",
        width="stretch",
    ):
        report = migrate_legacy_audit_dir(audit_dir, db)
        st.success(
            f"Migration complete — posted: {report.posted_migrated}, "
            f"audit: {report.audit_migrated}, errors: {report.errors_migrated}, "
            f"skipped existing: {report.skipped_existing}."
        )


def _render_wizard_nav(step_index: int, can_next: bool, reason: str, next_label: str = "Next →") -> None:
    """Render Back / Next buttons for the guided wizard, explaining why Next is disabled."""
    c_back, c_next, c_msg = st.columns([1, 1, 4])
    if c_back.button("← Back", disabled=(step_index == 0), key=f"wiz_back_{step_index}", width="stretch"):
        st.session_state["wizard_step"] = max(0, step_index - 1)
        st.rerun()
    if c_next.button(next_label, type="primary", disabled=not can_next, key=f"wiz_next_{step_index}", width="stretch"):
        st.session_state["wizard_step"] = min(len(WIZARD_STEPS) - 1, step_index + 1)
        st.rerun()
    if not can_next and reason:
        c_msg.caption(f"🔒 {reason}")


def _render_guided_wizard(
    *,
    current_user: User,
    company_name: str,
    edu_warnings: bool,
    gst_defaults: GSTDefaults,
    client: TallyClient | None,
    setup_report: Any,
    logger: AuditLogger,
    error_logger: ErrorLogger,
) -> None:
    """Render the numbered 7-step guided flow: Connect → Choose type → Upload → Fix errors → Check ledgers → Approve → Result."""
    step = int(st.session_state.get("wizard_step", 0))
    step = max(0, min(step, len(WIZARD_STEPS) - 1))

    if st.session_state.get("practice_mode"):
        p_msg, p_btn = st.columns([4, 1], vertical_alignment="center")
        p_msg.info("🛡️ **Practice Mode Active** — Exploring with sample data. **Nothing will be posted to TallyPrime.**")
        if p_btn.button("Exit Practice Mode", key="exit_practice_btn", width="stretch"):
            for key in ("practice_mode", "wizard_df", "wizard_filename", "wizard_valid_items", "wizard_master_plan", "wizard_step"):
                st.session_state.pop(key, None)
            st.rerun()

    st.markdown(format_step_bar(step))
    st.divider()
    st.subheader(f"Step {step + 1} of {len(WIZARD_STEPS)}: {WIZARD_STEPS[step]}")

    tally_ok = bool(setup_report and setup_report.items and setup_report.items[0].ok)
    company_ok = bool(setup_report and len(setup_report.items) > 1 and setup_report.items[1].ok)

    if step == 0:
        if setup_report:
            for item in setup_report.items[:2]:
                icon = "✅" if item.ok else "❌"
                st.markdown(f"{icon} **{item.label}** — {item.detail}")
                if not item.ok and item.fix:
                    st.caption(f"Fix: {item.fix}")
        else:
            st.warning("Configure a valid TallyPrime URL in the sidebar to run the connection check.")
        gate = evaluate_step_gate(0, tally_reachable=tally_ok, company_open=company_ok)
        _render_wizard_nav(0, gate.can_next, gate.reason)

    elif step == 1:
        chosen = st.radio(
            "What do you want to import?",
            options=[MODE_CORE, MODE_GST, MODE_BANK],
            index=[MODE_CORE, MODE_GST, MODE_BANK].index(
                st.session_state.get("wizard_mode", MODE_CORE)
            ),
            key="wizard_mode_radio",
        )
        st.session_state["wizard_mode"] = chosen
        gate = evaluate_step_gate(1, voucher_mode=chosen)
        _render_wizard_nav(1, gate.can_next, gate.reason)

    elif step == 2:
        chosen = st.session_state.get("wizard_mode", MODE_CORE)
        allowed = ["xlsx", "xls", "csv", "pdf"] if chosen == MODE_GST else ["xlsx", "xls", "csv"]
        uploaded = _render_upload_with_template(
            chosen,
            uploader_label=f"Upload file for {chosen}",
            allowed_types=allowed,
            key="wizard_uploader",
        )
        row_count = 0
        if uploaded is not None:
            try:
                if uploaded.name.casefold().endswith(".pdf"):
                    df = pd.DataFrame([extract_gst_invoice_from_pdf(uploaded.getvalue(), company_name=company_name)])
                else:
                    dtype_cols = {"ref_no": str, "bill_name": str} if chosen == MODE_GST else ({"ref_no": str} if chosen == MODE_CORE else {})
                    df = _load_uploaded_df(uploaded, dtype_cols=dtype_cols)
                    if chosen == MODE_BANK:
                        df = auto_promote_bank_header(df)
                st.session_state["wizard_df"] = df
                st.session_state["wizard_filename"] = uploaded.name
                row_count = len(df)
                st.success(f"Loaded `{uploaded.name}` with {row_count} row(s).")
            except Exception as exc:
                _show_friendly_error(exc, error_logger, source="WIZARD_UPLOAD", company=company_name)
                st.session_state.pop("wizard_df", None)
        elif "wizard_df" in st.session_state:
            row_count = len(st.session_state["wizard_df"])
            st.info(f"Using `{st.session_state.get('wizard_filename', 'uploaded file')}` ({row_count} row(s)).")

        if st.button("Load Sample Demo Data (Safe Practice — No Posting)", key="wiz_load_demo_btn"):
            spec = _TEMPLATE_SPECS.get(chosen, _TEMPLATE_SPECS[MODE_CORE])
            sample_path: Path = spec["path"]
            if sample_path.exists():
                demo_df = pd.read_csv(sample_path, dtype={"ref_no": str, "bill_name": str} if chosen == MODE_GST else ({"ref_no": str} if chosen == MODE_CORE else {}))
                demo_df.columns = [str(c).strip().casefold() for c in demo_df.columns]
                if chosen == MODE_BANK:
                    demo_df = auto_promote_bank_header(demo_df)
                st.session_state["wizard_df"] = demo_df
                st.session_state["wizard_filename"] = f"[DEMO] {spec['filename']}"
                st.session_state["practice_mode"] = True
                st.session_state["wizard_step"] = 3
                st.rerun()
            else:
                st.error(f"Sample file not found: {sample_path}")

        gate = evaluate_step_gate(2, has_upload=("wizard_df" in st.session_state), row_count=row_count)
        _render_wizard_nav(2, gate.can_next, gate.reason)

    elif step == 3:
        chosen = st.session_state.get("wizard_mode", MODE_CORE)
        df = st.session_state.get("wizard_df")
        error_count = 0
        if df is None:
            error_count = 1
            st.warning("Go back to Step 3 and upload a file.")
        elif chosen == MODE_GST:
            gst_report = validate_gst_dataframe(df, defaults=gst_defaults, educational_mode_warning=edu_warnings)
            error_count = len(gst_report.file_errors) + len(gst_report.invalid_rows)
            if error_count > 0:
                st.error(f"Found {error_count} error(s). Edit the cells below directly—no need to re-upload.")
                edited = st.data_editor(df, width="stretch", hide_index=True, key="wizard_fix_gst_editor")
                if not edited.equals(df):
                    st.session_state["wizard_df"] = edited
                    st.rerun()
            st.dataframe(_build_gst_preview_df(gst_report, logger, company_name), width="stretch", hide_index=True)
            st.session_state["wizard_valid_items"] = [r for r in gst_report.valid_rows if not logger.is_posted(r.ref_no, company=company_name)]
        elif chosen == MODE_CORE:
            report = validate_dataframe(df, educational_mode_warning=edu_warnings)
            error_count = len(report.file_errors) + len(report.invalid_rows)
            if error_count > 0:
                st.error(f"Found {error_count} error(s). Edit the cells below directly—no need to re-upload.")
                edited = st.data_editor(df, width="stretch", hide_index=True, key="wizard_fix_core_editor")
                if not edited.equals(df):
                    st.session_state["wizard_df"] = edited
                    st.rerun()
            st.dataframe(_build_core_preview_df(report, logger, company_name), width="stretch", hide_index=True)
            st.session_state["wizard_valid_items"] = [r for r in report.valid_rows if not logger.is_posted(r.ref_no, company=company_name)]
        else:
            bank_ledger = st.text_input("Bank Account Ledger", value=st.session_state.get("wizard_bank_ledger", "HDFC Bank"))
            st.session_state["wizard_bank_ledger"] = bank_ledger
            rules = load_rules_csv(RULES_DIR / "ledger_rules.csv") if (RULES_DIR / "ledger_rules.csv").exists() else []
            mapping = detect_bank_columns(list(df.columns))
            mapped = map_bank_statement(df, mapping, bank_ledger=bank_ledger, rules=rules)
            error_count = int((mapped["review_status"] == "ERROR").sum()) if not mapped.empty else 1
            if error_count > 0:
                st.error(f"Found {error_count} error(s). Fix the bad amount(s) below directly—no need to re-upload.")
                edited = st.data_editor(df, width="stretch", hide_index=True, key="wizard_fix_bank_editor")
                if not edited.equals(df):
                    st.session_state["wizard_df"] = edited
                    st.rerun()
            st.dataframe(mapped, width="stretch", hide_index=True)
            st.session_state["wizard_valid_items"] = mapped

        gate = evaluate_step_gate(3, error_count=error_count)
        _render_wizard_nav(3, gate.can_next, gate.reason)

    elif step == 4:
        chosen = st.session_state.get("wizard_mode", MODE_CORE)
        ledgers_checked = False
        ledgers_ok = False
        issue_count = 0
        is_practice = bool(st.session_state.get("practice_mode"))
        if is_practice:
            ledgers_checked = True
            ledgers_ok = True
            st.info("Practice mode: previewing ledger check safely (no live Tally changes will be made).")
        elif client is None or not tally_ok or not company_ok:
            st.warning("Connect to TallyPrime with the correct company open to check ledgers.")
        else:
            try:
                existing_ledgers = fetch_existing_ledgers(client)
                existing_groups = fetch_existing_groups(client)
                ledgers_checked = True
                if chosen == MODE_GST:
                    items = check_gst_masters(
                        [r.invoice for r in st.session_state.get("wizard_valid_items", []) if r.invoice],
                        existing_ledgers,
                    )
                    issue_count = sum(1 for i in items if i.status != "EXISTS")
                    ledgers_ok = issue_count == 0
                    st.dataframe(
                        pd.DataFrame(
                            [
                                {
                                    "Ledger": i.ledger,
                                    "Create Under Group": i.suggested_group,
                                    "Status": i.status,
                                    "Details": i.details,
                                }
                                for i in items
                            ]
                        ),
                        width="stretch",
                        hide_index=True,
                    )
                elif chosen == MODE_CORE:
                    plan = build_master_sync_plan(st.session_state.get("wizard_valid_items", []), existing_ledgers, existing_groups)
                    issue_count = len(plan.conflicts)
                    ledgers_ok = not plan.has_conflicts
                    st.session_state["wizard_master_plan"] = plan
                    st.dataframe(pd.DataFrame([{"Ledger": i.name, "Group": i.group, "Status": i.status, "Details": i.reason} for i in plan.items]), width="stretch", hide_index=True)
                else:
                    ledgers_ok = True
                    st.success("Bank statement rows checked against TallyPrime groups.")
            except (TallyConnectionError, ValueError) as exc:
                _show_friendly_error(exc, error_logger, source="WIZARD_MASTERS", company=company_name)

        gate = evaluate_step_gate(4, ledgers_checked=ledgers_checked, ledgers_ok=ledgers_ok, ledger_issue_count=issue_count)
        _render_wizard_nav(4, gate.can_next, gate.reason)

    elif step == 5:
        is_practice = bool(st.session_state.get("practice_mode"))
        can_role_post = current_user.role in {"approver", "admin"}
        if is_practice:
            st.info("Practice mode is on — nothing will be posted to TallyPrime. You can preview the approval screen safely.")
            _render_wizard_nav(
                5,
                False,
                "Practice mode is on — click 'Exit Practice Mode' above to work with live data.",
                next_label="Post & Finish →",
            )
        else:
            if not can_role_post:
                st.warning("Your role (`preparer`) cannot post directly. Sign in as `approver` or `admin` to post.")
            approved = st.checkbox(
                f"I have reviewed the data and ledgers and approve posting to '{company_name}'.",
                value=False,
                disabled=not can_role_post,
                key="wizard_approve_cb",
            )
            gate = evaluate_step_gate(5, approved=(can_role_post and approved))
            _render_wizard_nav(5, gate.can_next, gate.reason, next_label="Post & Finish →")

    else:  # Step 6: Result
        st.success(f"Wizard complete for **{company_name}**! Use the workspace tabs to inspect posted vouchers and audit logs.")
        if st.button("Start Over", type="primary", key="wizard_reset_btn"):
            for key in ("wizard_step", "wizard_df", "wizard_filename", "wizard_valid_items", "wizard_master_plan"):
                st.session_state.pop(key, None)
            st.rerun()
        _render_wizard_nav(6, False, "Use 'Start Over' to process another batch.")


def _run_app() -> None:
    audit_dir = _resolve_audit_dir()
    db = Database.from_config(audit_dir=audit_dir)
    try:
        logger = AuditLogger(audit_dir=audit_dir, db=db)
        error_logger = ErrorLogger(audit_dir=audit_dir, db=db)
        auth = AuthManager(db=db, audit_logger=logger)
        staging = StagingService(db=db, audit_logger=logger, error_logger=error_logger)

        current_user = _render_auth_gate(auth, db, error_logger)

        st.title("TallyPrime Auto-Poster")
        st.caption(
            "Role-based accounting workflow: stage & validate → verify masters → "
            "approve → post balanced vouchers with full user-attributed audit logs."
        )

        with st.sidebar:
            st.markdown(f"**User:** `{current_user.username}` (`{current_user.role}`)")
            if current_user.display_name:
                st.caption(current_user.display_name)
            if st.button("Sign out", key="sign_out_btn", width="stretch"):
                st.session_state["auth_user"] = None
                st.session_state.pop("tally_conn", None)
                st.session_state.pop("tally_conn_url", None)
                st.rerun()

            st.divider()
            saved_prefs = load_preferences(audit_dir)
            st.header("TallyPrime connection")
            tally_url = st.text_input(
                "Gateway URL",
                value=os.getenv("TALLY_URL", TALLY_URL),
                key="tally_url_input",
            )
            company_name = st.text_input(
                "Company name (use a test company first)",
                value=saved_prefs.company_name,
                key="company_name_input",
            )
            edu_warnings = st.checkbox(
                "Warn on non-Educational-mode dates",
                value=True,
                key="edu_warnings_chk",
            )
            check_btn = st.button("Test connection", key="test_conn_btn", width="stretch")

            st.divider()
            st.header("Default GST ledger names")
            st.caption("Used when CSV/Excel/PDF does not specify tax ledgers.")
            gst_defaults = GSTDefaults(
                output_cgst=st.text_input("Sales CGST ledger", value=saved_prefs.output_cgst, key="def_out_cgst"),
                output_sgst=st.text_input("Sales SGST ledger", value=saved_prefs.output_sgst, key="def_out_sgst"),
                output_igst=st.text_input("Sales IGST ledger", value=saved_prefs.output_igst, key="def_out_igst"),
                input_cgst=st.text_input("Purchase CGST ledger", value=saved_prefs.input_cgst, key="def_in_cgst"),
                input_sgst=st.text_input("Purchase SGST ledger", value=saved_prefs.input_sgst, key="def_in_sgst"),
                input_igst=st.text_input("Purchase IGST ledger", value=saved_prefs.input_igst, key="def_in_igst"),
            )
            updated_prefs = UserPreferences(
                company_name=company_name,
                bank_ledger=saved_prefs.bank_ledger,
                bank_group=saved_prefs.bank_group,
                output_cgst=gst_defaults.output_cgst,
                output_sgst=gst_defaults.output_sgst,
                output_igst=gst_defaults.output_igst,
                input_cgst=gst_defaults.input_cgst,
                input_sgst=gst_defaults.input_sgst,
                input_igst=gst_defaults.input_igst,
            )
            if updated_prefs != saved_prefs:
                save_preferences(updated_prefs, audit_dir=audit_dir)

        client: TallyClient | None = None
        url_error = False
        try:
            client = TallyClient(url=tally_url, company=company_name)
        except ValueError as exc:
            url_error = True
            st.session_state["tally_conn"] = {
                "reachable": False,
                "status_code": None,
                "message": str(exc),
            }
            _show_friendly_error(
                exc,
                error_logger,
                source="TALLY_URL",
                company=company_name,
                actor_username=current_user.username,
            )

        if client is not None and (
            check_btn
            or "tally_conn" not in st.session_state
            or st.session_state.get("tally_conn_url") != tally_url
        ):
            st.session_state["tally_conn"] = client.check_connection()
            st.session_state["tally_conn_url"] = tally_url

        conn = st.session_state["tally_conn"]
        required_setup_ledgers = (
            "Cash",
            gst_defaults.output_cgst,
            gst_defaults.output_sgst,
            gst_defaults.output_igst,
            gst_defaults.input_cgst,
            gst_defaults.input_sgst,
            gst_defaults.input_igst,
        )
        setup_cache_key = (tally_url, company_name, required_setup_ledgers)
        if not url_error and client is not None:
            if check_btn or st.session_state.get("setup_check_key") != setup_cache_key:
                st.session_state["setup_check"] = run_setup_check(
                    client,
                    company_name,
                    required_ledgers=required_setup_ledgers,
                )
                st.session_state["setup_check_key"] = setup_cache_key
            setup_report = st.session_state["setup_check"]
            panel_title = (
                f"Setup Check — {setup_report.passed_count}/{len(setup_report.items)} Ready"
            )
            with st.expander(panel_title, expanded=not setup_report.all_ok):
                for item in setup_report.items:
                    icon = "✅" if item.ok else "❌"
                    line = f"{icon} **{item.label}** — {item.detail}"
                    if not item.ok and item.fix:
                        line += f"  \n&nbsp;&nbsp;&nbsp;&nbsp;**Fix:** {item.fix}"
                    st.markdown(line)
                if st.button("Re-run Setup Check", key="rerun_setup_check_btn"):
                    st.session_state["setup_check"] = run_setup_check(
                        client,
                        company_name,
                        required_ledgers=required_setup_ledgers,
                    )
                    st.rerun()
        elif not url_error and not conn["reachable"]:
            st.warning(
                f"TallyPrime not reachable at `{tally_url}` ({conn['message']}). "
                "You can still stage, review, and reconcile offline."
            )

        VIEW_WIZARD = "Guided Wizard"
        if current_user.role == "preparer":
            role_views = [VIEW_WIZARD, VIEW_PREPARE, VIEW_RECONCILE]
        elif current_user.role == "approver":
            role_views = [VIEW_WIZARD, VIEW_APPROVE, VIEW_RECONCILE]
        else:
            role_views = [VIEW_WIZARD, VIEW_ADMIN, VIEW_RECONCILE]

        active_view = st.segmented_control(
            "Workspace",
            options=role_views,
            default=role_views[0],
            key=f"workspace_view_{current_user.role}",
        ) or role_views[0]

        if active_view == VIEW_WIZARD:
            _render_guided_wizard(
                current_user=current_user,
                company_name=company_name,
                edu_warnings=edu_warnings,
                gst_defaults=gst_defaults,
                client=client,
                setup_report=st.session_state.get("setup_check"),
                logger=logger,
                error_logger=error_logger,
            )
        elif active_view == VIEW_RECONCILE:
            _render_reconciliation_dashboard(db, current_user)
        elif active_view == VIEW_PREPARE and current_user.role == "preparer":
            mode = (
                st.segmented_control(
                    "Preparation mode",
                    options=[MODE_CORE, MODE_GST, MODE_PDF_BATCH, MODE_BANK],
                    default=MODE_CORE,
                    key="preparer_mode",
                )
                or MODE_CORE
            )
            if mode == MODE_CORE:
                _render_preparer_core(
                    current_user=current_user,
                    company_name=company_name,
                    edu_warnings=edu_warnings,
                    conn=conn,
                    client=client,
                    logger=logger,
                    error_logger=error_logger,
                    staging=staging,
                )
            elif mode == MODE_GST:
                _render_preparer_gst(
                    current_user=current_user,
                    company_name=company_name,
                    edu_warnings=edu_warnings,
                    gst_defaults=gst_defaults,
                    conn=conn,
                    client=client,
                    logger=logger,
                    error_logger=error_logger,
                    staging=staging,
                )
            elif mode == MODE_PDF_BATCH:
                _render_preparer_pdf_batch(
                    current_user=current_user,
                    company_name=company_name,
                    edu_warnings=edu_warnings,
                    gst_defaults=gst_defaults,
                    conn=conn,
                    client=client,
                    logger=logger,
                    error_logger=error_logger,
                    staging=staging,
                )
            else:
                _render_preparer_bank(
                    current_user=current_user,
                    company_name=company_name,
                    edu_warnings=edu_warnings,
                    conn=conn,
                    client=client,
                    logger=logger,
                    error_logger=error_logger,
                    staging=staging,
                )
        elif active_view == VIEW_APPROVE and current_user.role == "approver":
            _render_approver_view(
                current_user=current_user,
                company_name=company_name,
                conn=conn,
                client=client,
                staging=staging,
                error_logger=error_logger,
            )
        elif active_view == VIEW_ADMIN and current_user.role == "admin":
            _render_admin_view(
                current_user=current_user,
                auth=auth,
                db=db,
                audit_dir=audit_dir,
                error_logger=error_logger,
            )
    finally:
        db.close()


_run_app()
