"""Streamlit upload, validation preview, and human-approval UI.

Supports two posting modes sharing the same TallyPrime connection, approval gate,
idempotency log (posted.json), and append-only audit trail (audit.jsonl):
1. Core 2-Line Vouchers (Payment, Receipt, Journal, Contra)
2. GST Invoices (Sales, Purchase with CGST/SGST/IGST & bill-wise references)

Run locally with:
    streamlit run app.py
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
import tempfile

import pandas as pd
import streamlit as st

from config import AUDIT_DIR, TALLY_COMPANY, TALLY_URL
from src.gst_vouchers import (
    GSTDefaults,
    build_gst_voucher_xml,
    check_gst_masters,
    validate_gst_dataframe,
)
from src.logger import AuditLogger
from src.masters import (
    build_master_sync_plan,
    create_missing_ledgers,
    fetch_existing_groups,
    fetch_existing_ledgers,
)
from src.tally_client import TallyClient, TallyConnectionError
from src.validator import ValidationReport, validate_dataframe
from src.voucher_builder import build_core_voucher_from_row

st.set_page_config(
    page_title="TallyPrime Auto-Poster",
    page_icon="📒",
    layout="wide",
)

MODE_CORE = "Core 2-Line Vouchers (Payment / Receipt / Journal / Contra)"
MODE_GST = "GST Invoices (Sales / Purchase)"


def _load_uploaded_df(uploaded_file, dtype_cols: dict[str, object]) -> pd.DataFrame:
    name = uploaded_file.name.casefold()
    raw = BytesIO(uploaded_file.getvalue())
    if name.endswith(".csv"):
        df = pd.read_csv(raw, dtype=dtype_cols)
    else:
        df = pd.read_excel(raw, dtype=dtype_cols)
    df.columns = [str(c).strip().casefold() for c in df.columns]
    return df


def _build_core_preview_df(report: ValidationReport, logger: AuditLogger) -> pd.DataFrame:
    records = []
    for row in report.rows:
        if not row.is_valid:
            status = "INVALID"
        elif logger.is_posted(row.ref_no):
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


def _build_gst_preview_df(report, logger: AuditLogger) -> pd.DataFrame:
    records = []
    for row in report.rows:
        if not row.is_valid:
            status = "INVALID"
        elif logger.is_posted(row.ref_no):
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


def _save_temp_upload(uploaded_file) -> Path:
    suffix = Path(uploaded_file.name).suffix or ".csv"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.write(uploaded_file.getvalue())
    tmp.close()
    return Path(tmp.name)


def _render_audit_tab(logger: AuditLogger) -> None:
    events = logger.read_events()
    if not events:
        st.info("No audit log entries recorded yet.")
        return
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


st.title("TallyPrime Auto-Poster")
st.caption(
    "Upload transactions → validate → verify existing Tally masters → "
    "approve → post balanced vouchers with full audit logs."
)

# --- Sidebar: Connection, Safety & GST Ledger Defaults ---
with st.sidebar:
    st.header("TallyPrime Connection")
    tally_url = st.text_input("Gateway URL", value=TALLY_URL)
    company_name = st.text_input("Company Name (use a TEST company first)", value=TALLY_COMPANY)
    edu_warnings = st.checkbox("Warn on non-Educational-mode dates", value=True)
    check_btn = st.button("Test Connection", width="stretch")

    st.divider()
    st.header("Default GST Ledger Names")
    st.caption("Used when CSV/Excel does not specify per-row tax ledgers.")
    gst_defaults = GSTDefaults(
        output_cgst=st.text_input("Sales CGST Ledger", value="Output CGST"),
        output_sgst=st.text_input("Sales SGST Ledger", value="Output SGST"),
        output_igst=st.text_input("Sales IGST Ledger", value="Output IGST"),
        input_cgst=st.text_input("Purchase CGST Ledger", value="Input CGST"),
        input_sgst=st.text_input("Purchase SGST Ledger", value="Input SGST"),
        input_igst=st.text_input("Purchase IGST Ledger", value="Input IGST"),
    )

client = TallyClient(url=tally_url, company=company_name)
if check_btn or "tally_conn" not in st.session_state:
    st.session_state["tally_conn"] = client.check_connection()

conn = st.session_state["tally_conn"]
if conn["reachable"]:
    st.success(f"Connected to TallyPrime at `{tally_url}` — Active company configured: **{company_name}**")
else:
    st.warning(
        f"TallyPrime not reachable at `{tally_url}` ({conn['message']}). "
        "You can still upload and validate files in preview mode."
    )

# --- Mode Selector ---
mode = st.radio("Posting Mode", options=[MODE_CORE, MODE_GST], horizontal=True)
is_gst_mode = mode == MODE_GST

uploaded = st.file_uploader(
    "Upload transactions file (.xlsx, .xls, or .csv)",
    type=["xlsx", "xls", "csv"],
    key=f"uploader_{'gst' if is_gst_mode else 'core'}",
)

logger = AuditLogger(audit_dir=AUDIT_DIR)

if uploaded is None:
    if is_gst_mode:
        st.info(
            "Upload a GST invoice file matching `ref_no`, `date`, `voucher_type` (`Sales`/`Purchase`), "
            "`party_ledger`, `base_ledger`, `taxable_amount`, `gst_type` (`INTRA`/`INTER`/`EXEMPT`), "
            "`gst_rate`, `narration` (optional: `bill_ref_type`, `bill_name`, `cgst_ledger`, `sgst_ledger`, `igst_ledger`)."
        )
    else:
        st.info(
            "Upload a transaction file matching `ref_no`, `date`, `voucher_type`, "
            "`debit_ledger`, `debit_group`, `credit_ledger`, `credit_group`, `amount`, `narration`."
        )
    with st.expander("View Recent Audit Log"):
        _render_audit_tab(logger)
    st.stop()

try:
    dtype_cols = {"ref_no": str, "bill_name": str} if is_gst_mode else {"ref_no": str}
    df = _load_uploaded_df(uploaded, dtype_cols=dtype_cols)
except Exception as exc:
    st.error(f"Could not read uploaded file: {exc}")
    st.stop()

# ==============================================================================
# MODE 1: CORE 2-LINE VOUCHERS
# ==============================================================================
if not is_gst_mode:
    report = validate_dataframe(df, educational_mode_warning=edu_warnings)
    if report.file_errors:
        for err in report.file_errors:
            st.error(err)
        st.stop()

    preview_df = _build_core_preview_df(report, logger)
    pending_rows = [r for r in report.valid_rows if not logger.is_posted(r.ref_no)]
    skipped_count = len(report.valid_rows) - len(pending_rows)

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total Rows", len(report.rows))
    c2.metric("Valid", len(report.valid_rows))
    c3.metric("Invalid", len(report.invalid_rows))
    c4.metric("Already Posted", skipped_count)
    c5.metric("Pending to Post", len(pending_rows))

    master_plan = None
    if conn["reachable"] and pending_rows:
        try:
            existing_ledgers = fetch_existing_ledgers(client)
            existing_groups = fetch_existing_groups(client)
            master_plan = build_master_sync_plan(pending_rows, existing_ledgers, existing_groups)
        except (TallyConnectionError, ValueError) as exc:
            st.error(f"Could not inspect existing Tally masters: {exc}")

    tab_tx, tab_totals, tab_masters, tab_audit = st.tabs(
        ["Transactions Preview", "Totals by Voucher Type", "Masters Preview", "Audit Log"]
    )
    with tab_tx:
        st.dataframe(preview_df, width="stretch", hide_index=True)
    with tab_totals:
        if pending_rows:
            totals_df = pd.DataFrame(
                [{"voucher_type": r.data["voucher_type"], "amount": float(r.data["amount"])} for r in pending_rows]
            )
            grouped = totals_df.groupby("voucher_type", as_index=False).agg(
                count=("amount", "count"),
                total_amount=("amount", "sum"),
            )
            st.dataframe(grouped, width="stretch", hide_index=True)
            st.write(f"**Grand Total (Pending):** ₹ {grouped['total_amount'].sum():,.2f}")
        else:
            st.info("No pending vouchers to summarize.")
    with tab_masters:
        if master_plan is None:
            st.info("Connect to TallyPrime with pending rows to inspect existing ledgers and groups.")
        else:
            st.write(f"**Master Sync Plan:** `{master_plan.summary()}`")
            master_df = pd.DataFrame(
                [{"Ledger": i.name, "Group": i.group, "Status": i.status, "Details": i.reason} for i in master_plan.items]
            )
            st.dataframe(master_df, width="stretch", hide_index=True)
            if master_plan.has_conflicts:
                st.error("Resolve all NEAR_DUPLICATE / INVALID_GROUP / GROUP_CONFLICT items before posting.")
    with tab_audit:
        _render_audit_tab(logger)

    st.divider()
    st.subheader("Approval & Posting")

    can_post = (
        conn["reachable"]
        and not report.invalid_rows
        and len(pending_rows) > 0
        and master_plan is not None
        and not master_plan.has_conflicts
    )
    if report.invalid_rows:
        st.error("Fix invalid rows in the input file before posting.")
    elif not conn["reachable"]:
        st.warning("Connect to TallyPrime on port 9000 before posting.")
    elif not pending_rows:
        st.info("All valid rows have already been posted (idempotent skip).")
    elif master_plan is not None and master_plan.has_conflicts:
        st.error("Master conflicts detected. Posting is blocked until resolved.")

    approved = st.checkbox(
        f"I have reviewed the preview, verified totals & new masters, and approve posting "
        f"{len(pending_rows)} pending voucher(s) to '{company_name}'.",
        value=False,
        disabled=not can_post,
    )
    if st.button("Post Approved Vouchers", type="primary", disabled=not (can_post and approved)):
        temp_path = _save_temp_upload(uploaded)
        try:
            archived = logger.archive_input_file(temp_path)
            st.caption(f"Archived input copy to `{archived}`")
        finally:
            temp_path.unlink(missing_ok=True)

        if master_plan.to_create:
            with st.spinner(f"Creating {len(master_plan.to_create)} missing ledger(s)..."):
                for item, resp in create_missing_ledgers(client, master_plan):
                    if not resp.ok:
                        st.error(f"Failed creating ledger '{item.name}': {resp.summary()}")
                        st.stop()

        progress = st.progress(0)
        results = []
        for idx, row in enumerate(pending_rows, start=1):
            vtype = str(row.data["voucher_type"])
            try:
                xml = build_core_voucher_from_row(row)
                resp = client.import_data("Vouchers", xml)
                status = "POSTED" if resp.posted else "FAILED"
                logger.record(
                    ref_no=row.ref_no,
                    voucher_type=vtype,
                    status=status,
                    company=company_name,
                    payload_xml=xml,
                    response=resp,
                )
                results.append(
                    {"ref_no": row.ref_no, "voucher_type": vtype, "amount": row.data["amount"], "status": status, "details": resp.summary()}
                )
            except Exception as exc:
                logger.record(ref_no=row.ref_no, voucher_type=vtype, status="FAILED", company=company_name, note=str(exc))
                results.append(
                    {"ref_no": row.ref_no, "voucher_type": vtype, "amount": row.data["amount"], "status": "FAILED", "details": str(exc)}
                )
            progress.progress(idx / len(pending_rows))

        result_df = pd.DataFrame(results)
        st.success("Posting run finished.")
        st.dataframe(result_df, width="stretch", hide_index=True)
        st.download_button(
            "Download Result Report (CSV)",
            data=result_df.to_csv(index=False).encode("utf-8"),
            file_name="posting_results.csv",
            mime="text/csv",
        )

# ==============================================================================
# MODE 2: GST INVOICES (SALES / PURCHASE)
# ==============================================================================
else:
    gst_report = validate_gst_dataframe(df, defaults=gst_defaults, educational_mode_warning=edu_warnings)
    if gst_report.file_errors:
        for err in gst_report.file_errors:
            st.error(err)
        st.stop()

    preview_df = _build_gst_preview_df(gst_report, logger)
    pending_gst = [r for r in gst_report.valid_rows if not logger.is_posted(r.ref_no)]
    skipped_count = len(gst_report.valid_rows) - len(pending_gst)

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total Invoices", len(gst_report.rows))
    c2.metric("Valid", len(gst_report.valid_rows))
    c3.metric("Invalid", len(gst_report.invalid_rows))
    c4.metric("Already Posted", skipped_count)
    c5.metric("Pending to Post", len(pending_gst))

    gst_master_items = None
    gst_master_blocked = False
    if conn["reachable"] and pending_gst:
        try:
            existing_ledgers = fetch_existing_ledgers(client)
            gst_master_items = check_gst_masters([r.invoice for r in pending_gst if r.invoice], existing_ledgers)
            gst_master_blocked = any(i.status != "EXISTS" for i in gst_master_items)
        except (TallyConnectionError, ValueError) as exc:
            st.error(f"Could not inspect existing Tally masters: {exc}")

    tab_tx, tab_totals, tab_masters, tab_audit = st.tabs(
        ["GST Invoices Preview", "Tax Totals Summary", "Ledger Check (No Auto-Create)", "Audit Log"]
    )
    with tab_tx:
        st.dataframe(preview_df, width="stretch", hide_index=True)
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
                ]
            )
            grouped = totals_df.groupby("voucher_type", as_index=False).sum(numeric_only=True)
            st.dataframe(grouped, width="stretch", hide_index=True)
            st.write(f"**Grand Total (Pending Invoices):** ₹ {grouped['total'].sum():,.2f}")
        else:
            st.info("No pending GST invoices to summarize.")
    with tab_masters:
        if gst_master_items is None:
            st.info("Connect to TallyPrime with pending GST invoices to verify required ledgers.")
        else:
            mdf = pd.DataFrame(
                [{"Ledger": i.ledger, "Status": i.status, "Details": i.details} for i in gst_master_items]
            )
            st.dataframe(mdf, width="stretch", hide_index=True)
            if gst_master_blocked:
                st.error(
                    "One or more GST/Party/Base ledgers are MISSING or NEAR_DUPLICATE. "
                    "Create them properly in TallyPrime (with correct GST config & groups) and refresh."
                )
    with tab_audit:
        _render_audit_tab(logger)

    st.divider()
    st.subheader("Approval & Posting (GST)")

    can_post_gst = (
        conn["reachable"]
        and not gst_report.invalid_rows
        and len(pending_gst) > 0
        and gst_master_items is not None
        and not gst_master_blocked
    )
    if gst_report.invalid_rows:
        st.error("Fix invalid GST invoice rows before posting.")
    elif not conn["reachable"]:
        st.warning("Connect to TallyPrime on port 9000 before posting.")
    elif not pending_gst:
        st.info("All valid GST invoices have already been posted (idempotent skip).")
    elif gst_master_blocked:
        st.error("Missing or near-duplicate ledgers found. Posting is blocked until fixed in TallyPrime.")

    approved_gst = st.checkbox(
        f"I have reviewed the GST breakdown (CGST/SGST/IGST), bill references, and verified ledgers, "
        f"and approve posting {len(pending_gst)} GST invoice(s) to '{company_name}'.",
        value=False,
        disabled=not can_post_gst,
    )
    if st.button("Post Approved GST Invoices", type="primary", disabled=not (can_post_gst and approved_gst)):
        temp_path = _save_temp_upload(uploaded)
        try:
            archived = logger.archive_input_file(temp_path)
            st.caption(f"Archived input copy to `{archived}`")
        finally:
            temp_path.unlink(missing_ok=True)

        progress = st.progress(0)
        results = []
        for idx, row in enumerate(pending_gst, start=1):
            inv = row.invoice
            try:
                xml = build_gst_voucher_xml(inv)
                resp = client.import_data("Vouchers", xml)
                status = "POSTED" if resp.posted else "FAILED"
                logger.record(
                    ref_no=inv.ref_no,
                    voucher_type=inv.voucher_type,
                    status=status,
                    company=company_name,
                    payload_xml=xml,
                    response=resp,
                )
                results.append(
                    {
                        "ref_no": inv.ref_no,
                        "voucher_type": inv.voucher_type,
                        "total": float(row.breakdown.total),
                        "status": status,
                        "details": resp.summary(),
                    }
                )
            except Exception as exc:
                logger.record(ref_no=inv.ref_no, voucher_type=inv.voucher_type, status="FAILED", company=company_name, note=str(exc))
                results.append(
                    {
                        "ref_no": inv.ref_no,
                        "voucher_type": inv.voucher_type,
                        "total": float(row.breakdown.total),
                        "status": "FAILED",
                        "details": str(exc),
                    }
                )
            progress.progress(idx / len(pending_gst))

        result_df = pd.DataFrame(results)
        st.success("GST posting run finished.")
        st.dataframe(result_df, width="stretch", hide_index=True)
        st.download_button(
            "Download GST Result Report (CSV)",
            data=result_df.to_csv(index=False).encode("utf-8"),
            file_name="gst_posting_results.csv",
            mime="text/csv",
        )
