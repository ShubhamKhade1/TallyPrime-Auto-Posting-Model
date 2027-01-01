"""TallyPrime Auto-Poster — streamlined single-workflow Streamlit app.

Features:
- Startup Setup Check (Tally reachable, correct company open, required ledgers present).
- Saved preferences (company, bank ledger, default GST ledger names).
- Downloadable sample templates + one-line field hints beside every upload box.
- On-screen editing for bad rows (no re-upload needed).
- Four modes sharing the same preview -> one "Approve and post" button -> plain results:
  1. Guided Wizard (7-step flow with Safe Practice Mode demo)
  2. Core 2-Line Vouchers (Payment, Receipt, Journal, Contra)
  3. GST Invoices (Sales, Purchase, Credit/Debit Notes + digital PDF)
  4. Bank Statement Import (auto-detect headers, rules, group dropdown, save rule)
- Plain-English error explanations, retry failed rows, Day Book reminder, and audit logs.
"""

from __future__ import annotations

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
    MAX_UPLOAD_MB,
    RULES_DIR,
    SAMPLES_DIR,
    TALLY_COMPANY,
    TALLY_URL,
)
from src.backup import create_backup_zip, restore_backup_zip
from src.bank_parser import (
    BankColumnMapping,
    auto_promote_bank_header,
    bank_review_df_to_vouchers_df,
    detect_bank_columns,
    map_bank_statement,
)
from src.duplicate_check import fetch_tally_vouchers, find_possible_duplicates
from src.error_handler import ErrorLogger, explain_error
from src.gst_vouchers import (
    GSTDefaults,
    build_gst_voucher_xml,
    check_gst_masters,
    validate_gst_dataframe,
)
from src.logger import AuditLogger
from src.mapper import load_rules_csv
from src.masters import (
    build_master_sync_plan,
    create_missing_ledgers,
    fetch_existing_groups,
    fetch_existing_ledgers,
    resolve_group_name,
)
from src.pdf_extractor import (
    extract_bank_statement_from_pdf,
    extract_gst_invoices_from_pdf,
)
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
from src.setup_check import run_setup_check
from src.tally_client import TallyClient, TallyConnectionError
from src.validator import ValidationReport, validate_dataframe
from src.voucher_builder import CORE_VOUCHER_TYPES, build_core_voucher_from_row
from src.wizard import WIZARD_STEPS, evaluate_step_gate, format_step_bar

st.set_page_config(
    page_title="TallyPrime Auto-Poster",
    page_icon="📒",
    layout="wide",
)

MODE_WIZARD = "Guided Wizard"
MODE_CORE = "Core 2-Line Vouchers"
MODE_GST = "GST Invoices (Sales / Purchase)"
MODE_BANK = "Bank Statement Import"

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


def _archive_uploaded_bytes(logger: AuditLogger, filename: str, content: bytes) -> Path:
    suffix = Path(filename).suffix or ".csv"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    try:
        tmp.write(content)
        tmp.close()
        return logger.archive_input_file(tmp.name)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _show_friendly_error(
    raw_error: object,
    error_logger: ErrorLogger,
    *,
    source: str,
    company: str = "",
    ref_no: str = "",
    context: str = "",
) -> None:
    friendly = error_logger.record(
        raw_error,
        source=source,
        company=company,
        ref_no=ref_no,
        context=context,
    )
    st.error(
        f"**{friendly.title}**\n\n"
        f"{friendly.message}\n\n"
        f"**Suggested fix:** {friendly.suggested_fix}"
    )
    if friendly.raw_error:
        with st.expander("Technical details (for developers)"):
            st.code(friendly.raw_error, language="text")


def _render_upload_with_template(
    mode_label: str,
    *,
    uploader_label: str,
    allowed_types: list[str],
    key: str,
) -> Any:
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


def _build_core_preview_df(report: ValidationReport, logger: AuditLogger, company: str) -> pd.DataFrame:
    records = []
    for row in report.rows:
        if not row.is_valid:
            status = "INVALID"
        elif logger.is_posted(row.ref_no, company=company):
            status = "SKIP (Already Posted)"
        else:
            status = "PENDING"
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


def _build_gst_preview_df(report: Any, logger: AuditLogger, company: str) -> pd.DataFrame:
    records = []
    for row in report.rows:
        if not row.is_valid:
            status = "INVALID"
        elif logger.is_posted(row.ref_no, company=company):
            status = "SKIP (Already Posted)"
        else:
            status = "PENDING"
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


def _render_audit_tab(logger: AuditLogger, error_logger: ErrorLogger) -> None:
    st.markdown("#### Posting Audit Log")
    events = logger.read_events()
    if not events:
        st.info("No audit log entries recorded yet.")
    else:
        audit_df = pd.DataFrame(
            [
                {
                    "timestamp": e.get("timestamp", ""),
                    "company": e.get("company", ""),
                    "ref_no": e.get("ref_no", ""),
                    "voucher_type": e.get("voucher_type", ""),
                    "status": e.get("status", ""),
                    "created": e.get("created", 0),
                    "errors": e.get("errors", 0),
                    "note": e.get("note", "") or "; ".join(e.get("line_errors", [])),
                }
                for e in reversed(events)
            ]
        )
        st.dataframe(audit_df, width="stretch", hide_index=True)

    st.markdown("#### Recorded Errors & Suggested Fixes")
    err_events = error_logger.read_events()
    if not err_events:
        st.success("No errors recorded.")
    else:
        err_df = pd.DataFrame(
            [
                {
                    "timestamp": e.get("timestamp", ""),
                    "source": e.get("source", ""),
                    "ref_no": e.get("ref_no", ""),
                    "issue": e.get("title", ""),
                    "suggested_fix": e.get("suggested_fix", ""),
                    "technical_error": e.get("raw_error", ""),
                }
                for e in reversed(err_events)
            ]
        )
        st.dataframe(err_df, width="stretch", hide_index=True)
        st.download_button(
            "Download Error Log (CSV)",
            data=err_df.to_csv(index=False).encode("utf-8"),
            file_name="error_log.csv",
            mime="text/csv",
        )


def _post_voucher_items(
    *,
    items: list[tuple[str, str, float, str]],
    client: TallyClient,
    company_name: str,
    logger: AuditLogger,
    error_logger: ErrorLogger,
    source: str,
) -> list[dict[str, Any]]:
    """Post a list of `(ref_no, voucher_type, amount, xml)` tuples directly to TallyPrime."""
    progress = st.progress(0)
    results: list[dict[str, Any]] = []
    total = max(len(items), 1)
    for idx, (ref_no, vtype, amount, xml) in enumerate(items, start=1):
        try:
            resp = client.import_data("Vouchers", xml)
            status = "POSTED" if resp.posted else "FAILED"
            logger.record(
                ref_no=ref_no,
                voucher_type=vtype,
                status=status,
                company=company_name,
                payload_xml=xml,
                response=resp,
                amount=amount,
            )
            if resp.posted:
                results.append(
                    {
                        "ref_no": ref_no,
                        "voucher_type": vtype,
                        "amount": amount,
                        "status": "POSTED",
                        "reason": "Posted to TallyPrime",
                        "suggested_fix": "",
                        "_xml": xml,
                    }
                )
            else:
                raw_msg = "; ".join(resp.line_errors) if resp.line_errors else resp.summary()
                friendly = error_logger.record(raw_msg, source=source, company=company_name, ref_no=ref_no)
                results.append(
                    {
                        "ref_no": ref_no,
                        "voucher_type": vtype,
                        "amount": amount,
                        "status": "FAILED",
                        "reason": friendly.title,
                        "suggested_fix": friendly.suggested_fix,
                        "_xml": xml,
                    }
                )
        except Exception as exc:
            logger.record(ref_no=ref_no, voucher_type=vtype, status="FAILED", company=company_name, note=str(exc), amount=amount)
            friendly = error_logger.record(exc, source=source, company=company_name, ref_no=ref_no)
            results.append(
                {
                    "ref_no": ref_no,
                    "voucher_type": vtype,
                    "amount": amount,
                    "status": "FAILED",
                    "reason": friendly.title,
                    "suggested_fix": friendly.suggested_fix,
                    "_xml": xml,
                }
            )
        progress.progress(idx / total)
    return results


def _render_posting_summary(rows: list[dict[str, Any]], title: str = "Summary before approval") -> None:
    """Display counts and totals grouped by voucher type right before the Approve and post button."""
    if not rows:
        return
    st.markdown(f"#### {title}")
    sdf = pd.DataFrame(rows)
    grouped = sdf.groupby("voucher_type", as_index=False).agg(
        count=("amount", "count"),
        total_amount=("amount", "sum"),
    )
    m1, m2 = st.columns(2)
    m1.metric("Vouchers to post", int(grouped["count"].sum()), border=True)
    m2.metric("Total amount", f"₹ {grouped['total_amount'].sum():,.2f}", border=True)
    st.dataframe(grouped, width="stretch", hide_index=True)


def _render_plain_results(
    *,
    state_key: str,
    client: TallyClient | None,
    reachable: bool,
    company_name: str,
    logger: AuditLogger,
    error_logger: ErrorLogger,
    source: str,
) -> None:
    """Display plain summary ('X posted, Y failed'), reasons, retry button, CSV export, and Day Book reminder."""
    last_results: list[dict[str, Any]] = st.session_state.get(state_key, [])
    if not last_results:
        return

    posted_n = sum(1 for r in last_results if r["status"] == "POSTED")
    failed_rows = [r for r in last_results if r["status"] == "FAILED"]
    failed_n = len(failed_rows)
    headline = f"{posted_n} posted, {failed_n} failed"

    if failed_n:
        st.warning(f"**Result:** {headline}")
    else:
        st.success(f"**Result:** {headline}")

    display_df = pd.DataFrame(
        [{k: v for k, v in r.items() if not k.startswith("_")} for r in last_results]
    )
    st.dataframe(display_df, width="stretch", hide_index=True)

    c1, c2 = st.columns(2)
    c1.download_button(
        "Download Result Report (CSV)",
        data=display_df.to_csv(index=False).encode("utf-8"),
        file_name="posting_results.csv",
        mime="text/csv",
        key=f"dl_res_{state_key}",
        width="stretch",
    )
    if failed_rows:
        if c2.button(
            f"Retry Failed Rows ({failed_n})",
            key=f"retry_{state_key}",
            disabled=not (client is not None and reachable),
            width="stretch",
        ):
            assert client is not None
            retry_payloads = [
                (r["ref_no"], r["voucher_type"], float(r["amount"]), r["_xml"])
                for r in failed_rows
                if r.get("_xml")
            ]
            retried = _post_voucher_items(
                items=retry_payloads,
                client=client,
                company_name=company_name,
                logger=logger,
                error_logger=error_logger,
                source=source,
            )
            kept = [r for r in last_results if r["status"] != "FAILED"]
            st.session_state[state_key] = kept + retried
            st.rerun()

    if posted_n:
        st.info(
            "Reminder: Open TallyPrime → **Day Book** (`Alt+G` → `Day Book`) to verify "
            "your posted entries and totals."
        )


def _render_core_mode(
    *,
    company_name: str,
    edu_warnings: bool,
    conn: dict[str, Any],
    client: TallyClient | None,
    logger: AuditLogger,
    error_logger: ErrorLogger,
) -> None:
    uploaded = _render_upload_with_template(
        MODE_CORE,
        uploader_label="Upload core transactions file (.xlsx, .xls, or .csv)",
        allowed_types=["xlsx", "xls", "csv"],
        key="uploader_core",
    )
    if uploaded is None:
        return

    file_sig = f"core_{uploaded.name}_{uploaded.size}"
    if st.session_state.get("core_df_sig") != file_sig:
        try:
            st.session_state["core_df"] = _load_uploaded_df(uploaded, dtype_cols={"ref_no": str})
            st.session_state["core_df_sig"] = file_sig
        except Exception as exc:
            _show_friendly_error(exc, error_logger, source="FILE_UPLOAD", company=company_name)
            return

    df = st.session_state["core_df"]
    report = validate_dataframe(df, allowed_voucher_types=CORE_VOUCHER_TYPES, educational_mode_warning=edu_warnings)
    if report.file_errors:
        for err in report.file_errors:
            _show_friendly_error(err, error_logger, source="VALIDATION_CORE", company=company_name)
        return

    if report.invalid_rows:
        st.error(f"Found {len(report.invalid_rows)} row error(s). Edit cells directly below—no need to re-upload.")
        edited = st.data_editor(df, width="stretch", hide_index=True, key="core_fix_editor")
        if not edited.equals(df):
            st.session_state["core_df"] = edited
            st.rerun()

    pending_rows = [r for r in report.valid_rows if not logger.is_posted(r.ref_no, company=company_name)]
    skipped = len(report.valid_rows) - len(pending_rows)

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total Rows", len(report.rows), border=True)
    c2.metric("Valid", len(report.valid_rows), border=True)
    c3.metric("Invalid", len(report.invalid_rows), border=True)
    c4.metric("Already Posted", skipped, border=True)
    c5.metric("Pending to Post", len(pending_rows), border=True)

    master_plan = None
    if client is not None and conn["reachable"] and pending_rows and not report.invalid_rows:
        try:
            existing_ledgers = fetch_existing_ledgers(client)
            existing_groups = fetch_existing_groups(client)
            master_plan = build_master_sync_plan(pending_rows, existing_ledgers, existing_groups)
        except (TallyConnectionError, ValueError) as exc:
            _show_friendly_error(exc, error_logger, source="MASTERS_CHECK", company=company_name)

    tab_tx, tab_masters, tab_audit = st.tabs(["Preview", "Masters Preview", "Audit & Error Log"])
    with tab_tx:
        st.dataframe(_build_core_preview_df(report, logger, company_name), width="stretch", hide_index=True)
    with tab_masters:
        if master_plan is None:
            st.info("Connect to TallyPrime with pending valid rows to inspect masters.")
        else:
            st.write(f"**Master Sync Plan:** `{master_plan.summary()}`")
            st.dataframe(
                pd.DataFrame(
                    [{"Ledger": i.name, "Group": i.group, "Status": i.status, "Details": i.reason} for i in master_plan.items]
                ),
                width="stretch",
                hide_index=True,
            )
            if master_plan.has_conflicts:
                st.error("Resolve all master conflicts before posting.")
    with tab_audit:
        _render_audit_tab(logger, error_logger)

    st.divider()
    if client is not None and conn["reachable"] and pending_rows:
        try:
            dates = [str(r.data["date"]) for r in pending_rows]
            existing_vchs = fetch_tally_vouchers(client, min(dates), max(dates))
            cands = [
                (r.ref_no, str(r.data["date"]), float(r.data["amount"]), (str(r.data["debit_ledger"]), str(r.data["credit_ledger"])))
                for r in pending_rows
            ]
            dups = find_possible_duplicates(cands, existing_vchs)
            if dups:
                dup_lines = "; ".join(
                    f"`{d.ref_no}` ({d.date}, ₹{d.amount:,.2f}, `{d.matched_ledger}`)"
                    for d in dups[:5]
                )
                st.warning(
                    f"⚠️ **Possible duplicate(s) already in TallyPrime ({len(dups)}):** {dup_lines}. "
                    "Verify in Day Book before posting."
                )
        except (TallyConnectionError, ValueError):
            pass
    can_post = (
        client is not None
        and bool(conn["reachable"])
        and not report.invalid_rows
        and len(pending_rows) > 0
        and master_plan is not None
        and not master_plan.has_conflicts
    )
    _render_posting_summary(
        [{"voucher_type": str(r.data["voucher_type"]), "amount": float(r.data["amount"])} for r in pending_rows]
    )
    if st.button(
        f"Approve and post ({len(pending_rows)})",
        type="primary",
        width="stretch",
        disabled=not can_post,
        key="core_approve_post_btn",
    ):
        assert client is not None and master_plan is not None
        _archive_uploaded_bytes(logger, uploaded.name, uploaded.getvalue())
        if master_plan.to_create:
            with st.spinner(f"Creating {len(master_plan.to_create)} missing ledger(s)..."):
                for item, resp in create_missing_ledgers(client, master_plan):
                    if not resp.ok:
                        _show_friendly_error(
                            f"Failed creating ledger '{item.name}': {resp.summary()}",
                            error_logger,
                            source="CREATE_LEDGER",
                            company=company_name,
                        )
                        return
        payloads = [
            (r.ref_no, str(r.data["voucher_type"]), float(r.data["amount"]), build_core_voucher_from_row(r))
            for r in pending_rows
        ]
        st.session_state["core_last_results"] = _post_voucher_items(
            items=payloads,
            client=client,
            company_name=company_name,
            logger=logger,
            error_logger=error_logger,
            source="POST_VOUCHER",
        )

    _render_plain_results(
        state_key="core_last_results",
        client=client,
        reachable=bool(conn["reachable"]),
        company_name=company_name,
        logger=logger,
        error_logger=error_logger,
        source="POST_VOUCHER",
    )


def _render_gst_mode(
    *,
    company_name: str,
    edu_warnings: bool,
    gst_defaults: GSTDefaults,
    conn: dict[str, Any],
    client: TallyClient | None,
    logger: AuditLogger,
    error_logger: ErrorLogger,
) -> None:
    uploaded = _render_upload_with_template(
        MODE_GST,
        uploader_label="Upload GST invoices (.xlsx, .xls, .csv, or digital .pdf)",
        allowed_types=["xlsx", "xls", "csv", "pdf"],
        key="uploader_gst",
    )
    if uploaded is None:
        return

    file_sig = f"gst_{uploaded.name}_{uploaded.size}"
    if st.session_state.get("gst_df_sig") != file_sig:
        try:
            if uploaded.name.casefold().endswith(".pdf"):
                rows = extract_gst_invoices_from_pdf(uploaded.getvalue(), company_name=company_name)
                st.session_state["gst_df"] = pd.DataFrame(rows)
            else:
                st.session_state["gst_df"] = _load_uploaded_df(uploaded, dtype_cols={"ref_no": str, "bill_name": str})
            st.session_state["gst_df_sig"] = file_sig
        except Exception as exc:
            _show_friendly_error(exc, error_logger, source="FILE_UPLOAD", company=company_name)
            return

    df = st.session_state["gst_df"]
    if uploaded.name.casefold().endswith(".pdf"):
        st.info("Digital PDF extracted below. Verify and edit any field before approving and posting.")
        edited_pdf = st.data_editor(df, width="stretch", hide_index=True, key="gst_pdf_edit")
        if not edited_pdf.equals(df):
            st.session_state["gst_df"] = edited_pdf
            st.rerun()

    gst_report = validate_gst_dataframe(df, defaults=gst_defaults, educational_mode_warning=edu_warnings)
    if gst_report.file_errors:
        for err in gst_report.file_errors:
            _show_friendly_error(err, error_logger, source="VALIDATION_GST", company=company_name)
        return

    if gst_report.invalid_rows:
        st.error(f"Found {len(gst_report.invalid_rows)} row error(s). Edit cells directly below—no need to re-upload.")
        edited = st.data_editor(df, width="stretch", hide_index=True, key="gst_fix_editor")
        if not edited.equals(df):
            st.session_state["gst_df"] = edited
            st.rerun()

    pending_gst = [r for r in gst_report.valid_rows if not logger.is_posted(r.ref_no, company=company_name)]
    skipped = len(gst_report.valid_rows) - len(pending_gst)

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total Invoices", len(gst_report.rows), border=True)
    c2.metric("Valid", len(gst_report.valid_rows), border=True)
    c3.metric("Invalid", len(gst_report.invalid_rows), border=True)
    c4.metric("Already Posted", skipped, border=True)
    c5.metric("Pending to Post", len(pending_gst), border=True)

    gst_master_items = None
    gst_blocked = False
    if client is not None and conn["reachable"] and pending_gst and not gst_report.invalid_rows:
        try:
            existing_ledgers = fetch_existing_ledgers(client)
            gst_master_items = check_gst_masters(
                [r.invoice for r in pending_gst if r.invoice is not None],
                existing_ledgers,
            )
            gst_blocked = any(i.status != "EXISTS" for i in gst_master_items)
        except (TallyConnectionError, ValueError) as exc:
            _show_friendly_error(exc, error_logger, source="MASTERS_CHECK", company=company_name)

    tab_tx, tab_totals, tab_masters, tab_audit = st.tabs(
        ["Preview", "Tax Totals", "Ledger Check (No Auto-Create)", "Audit & Error Log"]
    )
    with tab_tx:
        st.dataframe(_build_gst_preview_df(gst_report, logger, company_name), width="stretch", hide_index=True)
    with tab_totals:
        if pending_gst:
            tdf = pd.DataFrame(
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
            grouped = tdf.groupby("voucher_type", as_index=False).sum(numeric_only=True)
            st.dataframe(grouped, width="stretch", hide_index=True)
            st.write(f"**Grand Total (Pending):** ₹ {grouped['total'].sum():,.2f}")
        else:
            st.info("No pending GST invoices.")
    with tab_masters:
        if gst_master_items is None:
            st.info("Connect to TallyPrime to verify GST, party, and base ledgers.")
        else:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Ledger": i.ledger,
                            "Create Under Group": i.suggested_group,
                            "Status": i.status,
                            "Details": i.details,
                        }
                        for i in gst_master_items
                    ]
                ),
                width="stretch",
                hide_index=True,
            )
            if gst_blocked:
                st.error("Create missing GST/Party/Base ledgers in TallyPrime (under the exact group shown above) before posting.")
    with tab_audit:
        _render_audit_tab(logger, error_logger)

    st.divider()
    can_post = (
        client is not None
        and bool(conn["reachable"])
        and not gst_report.invalid_rows
        and len(pending_gst) > 0
        and gst_master_items is not None
        and not gst_blocked
    )
    _render_posting_summary(
        [
            {"voucher_type": r.invoice.voucher_type, "amount": float(r.breakdown.total)}
            for r in pending_gst
            if r.invoice is not None and r.breakdown is not None
        ]
    )
    if st.button(
        f"Approve and post ({len(pending_gst)})",
        type="primary",
        width="stretch",
        disabled=not can_post,
        key="gst_approve_post_btn",
    ):
        assert client is not None
        _archive_uploaded_bytes(logger, uploaded.name, uploaded.getvalue())
        payloads = [
            (
                r.invoice.ref_no,
                r.invoice.voucher_type,
                float(r.breakdown.total),
                build_gst_voucher_xml(r.invoice),
            )
            for r in pending_gst
            if r.invoice is not None and r.breakdown is not None
        ]
        st.session_state["gst_last_results"] = _post_voucher_items(
            items=payloads,
            client=client,
            company_name=company_name,
            logger=logger,
            error_logger=error_logger,
            source="POST_GST",
        )

    _render_plain_results(
        state_key="gst_last_results",
        client=client,
        reachable=bool(conn["reachable"]),
        company_name=company_name,
        logger=logger,
        error_logger=error_logger,
        source="POST_GST",
    )


def _render_bank_mode(
    *,
    company_name: str,
    edu_warnings: bool,
    conn: dict[str, Any],
    client: TallyClient | None,
    logger: AuditLogger,
    error_logger: ErrorLogger,
) -> None:
    saved_draft = load_bank_draft(logger.audit_dir)
    if saved_draft is not None and not st.session_state.get("resumed_bank_draft"):
        dc1, dc2, dc3 = st.columns([4, 1.1, 1.1], vertical_alignment="center")
        dc1.info(
            f"Saved draft available: **`{saved_draft.get('filename', 'bank statement')}`** "
            f"({len(saved_draft.get('rows', []))} row(s), saved `{saved_draft.get('saved_at', '')}`)."
        )
        if dc2.button("Resume draft", key="resume_bank_draft_btn", type="primary", width="stretch"):
            st.session_state["resumed_bank_draft"] = True
            st.session_state["bank_bulk_edits"] = {
                str(r["ref_no"]): {
                    "counterparty_ledger": r.get("counterparty_ledger", ""),
                    "counterparty_group": r.get("counterparty_group", ""),
                    "voucher_type": r.get("voucher_type", "Payment"),
                    "include": bool(r.get("include", False)),
                }
                for r in saved_draft.get("rows", [])
                if r.get("ref_no")
            }
            st.session_state["bank_resumed_rows"] = saved_draft.get("rows", [])
            st.session_state["bank_resumed_filename"] = saved_draft.get("filename", "resumed_draft.csv")
            st.session_state["bank_resumed_ledger"] = saved_draft.get("bank_ledger", "")
            st.session_state["bank_resumed_group"] = saved_draft.get("bank_group", "Bank Accounts")
            st.session_state["bank_editor_ver"] = int(st.session_state.get("bank_editor_ver", 0)) + 1
            st.rerun()
        if dc3.button("Discard draft", key="discard_bank_draft_btn", width="stretch"):
            clear_bank_draft(logger.audit_dir)
            st.session_state.pop("resumed_bank_draft", None)
            st.session_state.pop("bank_resumed_rows", None)
            st.rerun()

    uploaded = _render_upload_with_template(
        MODE_BANK,
        uploader_label="Upload bank statement (.xlsx, .xls, .csv, or .pdf)",
        allowed_types=["xlsx", "xls", "csv", "pdf"],
        key="uploader_bank",
    )
    resumed_mode = bool(st.session_state.get("resumed_bank_draft")) and uploaded is None
    if uploaded is None and not resumed_mode:
        return

    if resumed_mode:
        df = pd.DataFrame()
        source_filename = str(st.session_state.get("bank_resumed_filename", "resumed_draft.csv"))
    else:
        source_filename = uploaded.name
        try:
            if uploaded.name.casefold().endswith(".pdf"):
                df = extract_bank_statement_from_pdf(uploaded.getvalue())
                st.info(f"Extracted {len(df)} transaction row(s) from PDF `{uploaded.name}`. Please verify every row below before posting.")
            else:
                df = auto_promote_bank_header(_load_uploaded_df(uploaded, dtype_cols={}))
        except Exception as exc:
            _show_friendly_error(exc, error_logger, source="FILE_UPLOAD", company=company_name)
            return

    tally_ledgers_map: dict[str, str] = {}
    tally_groups_set: set[str] = set()
    if client is not None and conn["reachable"]:
        try:
            tally_ledgers_map = fetch_existing_ledgers(client)
            tally_groups_set = fetch_existing_groups(client)
        except (TallyConnectionError, ValueError):
            tally_ledgers_map = {}
            tally_groups_set = set()
    ledger_options = sorted(tally_ledgers_map.keys())
    group_options = sorted(tally_groups_set)

    saved_profiles = load_bank_profiles(logger.audit_dir)
    profile_opts = ["(Auto-detect)"] + sorted(saved_profiles.keys())
    pf1, pf2 = st.columns([3, 1], vertical_alignment="bottom")
    selected_profile_name = pf1.selectbox(
        "Saved bank profile",
        options=profile_opts,
        key="bank_profile_select",
    )
    active_profile = saved_profiles.get(selected_profile_name) if selected_profile_name != "(Auto-detect)" else None
    if active_profile is not None and pf2.button("Delete profile", key="bank_profile_del_btn", width="stretch"):
        delete_bank_profile(active_profile.name, audit_dir=logger.audit_dir)
        st.success(f"Deleted profile '{active_profile.name}'.")
        st.rerun()

    saved_prefs = load_preferences(logger.audit_dir)
    default_bank_ledger = active_profile.bank_ledger if active_profile and active_profile.bank_ledger else saved_prefs.bank_ledger
    default_bank_group_pref = active_profile.bank_group if active_profile and active_profile.bank_group else saved_prefs.bank_group
    b1, b2 = st.columns(2)
    if ledger_options:
        bank_choices = ledger_options if default_bank_ledger in ledger_options else [default_bank_ledger] + ledger_options
        bank_ledger = b1.selectbox(
            "Bank account ledger (search Tally ledgers)",
            options=bank_choices,
            index=bank_choices.index(default_bank_ledger),
            key=f"bank_ledger_select_{selected_profile_name}",
        )
        default_bgrp = tally_ledgers_map.get(bank_ledger) or default_bank_group_pref
    else:
        bank_ledger = b1.text_input("Bank account ledger in TallyPrime", value=default_bank_ledger, key=f"bank_ledger_input_{selected_profile_name}")
        default_bgrp = default_bank_group_pref
    if group_options and default_bgrp in group_options:
        bank_group = b2.selectbox(
            "Bank parent group",
            options=group_options,
            index=group_options.index(default_bgrp),
            key=f"bank_group_select_{selected_profile_name}",
        )
    else:
        bank_group = b2.text_input("Bank parent group", value=default_bgrp, key=f"bank_group_input_{selected_profile_name}")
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

    if resumed_mode:
        mapped_df = pd.DataFrame(st.session_state.get("bank_resumed_rows", []))
        if mapped_df.empty:
            st.warning("Saved draft is empty.")
            return
        date_col = desc_col = debit_col = credit_col = ref_col = ""
    else:
        detected = detect_bank_columns(list(df.columns))
        all_cols = list(df.columns)
        opt_cols = ["(None)"] + all_cols

        def _idx(col_list: list[str], target: str | None) -> int:
            return col_list.index(target) if target in col_list else 0

        with st.expander("Adjust auto-detected columns", expanded=True):
            mc1, mc2, mc3, mc4, mc5 = st.columns(5)
            d_date = active_profile.date_col if active_profile and active_profile.date_col in all_cols else detected.date_col
            d_desc = active_profile.desc_col if active_profile and active_profile.desc_col in all_cols else detected.desc_col
            d_debit = active_profile.debit_col if active_profile and active_profile.debit_col in opt_cols else detected.debit_col
            d_credit = active_profile.credit_col if active_profile and active_profile.credit_col in opt_cols else detected.credit_col
            d_ref = active_profile.ref_col if active_profile and active_profile.ref_col in opt_cols else detected.ref_col
            date_col = mc1.selectbox("Date", options=all_cols, index=_idx(all_cols, d_date), key=f"bank_col_date_{selected_profile_name}")
            desc_col = mc2.selectbox("Description", options=all_cols, index=_idx(all_cols, d_desc), key=f"bank_col_desc_{selected_profile_name}")
            debit_col = mc3.selectbox("Withdrawal / Debit", options=opt_cols, index=_idx(opt_cols, d_debit), key=f"bank_col_debit_{selected_profile_name}")
            credit_col = mc4.selectbox("Deposit / Credit", options=opt_cols, index=_idx(opt_cols, d_credit), key=f"bank_col_credit_{selected_profile_name}")
            ref_col = mc5.selectbox("Ref / Chq No.", options=opt_cols, index=_idx(opt_cols, d_ref), key=f"bank_col_ref_{selected_profile_name}")

            sp1, sp2 = st.columns([3, 1], vertical_alignment="bottom")
            new_profile_name = sp1.text_input(
                "Save these columns & bank ledger as profile",
                value=active_profile.name if active_profile else "",
                placeholder="e.g. ICICI Current, HDFC Savings",
                key="bank_new_profile_name",
            )
            if sp2.button("Save profile", key="bank_save_profile_btn", width="stretch", disabled=not new_profile_name.strip()):
                save_bank_profile(
                    BankProfile(
                        name=new_profile_name.strip(),
                        bank_ledger=bank_ledger,
                        bank_group=bank_group,
                        date_col=date_col,
                        desc_col=desc_col,
                        debit_col="" if debit_col == "(None)" else debit_col,
                        credit_col="" if credit_col == "(None)" else credit_col,
                        ref_col="" if ref_col == "(None)" else ref_col,
                    ),
                    audit_dir=logger.audit_dir,
                )
                st.success(f"Saved bank profile '{new_profile_name.strip()}'.")
                st.rerun()

        mapping = BankColumnMapping(
            date_col=date_col,
            desc_col=desc_col,
            debit_col="" if debit_col == "(None)" else debit_col,
            credit_col="" if credit_col == "(None)" else credit_col,
            ref_col=None if ref_col == "(None)" else ref_col,
        )
        rules_path = RULES_DIR / "ledger_rules.csv"
        rules = load_rules_csv(rules_path) if rules_path.exists() else []
        mapped_df = map_bank_statement(df, mapping, bank_ledger=bank_ledger, rules=rules, bank_group=bank_group)
        if mapped_df.empty:
            st.warning("No non-zero dated bank transactions found with the selected column mapping.")
            return

    rules_path = RULES_DIR / "ledger_rules.csv"

    mapped_df["already_posted"] = mapped_df["ref_no"].apply(lambda r: logger.is_posted(str(r), company=company_name))
    mapped_df.loc[mapped_df["already_posted"], "include"] = False
    mapped_df.loc[mapped_df["already_posted"], "review_status"] = "ALREADY_POSTED"

    # Reset bulk edits whenever a new bank file is uploaded
    bank_file_sig = f"resumed_{source_filename}" if resumed_mode else f"{uploaded.name}_{uploaded.size}"
    if st.session_state.get("bank_bulk_sig") != bank_file_sig:
        st.session_state["bank_bulk_sig"] = bank_file_sig
        if not resumed_mode:
            st.session_state["bank_bulk_edits"] = {}
        st.session_state["bank_editor_ver"] = int(st.session_state.get("bank_editor_ver", 0)) + 1

    bulk_edits: dict[str, dict[str, Any]] = st.session_state.get("bank_bulk_edits", {})
    if bulk_edits:
        for ref_key, patch in bulk_edits.items():
            row_mask = mapped_df["ref_no"] == ref_key
            if not row_mask.any():
                continue
            for field_name, field_val in patch.items():
                mapped_df.loc[row_mask, field_name] = field_val
            mapped_df.loc[row_mask & ~mapped_df["already_posted"] & (mapped_df["review_status"] != "ERROR"), "review_status"] = "BULK_EDITED"

    error_rows = mapped_df[mapped_df["review_status"] == "ERROR"]
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Parsed Rows", len(mapped_df), border=True)
    m2.metric("Auto-Ready", int((mapped_df["review_status"] == "READY").sum()), border=True)
    m3.metric("Needs Review", int((mapped_df["review_status"] == "NEEDS_REVIEW").sum()), border=True)
    m4.metric("Errors", len(error_rows), border=True)
    m5.metric("Already Posted", int(mapped_df["already_posted"].sum()), border=True)

    if len(error_rows) > 0:
        sample_errs = "; ".join(f"{r['date']} ({r['rule_source']})" for _, r in error_rows.head(5).iterrows())
        st.error(f"{len(error_rows)} row(s) have unreadable amount values: {sample_errs}")

    # Bulk edit panel: select multiple rows and assign one ledger/group to all of them
    editable_candidates = mapped_df[~mapped_df["already_posted"] & (mapped_df["review_status"] != "ERROR")]
    with st.expander("Bulk edit: assign one ledger to several rows", expanded=False):
        if editable_candidates.empty:
            st.caption("No editable pending rows available.")
        else:
            ref_labels = {
                str(r["ref_no"]): f"{r['date']} | {r['direction']} | {r['amount']:.2f} | {str(r['narration'])[:45]}"
                for _, r in editable_candidates.iterrows()
            }
            selected_refs = st.multiselect(
                "Select rows",
                options=list(ref_labels.keys()),
                format_func=lambda ref: ref_labels.get(ref, ref),
                key="bank_bulk_refs",
            )
            bc1, bc2, bc3, bc4 = st.columns([2, 2, 1.5, 1])
            if ledger_options:
                new_sentinel = "+ New ledger (type name)"
                picked_l = bc1.selectbox(
                    "Assign ledger (search Tally)",
                    options=ledger_options + [new_sentinel],
                    key="bank_bulk_ledger_sel",
                )
                if picked_l == new_sentinel:
                    bulk_ledger = bc1.text_input("New ledger name", key="bank_bulk_ledger_new")
                    suggested_grp = ""
                else:
                    bulk_ledger = picked_l
                    suggested_grp = tally_ledgers_map.get(picked_l, "")
            else:
                bulk_ledger = bc1.text_input("Assign ledger", key="bank_bulk_ledger")
                suggested_grp = ""
            if group_options:
                grp_idx = group_options.index(suggested_grp) if suggested_grp in group_options else 0
                bulk_group = bc2.selectbox("Assign group (Tally exact)", options=group_options, index=grp_idx, key="bank_bulk_group_sel")
            else:
                bulk_group = bc2.text_input("Assign group", value=suggested_grp or "Indirect Expenses", key="bank_bulk_group_txt")
            bulk_vtype = bc3.selectbox(
                "Voucher type",
                options=["(Keep current)", "Payment", "Receipt", "Contra", "Journal"],
                key="bank_bulk_vtype",
            )
            bulk_include = bc4.checkbox("Include", value=True, key="bank_bulk_include")

            ba1, ba2 = st.columns([1, 1])
            if ba1.button(
                f"Apply to {len(selected_refs)} row(s)",
                type="primary",
                disabled=not (selected_refs and bulk_ledger.strip() and bulk_group.strip()),
                key="bank_bulk_apply_btn",
                width="stretch",
            ):
                patch_map = dict(st.session_state.get("bank_bulk_edits", {}))
                for ref in selected_refs:
                    entry: dict[str, Any] = {
                        "counterparty_ledger": bulk_ledger.strip(),
                        "counterparty_group": bulk_group.strip(),
                        "include": bulk_include,
                    }
                    if bulk_vtype != "(Keep current)":
                        entry["voucher_type"] = bulk_vtype
                    patch_map[ref] = entry
                st.session_state["bank_bulk_edits"] = patch_map
                st.session_state["bank_editor_ver"] = int(st.session_state.get("bank_editor_ver", 0)) + 1
                st.success(f"Assigned '{bulk_ledger.strip()}' ({bulk_group.strip()}) to {len(selected_refs)} row(s).")
                st.rerun()
            if ba2.button(
                "Clear Bulk Edits",
                disabled=not bool(bulk_edits),
                key="bank_bulk_clear_btn",
                width="stretch",
            ):
                st.session_state["bank_bulk_edits"] = {}
                st.session_state["bank_editor_ver"] = int(st.session_state.get("bank_editor_ver", 0)) + 1
                st.rerun()

    col_cfg: dict[str, Any] = {
        "include": st.column_config.CheckboxColumn("Include"),
        "voucher_type": st.column_config.SelectboxColumn("Voucher Type", options=["Payment", "Receipt", "Contra", "Journal"]),
    }
    if ledger_options:
        existing_vals = [str(v) for v in mapped_df["counterparty_ledger"].dropna().unique() if str(v).strip()]
        safe_ledger_opts = sorted(set(ledger_options) | set(existing_vals))
        col_cfg["counterparty_ledger"] = st.column_config.SelectboxColumn(
            "Counterparty Ledger (Tally)", options=[""] + safe_ledger_opts
        )
    if group_options:
        safe_group_opts = [""] + [g for g in group_options if g]
        col_cfg["counterparty_group"] = st.column_config.SelectboxColumn(
            "Counterparty Group (Tally Exact)", options=safe_group_opts
        )

    editor_cols = [
        "include", "review_status", "confidence", "ref_no", "date", "direction",
        "amount", "voucher_type", "counterparty_ledger", "counterparty_group", "narration", "rule_source",
    ]
    needs_att_count = int(mapped_df["review_status"].isin(["ERROR", "NEEDS_REVIEW"]).sum())
    only_attention = st.toggle(
        f"Needs attention only ({needs_att_count} error/review row(s))",
        value=False,
        key="bank_needs_attention_toggle",
    )
    display_bank_df = (
        mapped_df[mapped_df["review_status"].isin(["ERROR", "NEEDS_REVIEW"])]
        if only_attention
        else mapped_df
    )
    editor_ver = int(st.session_state.get("bank_editor_ver", 0))
    edited_view = st.data_editor(
        display_bank_df[editor_cols],
        width="stretch",
        hide_index=True,
        disabled=["review_status", "confidence", "ref_no", "date", "direction", "amount", "rule_source"],
        column_config=col_cfg,
        key=f"bank_editor_{editor_ver}_{'att' if only_attention else 'all'}",
    )
    if only_attention:
        edited_df = mapped_df[editor_cols].copy()
        for _, erow in edited_view.iterrows():
            edited_df.loc[edited_df["ref_no"] == erow["ref_no"], editor_cols] = erow.values
    else:
        edited_df = edited_view

    sd1, sd2 = st.columns([1.2, 4], vertical_alignment="center")
    if sd1.button("Save draft", key="bank_save_draft_btn", width="stretch"):
        save_bank_draft(
            filename=source_filename,
            bank_ledger=bank_ledger,
            bank_group=bank_group,
            rows=edited_df.to_dict(orient="records"),
            audit_dir=logger.audit_dir,
        )
        sd2.success("Draft saved! You can safely close the app and click **Resume draft** next time.")

    # Offer one-click "Always use <ledger> for <keyword>?" prompt for any corrected row
    if not edited_df.empty and not mapped_df.empty:
        orig_by_ref = {
            str(r["ref_no"]): str(r["counterparty_ledger"] or "").strip()
            for _, r in mapped_df.iterrows()
        }
        dismissed: set[str] = set(st.session_state.get("dismissed_rule_prompts", []))
        suggestions_shown = 0
        for _, erow in edited_df.iterrows():
            if suggestions_shown >= 3:
                break
            ref_no = str(erow["ref_no"])
            new_ledger = str(erow["counterparty_ledger"] or "").strip()
            new_group = str(erow["counterparty_group"] or "").strip()
            orig_ledger = orig_by_ref.get(ref_no, "")
            if not new_ledger or not new_group or new_ledger == orig_ledger:
                continue
            kw = extract_short_keyword(str(erow["narration"]))
            prompt_key = f"{kw.casefold()}|{str(erow['direction']).upper()}|{new_ledger.casefold()}"
            if not kw or prompt_key in dismissed:
                continue
            suggestions_shown += 1
            pc1, pc2, pc3 = st.columns([4, 1.3, 0.9], vertical_alignment="center")
            pc1.info(
                f"Always use **`{new_ledger}`** for **`{kw}`** ({str(erow['direction']).lower()})?"
            )
            if pc2.button("Yes, remember", key=f"learn_yes_{ref_no}", width="stretch"):
                direction = str(erow["direction"]).strip().upper()
                if direction == "WITHDRAWAL":
                    dr_l, dr_g, cr_l, cr_g = new_ledger, new_group, bank_ledger, bank_group
                else:
                    dr_l, dr_g, cr_l, cr_g = bank_ledger, bank_group, new_ledger, new_group
                save_ledger_rule(
                    rules_path,
                    keyword=kw,
                    voucher_type=str(erow["voucher_type"]),
                    debit_ledger=dr_l,
                    debit_group=dr_g,
                    credit_ledger=cr_l,
                    credit_group=cr_g,
                    direction=direction,
                )
                dismissed.add(prompt_key)
                st.session_state["dismissed_rule_prompts"] = sorted(dismissed)
                st.success(f"Saved rule: `{kw}` → `{new_ledger}` ({direction}).")
                st.rerun()
            if pc3.button("Dismiss", key=f"learn_no_{ref_no}", width="stretch"):
                dismissed.add(prompt_key)
                st.session_state["dismissed_rule_prompts"] = sorted(dismissed)
                st.rerun()

    with st.expander("Save a ledger correction as a reusable rule", expanded=False):
        rule_candidates = edited_df[
            edited_df["counterparty_ledger"].astype(str).str.strip().ne("")
            & edited_df["counterparty_group"].astype(str).str.strip().ne("")
        ]
        if rule_candidates.empty:
            st.caption("Edit a row's counterparty ledger and group above to save it as a rule.")
        else:
            pick = st.selectbox(
                "Pick a corrected row",
                options=list(range(len(rule_candidates))),
                format_func=lambda i: (
                    f"{rule_candidates.iloc[i]['date']} | {rule_candidates.iloc[i]['direction']} | "
                    f"{str(rule_candidates.iloc[i]['narration'])[:45]} -> {rule_candidates.iloc[i]['counterparty_ledger']}"
                ),
                key="bank_save_rule_pick",
            )
            chosen_row = rule_candidates.iloc[pick]
            rule_kw = st.text_input("Keyword to match next time", value=str(chosen_row["narration"]).strip()[:30], key="bank_save_rule_kw")
            if st.button("Save Correction as Rule", key="bank_save_rule_btn"):
                direction = str(chosen_row["direction"]).strip().upper()
                cp_ledger = str(chosen_row["counterparty_ledger"]).strip()
                cp_group = str(chosen_row["counterparty_group"]).strip()
                if direction == "WITHDRAWAL":
                    dr_l, dr_g, cr_l, cr_g = cp_ledger, cp_group, bank_ledger, bank_group
                else:
                    dr_l, dr_g, cr_l, cr_g = bank_ledger, bank_group, cp_ledger, cp_group
                try:
                    added = save_ledger_rule(
                        rules_path,
                        keyword=rule_kw,
                        voucher_type=str(chosen_row["voucher_type"]),
                        debit_ledger=dr_l,
                        debit_group=dr_g,
                        credit_ledger=cr_l,
                        credit_group=cr_g,
                        direction=direction,
                    )
                    st.success(f"Saved rule `{rule_kw}` ({direction}) → `{cp_ledger}`.") if added else st.info("Rule already exists.")
                except ValueError as exc:
                    st.error(str(exc))

    vouchers_df = bank_review_df_to_vouchers_df(edited_df, bank_ledger=bank_ledger, bank_group=bank_group)
    if vouchers_df.empty:
        st.info("Select at least one row (`Include`) above to validate and post.")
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
        st.info("Auto-normalized Tally group name(s): " + ", ".join(f"`{k}` → `{v}`" for k, v in sorted(auto_fixed.items())))

    report = validate_dataframe(vouchers_df, allowed_voucher_types=CORE_VOUCHER_TYPES, educational_mode_warning=edu_warnings)
    pending_bank = [r for r in report.valid_rows if not logger.is_posted(r.ref_no, company=company_name)]

    bank_master_plan = None
    if client is not None and conn["reachable"] and pending_bank and not report.invalid_rows:
        try:
            existing_ledgers = fetch_existing_ledgers(client)
            existing_groups = fetch_existing_groups(client)
            bank_master_plan = build_master_sync_plan(pending_bank, existing_ledgers, existing_groups)
        except (TallyConnectionError, ValueError) as exc:
            _show_friendly_error(exc, error_logger, source="MASTERS_CHECK", company=company_name)

    tab_val, tab_masters, tab_audit = st.tabs(["Preview", "Masters Preview", "Audit & Error Log"])
    with tab_val:
        st.dataframe(_build_core_preview_df(report, logger, company_name), width="stretch", hide_index=True)
    with tab_masters:
        if bank_master_plan is None:
            st.info("Connect to TallyPrime with valid selected rows to inspect masters.")
        else:
            st.write(f"**Master Sync Plan:** `{bank_master_plan.summary()}`")
            st.dataframe(
                pd.DataFrame(
                    [{"Ledger": i.name, "Group": i.group, "Status": i.status, "Details": i.reason} for i in bank_master_plan.items]
                ),
                width="stretch",
                hide_index=True,
            )
            if bank_master_plan.has_conflicts:
                st.error("Resolve all master conflicts before posting.")
    with tab_audit:
        _render_audit_tab(logger, error_logger)

    st.divider()
    if client is not None and conn["reachable"] and pending_bank:
        try:
            dates = [str(r.data["date"]) for r in pending_bank]
            existing_vchs = fetch_tally_vouchers(client, min(dates), max(dates))
            cands = [
                (r.ref_no, str(r.data["date"]), float(r.data["amount"]), (str(r.data["debit_ledger"]), str(r.data["credit_ledger"])))
                for r in pending_bank
            ]
            dups = find_possible_duplicates(cands, existing_vchs)
            if dups:
                dup_lines = "; ".join(
                    f"`{d.ref_no}` ({d.date}, ₹{d.amount:,.2f}, `{d.matched_ledger}`)"
                    for d in dups[:5]
                )
                st.warning(
                    f"⚠️ **Possible duplicate(s) already in TallyPrime ({len(dups)}):** {dup_lines}. "
                    "Verify in Day Book before posting."
                )
        except (TallyConnectionError, ValueError):
            pass
    can_post = (
        client is not None
        and bool(conn["reachable"])
        and not report.invalid_rows
        and len(pending_bank) > 0
        and bank_master_plan is not None
        and not bank_master_plan.has_conflicts
    )
    _render_posting_summary(
        [{"voucher_type": str(r.data["voucher_type"]), "amount": float(r.data["amount"])} for r in pending_bank]
    )
    if st.button(
        f"Approve and post ({len(pending_bank)})",
        type="primary",
        width="stretch",
        disabled=not can_post,
        key="bank_approve_post_btn",
    ):
        assert client is not None and bank_master_plan is not None
        if not resumed_mode and uploaded is not None:
            _archive_uploaded_bytes(logger, uploaded.name, uploaded.getvalue())
        clear_bank_draft(logger.audit_dir)
        st.session_state.pop("resumed_bank_draft", None)
        st.session_state.pop("bank_resumed_rows", None)
        if bank_master_plan.to_create:
            with st.spinner(f"Creating {len(bank_master_plan.to_create)} missing ledger(s)..."):
                for item, resp in create_missing_ledgers(client, bank_master_plan):
                    if not resp.ok:
                        _show_friendly_error(
                            f"Failed creating ledger '{item.name}': {resp.summary()}",
                            error_logger,
                            source="CREATE_LEDGER",
                            company=company_name,
                        )
                        return
        payloads = [
            (r.ref_no, str(r.data["voucher_type"]), float(r.data["amount"]), build_core_voucher_from_row(r))
            for r in pending_bank
        ]
        st.session_state["bank_last_results"] = _post_voucher_items(
            items=payloads,
            client=client,
            company_name=company_name,
            logger=logger,
            error_logger=error_logger,
            source="POST_BANK",
        )

    _render_plain_results(
        state_key="bank_last_results",
        client=client,
        reachable=bool(conn["reachable"]),
        company_name=company_name,
        logger=logger,
        error_logger=error_logger,
        source="POST_BANK",
    )


def _render_wizard_nav(step_index: int, can_next: bool, reason: str, next_label: str = "Next →") -> None:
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
    company_name: str,
    edu_warnings: bool,
    gst_defaults: GSTDefaults,
    client: TallyClient | None,
    setup_report: Any,
    logger: AuditLogger,
    error_logger: ErrorLogger,
) -> None:
    step = max(0, min(int(st.session_state.get("wizard_step", 0)), len(WIZARD_STEPS) - 1))

    if st.session_state.get("practice_mode"):
        p_msg, p_btn = st.columns([4, 1], vertical_alignment="center")
        p_msg.info("🛡️ **Practice Mode Active** — Exploring with sample data. **Nothing will be posted to TallyPrime.**")
        if p_btn.button("Exit Practice Mode", key="exit_practice_btn", width="stretch"):
            for key in ("practice_mode", "wizard_df", "wizard_filename", "wizard_valid_items", "wizard_master_plan", "wizard_step", "wizard_last_results"):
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
        options = [MODE_CORE, MODE_GST, MODE_BANK]
        chosen = st.radio(
            "What do you want to import?",
            options=options,
            index=options.index(st.session_state.get("wizard_mode", MODE_CORE)),
            key="wizard_mode_radio",
        )
        st.session_state["wizard_mode"] = chosen
        gate = evaluate_step_gate(1, voucher_mode=chosen)
        _render_wizard_nav(1, gate.can_next, gate.reason)

    elif step == 2:
        chosen = st.session_state.get("wizard_mode", MODE_CORE)
        allowed = ["xlsx", "xls", "csv", "pdf"] if chosen in {MODE_GST, MODE_BANK} else ["xlsx", "xls", "csv"]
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
                    if chosen == MODE_BANK:
                        df = extract_bank_statement_from_pdf(uploaded.getvalue())
                    else:
                        df = pd.DataFrame(extract_gst_invoices_from_pdf(uploaded.getvalue(), company_name=company_name))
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
                demo_df = pd.read_csv(
                    sample_path,
                    dtype={"ref_no": str, "bill_name": str} if chosen == MODE_GST else ({"ref_no": str} if chosen == MODE_CORE else {}),
                )
                demo_df.columns = [str(c).strip().casefold() for c in demo_df.columns]
                if chosen == MODE_BANK:
                    demo_df = auto_promote_bank_header(demo_df)
                st.session_state["wizard_df"] = demo_df
                st.session_state["wizard_filename"] = f"[DEMO] {spec['filename']}"
                st.session_state["practice_mode"] = True
                st.session_state["wizard_step"] = 3
                st.rerun()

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
            saved_prefs = load_preferences(logger.audit_dir)
            bank_ledger = st.text_input("Bank Account Ledger", value=st.session_state.get("wizard_bank_ledger", saved_prefs.bank_ledger))
            st.session_state["wizard_bank_ledger"] = bank_ledger
            rules = load_rules_csv(RULES_DIR / "ledger_rules.csv") if (RULES_DIR / "ledger_rules.csv").exists() else []
            mapping = detect_bank_columns(list(df.columns))
            mapped = map_bank_statement(df, mapping, bank_ledger=bank_ledger, rules=rules)
            error_count = int((mapped["review_status"] == "ERROR").sum()) if not mapped.empty else 1
            if error_count > 0:
                st.error(f"Found {error_count} error(s). Fix the bad amount(s) below directly—no need to re-upload.")
                edited_raw = st.data_editor(df, width="stretch", hide_index=True, key="wizard_fix_bank_raw")
                if not edited_raw.equals(df):
                    st.session_state["wizard_df"] = edited_raw
                    st.rerun()
            else:
                wiz_bulk = st.session_state.get("wiz_bank_bulk_edits", {})
                for ref_key, patch in wiz_bulk.items():
                    mask = mapped["ref_no"] == ref_key
                    if mask.any():
                        for k, v in patch.items():
                            mapped.loc[mask, k] = v
                        mapped.loc[mask, "review_status"] = "BULK_EDITED"

                wiz_ledgers_map: dict[str, str] = {}
                wiz_groups: list[str] = []
                if client is not None and tally_ok:
                    try:
                        wiz_ledgers_map = fetch_existing_ledgers(client)
                        wiz_groups = sorted(fetch_existing_groups(client))
                    except (TallyConnectionError, ValueError):
                        wiz_ledgers_map = {}
                        wiz_groups = []
                wiz_ledger_opts = sorted(wiz_ledgers_map.keys())

                with st.expander("Bulk edit: assign one ledger to several rows", expanded=True):
                    ref_labels = {
                        str(r["ref_no"]): f"{r['date']} | {r['direction']} | {r['amount']:.2f} | {str(r['narration'])[:40]}"
                        for _, r in mapped.iterrows()
                    }
                    sel_refs = st.multiselect(
                        "Select rows",
                        options=list(ref_labels.keys()),
                        format_func=lambda ref: ref_labels.get(ref, ref),
                        key="wiz_bulk_refs",
                    )
                    wc1, wc2, wc3, wc4 = st.columns([2, 2, 1.5, 1])
                    if wiz_ledger_opts:
                        wiz_new_opt = "+ New ledger (type name)"
                        wp = wc1.selectbox("Assign ledger (search Tally)", options=wiz_ledger_opts + [wiz_new_opt], key="wiz_bulk_ledger_sel")
                        if wp == wiz_new_opt:
                            wb_ledger = wc1.text_input("New ledger name", key="wiz_bulk_ledger_new")
                            wsug = ""
                        else:
                            wb_ledger = wp
                            wsug = wiz_ledgers_map.get(wp, "")
                    else:
                        wb_ledger = wc1.text_input("Assign ledger", key="wiz_bulk_ledger")
                        wsug = ""
                    if wiz_groups:
                        wgi = wiz_groups.index(wsug) if wsug in wiz_groups else 0
                        wb_group = wc2.selectbox("Assign group", options=wiz_groups, index=wgi, key="wiz_bulk_group_sel")
                    else:
                        wb_group = wc2.text_input("Assign group", value=wsug or "Indirect Expenses", key="wiz_bulk_group_txt")
                    wb_vtype = wc3.selectbox("Voucher type", options=["(Keep current)", "Payment", "Receipt", "Contra", "Journal"], key="wiz_bulk_vtype")
                    wb_inc = wc4.checkbox("Include", value=True, key="wiz_bulk_inc")
                    if st.button(
                        f"Apply to {len(sel_refs)} row(s)",
                        type="primary",
                        disabled=not (sel_refs and wb_ledger.strip() and wb_group.strip()),
                        key="wiz_bulk_apply_btn",
                    ):
                        pm = dict(wiz_bulk)
                        for ref in sel_refs:
                            e: dict[str, Any] = {"counterparty_ledger": wb_ledger.strip(), "counterparty_group": wb_group.strip(), "include": wb_inc}
                            if wb_vtype != "(Keep current)":
                                e["voucher_type"] = wb_vtype
                            pm[ref] = e
                        st.session_state["wiz_bank_bulk_edits"] = pm
                        st.session_state["wiz_bank_editor_ver"] = int(st.session_state.get("wiz_bank_editor_ver", 0)) + 1
                        st.rerun()

                wiz_col_cfg: dict[str, Any] = {
                    "include": st.column_config.CheckboxColumn("Include"),
                    "voucher_type": st.column_config.SelectboxColumn("Voucher Type", options=["Payment", "Receipt", "Contra", "Journal"]),
                }
                if wiz_ledger_opts:
                    w_existing_vals = [str(v) for v in mapped["counterparty_ledger"].dropna().unique() if str(v).strip()]
                    wiz_col_cfg["counterparty_ledger"] = st.column_config.SelectboxColumn(
                        "Counterparty Ledger (Tally)", options=[""] + sorted(set(wiz_ledger_opts) | set(w_existing_vals))
                    )
                if wiz_groups:
                    wiz_col_cfg["counterparty_group"] = st.column_config.SelectboxColumn(
                        "Counterparty Group", options=[""] + [g for g in wiz_groups if g]
                    )
                wiz_cols = [
                    "include", "review_status", "confidence", "ref_no", "date", "direction",
                    "amount", "voucher_type", "counterparty_ledger", "counterparty_group", "narration", "rule_source",
                ]
                wiz_att_count = int(mapped["review_status"].isin(["ERROR", "NEEDS_REVIEW"]).sum())
                wiz_only_att = st.toggle(
                    f"Needs attention only ({wiz_att_count} error/review row(s))",
                    value=False,
                    key="wiz_needs_attention_toggle",
                )
                wiz_display = (
                    mapped[mapped["review_status"].isin(["ERROR", "NEEDS_REVIEW"])]
                    if wiz_only_att
                    else mapped
                )
                wv = int(st.session_state.get("wiz_bank_editor_ver", 0))
                edited_wiz_view = st.data_editor(
                    wiz_display[wiz_cols],
                    width="stretch",
                    hide_index=True,
                    disabled=["review_status", "confidence", "ref_no", "date", "direction", "amount", "rule_source"],
                    column_config=wiz_col_cfg,
                    key=f"wiz_bank_editor_{wv}_{'att' if wiz_only_att else 'all'}",
                )
                if wiz_only_att:
                    edited_mapped = mapped[wiz_cols].copy()
                    for _, erow in edited_wiz_view.iterrows():
                        edited_mapped.loc[edited_mapped["ref_no"] == erow["ref_no"], wiz_cols] = erow.values
                else:
                    edited_mapped = edited_wiz_view
                st.session_state["wizard_valid_items"] = edited_mapped

        gate = evaluate_step_gate(3, error_count=error_count)
        _render_wizard_nav(3, gate.can_next, gate.reason)

    elif step == 4:
        chosen = st.session_state.get("wizard_mode", MODE_CORE)
        ledgers_checked = False
        ledgers_ok = False
        issue_count = 0
        if st.session_state.get("practice_mode"):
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
                            [{"Ledger": i.ledger, "Create Under Group": i.suggested_group, "Status": i.status, "Details": i.details} for i in items]
                        ),
                        width="stretch",
                        hide_index=True,
                    )
                elif chosen == MODE_CORE:
                    plan = build_master_sync_plan(st.session_state.get("wizard_valid_items", []), existing_ledgers, existing_groups)
                    issue_count = len(plan.conflicts)
                    ledgers_ok = not plan.has_conflicts
                    st.session_state["wizard_master_plan"] = plan
                    st.dataframe(
                        pd.DataFrame([{"Ledger": i.name, "Group": i.group, "Status": i.status, "Details": i.reason} for i in plan.items]),
                        width="stretch",
                        hide_index=True,
                    )
                else:
                    ledgers_ok = True
                    st.success("Bank statement rows checked against TallyPrime groups.")
            except (TallyConnectionError, ValueError) as exc:
                _show_friendly_error(exc, error_logger, source="WIZARD_MASTERS", company=company_name)

        gate = evaluate_step_gate(4, ledgers_checked=ledgers_checked, ledgers_ok=ledgers_ok, ledger_issue_count=issue_count)
        _render_wizard_nav(4, gate.can_next, gate.reason)

    elif step == 5:
        is_practice = bool(st.session_state.get("practice_mode"))
        if is_practice:
            st.info("Practice mode is on — nothing will be posted to TallyPrime. Click 'Exit Practice Mode' above to work with live data.")
            _render_wizard_nav(5, False, "Practice mode is on — nothing will be posted.", next_label="Approve and post")
        else:
            chosen = st.session_state.get("wizard_mode", MODE_CORE)
            valid_items = st.session_state.get("wizard_valid_items", [])
            if chosen == MODE_BANK and isinstance(valid_items, pd.DataFrame):
                vouchers_df = bank_review_df_to_vouchers_df(valid_items, bank_ledger=st.session_state.get("wizard_bank_ledger", "HDFC Bank"))
                pending_count = len(vouchers_df)
            else:
                pending_count = len(valid_items)
            c_back, c_post, c_msg = st.columns([1, 2, 3])
            if c_back.button("← Back", key="wiz_back_5", width="stretch"):
                st.session_state["wizard_step"] = 4
                st.rerun()
            can_post = client is not None and tally_ok and company_ok and pending_count > 0
            if c_post.button(f"Approve and post ({pending_count})", type="primary", disabled=not can_post, key="wiz_approve_post_btn", width="stretch"):
                assert client is not None
                payloads: list[tuple[str, str, float, str]] = []
                if chosen == MODE_CORE:
                    plan = st.session_state.get("wizard_master_plan")
                    if plan and plan.to_create:
                        create_missing_ledgers(client, plan)
                    payloads = [(r.ref_no, str(r.data["voucher_type"]), float(r.data["amount"]), build_core_voucher_from_row(r)) for r in valid_items]
                elif chosen == MODE_GST:
                    payloads = [(r.invoice.ref_no, r.invoice.voucher_type, float(r.breakdown.total), build_gst_voucher_xml(r.invoice)) for r in valid_items if r.invoice]
                else:
                    vdf = bank_review_df_to_vouchers_df(valid_items, bank_ledger=st.session_state.get("wizard_bank_ledger", "HDFC Bank"))
                    rep = validate_dataframe(vdf, allowed_voucher_types=CORE_VOUCHER_TYPES, educational_mode_warning=edu_warnings)
                    payloads = [(r.ref_no, str(r.data["voucher_type"]), float(r.data["amount"]), build_core_voucher_from_row(r)) for r in rep.valid_rows]
                st.session_state["wizard_last_results"] = _post_voucher_items(
                    items=payloads,
                    client=client,
                    company_name=company_name,
                    logger=logger,
                    error_logger=error_logger,
                    source="WIZARD_POST",
                )
                st.session_state["wizard_step"] = 6
                st.rerun()
            if not can_post:
                c_msg.caption("🔒 Ensure TallyPrime is open with the right company and at least one pending row.")

    else:
        _render_plain_results(
            state_key="wizard_last_results",
            client=client,
            reachable=tally_ok,
            company_name=company_name,
            logger=logger,
            error_logger=error_logger,
            source="WIZARD_POST",
        )
        if st.button("Start Over", type="primary", key="wizard_reset_btn"):
            for key in ("wizard_step", "wizard_df", "wizard_filename", "wizard_valid_items", "wizard_master_plan", "wizard_last_results"):
                st.session_state.pop(key, None)
            st.rerun()


def _run_app() -> None:
    logger = AuditLogger(audit_dir=AUDIT_DIR)
    error_logger = ErrorLogger(audit_dir=AUDIT_DIR)

    st.title("TallyPrime Auto-Poster")
    st.caption("Upload → Preview & fix errors → Check ledgers → one Approve and post button.")

    with st.sidebar:
        saved_prefs = load_preferences(AUDIT_DIR)
        st.header("TallyPrime connection")
        tally_url = st.text_input("Gateway URL", value=os.getenv("TALLY_URL", TALLY_URL), key="tally_url_input")
        company_name = st.text_input("Company name (use a test company first)", value=saved_prefs.company_name, key="company_name_input")
        edu_warnings = st.checkbox("Warn on non-Educational-mode dates", value=True, key="edu_warnings_chk")
        check_btn = st.button("Test connection", key="test_conn_btn", width="stretch")

        st.divider()
        st.header("Default GST ledger names")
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
            save_preferences(updated_prefs, audit_dir=AUDIT_DIR)

        st.divider()
        with st.expander("Backup & Restore", expanded=False):
            st.caption("Save or restore your rules, settings, bank profiles, and posting history.")
            backup_bytes = create_backup_zip(audit_dir=AUDIT_DIR, rules_dir=RULES_DIR)
            st.download_button(
                "Download Backup (.zip)",
                data=backup_bytes,
                file_name="tally_autoposter_backup.zip",
                mime="application/zip",
                key="sidebar_download_backup_btn",
                width="stretch",
            )
            restore_file = st.file_uploader(
                "Restore backup (.zip)",
                type=["zip"],
                key="sidebar_restore_zip_uploader",
            )
            if restore_file is not None and st.button(
                "Restore Backup",
                key="sidebar_restore_backup_btn",
                width="stretch",
            ):
                try:
                    restored = restore_backup_zip(
                        restore_file.getvalue(),
                        audit_dir=AUDIT_DIR,
                        rules_dir=RULES_DIR,
                    )
                    st.success(f"Restored {len(restored)} file(s): {', '.join(restored)}")
                    st.rerun()
                except Exception as exc:
                    _show_friendly_error(exc, error_logger, source="RESTORE_BACKUP", company=company_name)

    client: TallyClient | None = None
    url_error = False
    try:
        client = TallyClient(url=tally_url, company=company_name)
    except ValueError as exc:
        url_error = True
        st.session_state["tally_conn"] = {"reachable": False, "status_code": None, "message": str(exc)}
        _show_friendly_error(exc, error_logger, source="TALLY_URL", company=company_name)

    if client is not None and (
        check_btn or "tally_conn" not in st.session_state or st.session_state.get("tally_conn_url") != tally_url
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
            st.session_state["setup_check"] = run_setup_check(client, company_name, required_ledgers=required_setup_ledgers)
            st.session_state["setup_check_key"] = setup_cache_key
        setup_report = st.session_state["setup_check"]
        with st.expander(f"Setup Check — {setup_report.passed_count}/{len(setup_report.items)} Ready", expanded=not setup_report.all_ok):
            for item in setup_report.items:
                icon = "✅" if item.ok else "❌"
                line = f"{icon} **{item.label}** — {item.detail}"
                if not item.ok and item.fix:
                    line += f"  \n&nbsp;&nbsp;&nbsp;&nbsp;**Fix:** {item.fix}"
                st.markdown(line)
            if st.button("Re-run Setup Check", key="rerun_setup_check_btn"):
                st.session_state["setup_check"] = run_setup_check(client, company_name, required_ledgers=required_setup_ledgers)
                st.rerun()

    active_mode = st.segmented_control(
        "Mode",
        options=[MODE_WIZARD, MODE_CORE, MODE_GST, MODE_BANK],
        default=MODE_WIZARD,
        key="main_mode_selector",
    ) or MODE_WIZARD

    if active_mode == MODE_WIZARD:
        _render_guided_wizard(
            company_name=company_name,
            edu_warnings=edu_warnings,
            gst_defaults=gst_defaults,
            client=client,
            setup_report=st.session_state.get("setup_check"),
            logger=logger,
            error_logger=error_logger,
        )
    elif active_mode == MODE_CORE:
        _render_core_mode(
            company_name=company_name,
            edu_warnings=edu_warnings,
            conn=conn,
            client=client,
            logger=logger,
            error_logger=error_logger,
        )
    elif active_mode == MODE_GST:
        _render_gst_mode(
            company_name=company_name,
            edu_warnings=edu_warnings,
            gst_defaults=gst_defaults,
            conn=conn,
            client=client,
            logger=logger,
            error_logger=error_logger,
        )
    else:
        _render_bank_mode(
            company_name=company_name,
            edu_warnings=edu_warnings,
            conn=conn,
            client=client,
            logger=logger,
            error_logger=error_logger,
        )


_run_app()
