"""Streamlit upload, validation preview, and human-approval UI (Phase 5).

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


def _load_uploaded_df(uploaded_file) -> pd.DataFrame:
    name = uploaded_file.name.casefold()
    raw = BytesIO(uploaded_file.getvalue())
    if name.endswith(".csv"):
        df = pd.read_csv(raw, dtype={"ref_no": str})
    else:
        df = pd.read_excel(raw, dtype={"ref_no": str})
    df.columns = [str(c).strip().casefold() for c in df.columns]
    return df


def _build_preview_rows(report: ValidationReport, logger: AuditLogger) -> pd.DataFrame:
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


def _save_temp_upload(uploaded_file) -> Path:
    suffix = Path(uploaded_file.name).suffix or ".csv"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.write(uploaded_file.getvalue())
    tmp.close()
    return Path(tmp.name)


st.title("TallyPrime Auto-Poster")
st.caption("Upload transactions → validate → review masters → approve → post balanced vouchers with full audit logs.")

# --- Sidebar: Connection & Safety Settings ---
with st.sidebar:
    st.header("TallyPrime Connection")
    tally_url = st.text_input("Gateway URL", value=TALLY_URL)
    company_name = st.text_input("Company Name (use a TEST company first)", value=TALLY_COMPANY)
    edu_warnings = st.checkbox("Warn on non-Educational-mode dates", value=True)
    check_btn = st.button("Test Connection", width="stretch")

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

# --- File Upload ---
uploaded = st.file_uploader(
    "Upload transactions file (.xlsx, .xls, or .csv)",
    type=["xlsx", "xls", "csv"],
)

if uploaded is None:
    st.info("Upload a transaction file matching the 9-column schema (`ref_no`, `date`, `voucher_type`, `debit_ledger`, `debit_group`, `credit_ledger`, `credit_group`, `amount`, `narration`).")
    st.stop()

try:
    df = _load_uploaded_df(uploaded)
except Exception as exc:
    st.error(f"Could not read uploaded file: {exc}")
    st.stop()

report = validate_dataframe(df, educational_mode_warning=edu_warnings)
if report.file_errors:
    for err in report.file_errors:
        st.error(err)
    st.stop()

logger = AuditLogger(audit_dir=AUDIT_DIR)
preview_df = _build_preview_rows(report, logger)
pending_rows = [r for r in report.valid_rows if not logger.is_posted(r.ref_no)]
skipped_count = len(report.valid_rows) - len(pending_rows)

# --- Summary Metrics ---
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Total Rows", len(report.rows))
c2.metric("Valid", len(report.valid_rows))
c3.metric("Invalid", len(report.invalid_rows))
c4.metric("Already Posted", skipped_count)
c5.metric("Pending to Post", len(pending_rows))

# --- Master Sync Check (when connected) ---
master_plan = None
if conn["reachable"] and pending_rows:
    try:
        existing_ledgers = fetch_existing_ledgers(client)
        existing_groups = fetch_existing_groups(client)
        master_plan = build_master_sync_plan(pending_rows, existing_ledgers, existing_groups)
    except (TallyConnectionError, ValueError) as exc:
        st.error(f"Could not inspect existing Tally masters: {exc}")

# --- Preview Tabs ---
tab_tx, tab_totals, tab_masters = st.tabs(["Transactions Preview", "Totals by Voucher Type", "Masters Preview"])

with tab_tx:
    st.dataframe(preview_df, width="stretch", hide_index=True)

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
            [
                {
                    "Ledger": item.name,
                    "Group": item.group,
                    "Status": item.status,
                    "Details": item.reason,
                }
                for item in master_plan.items
            ]
        )
        st.dataframe(master_df, width="stretch", hide_index=True)
        if master_plan.has_conflicts:
            st.error("Resolve all NEAR_DUPLICATE / INVALID_GROUP / GROUP_CONFLICT items before posting.")

# --- Explicit Human Approval Gate ---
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

post_btn = st.button(
    "Post Approved Vouchers",
    type="primary",
    disabled=not (can_post and approved),
)

if post_btn:
    temp_path = _save_temp_upload(uploaded)
    try:
        archived = logger.archive_input_file(temp_path)
        st.caption(f"Archived input copy to `{archived}`")
    finally:
        temp_path.unlink(missing_ok=True)

    if master_plan.to_create:
        with st.spinner(f"Creating {len(master_plan.to_create)} missing ledger(s)..."):
            create_results = create_missing_ledgers(client, master_plan)
            for item, resp in create_results:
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
                {
                    "ref_no": row.ref_no,
                    "voucher_type": vtype,
                    "amount": row.data["amount"],
                    "status": status,
                    "details": resp.summary(),
                }
            )
        except Exception as exc:
            logger.record(
                ref_no=row.ref_no,
                voucher_type=vtype,
                status="FAILED",
                company=company_name,
                note=str(exc),
            )
            results.append(
                {
                    "ref_no": row.ref_no,
                    "voucher_type": vtype,
                    "amount": row.data["amount"],
                    "status": "FAILED",
                    "details": str(exc),
                }
            )
        progress.progress(idx / len(pending_rows))

    result_df = pd.DataFrame(results)
    st.success("Posting run finished.")
    st.dataframe(result_df, width="stretch", hide_index=True)

    csv_bytes = result_df.to_csv(index=False).encode("utf-8")
    st.download_button(
        "Download Result Report (CSV)",
        data=csv_bytes,
        file_name="posting_results.csv",
        mime="text/csv",
    )
