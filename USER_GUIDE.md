# TallyPrime Auto-Poster — User Guide

This guide explains how accounting teams use **TallyPrime Auto-Poster** to stage, review, approve, post, and reconcile vouchers safely.

---

## 1. Initial Setup

### A. Install Python Dependencies
```powershell
cd "C:\Users\Shubham Khade\.gemini\antigravity\scratch\tally-auto-poster"
pip install -r requirements.txt
```
Copy `.env.example` to `.env` if you want to customize `TALLY_URL`, `DATABASE_URL` (PostgreSQL), `TALLY_TRUSTED_HOSTS`, or `OCR_ENGINE`.

### B. Configure TallyPrime (Test Company First)
1. Open **TallyPrime** (Educational mode accepts voucher dates on the **1st, 2nd, or 31st**).
2. Create a separate test company (`Alt + K` → **Create**, e.g. `Test Company`).
3. Enable **GST** in `F11` when testing GST, item-level GST, or Credit/Debit Notes.
4. Go to **`F1` (Help) → Settings → Connectivity → Client/Server configuration**, set **TallyPrime acts as** to `Both` (or `Server`) on **Port `9000`**.
5. Keep port `9000` strictly on `localhost` or a trusted office LAN.

---

## 2. First-Run Security Setup & Roles

Start the web UI:
```powershell
streamlit run app.py
```

1. **Bootstrap Administrator:** On first launch (when no users exist), create the initial `admin` account via the setup form (or pre-configure `TALLY_ADMIN_USER` and `TALLY_ADMIN_PASSWORD` in `.env`).
2. **Create Team Accounts (`admin`):** Sign in as `admin`, open **User Management**, and create separate accounts for:
   - **`preparer`**: uploads files, extracts multi-PDF batches, reviews mappings, and stages vouchers. Cannot post directly to TallyPrime.
   - **`approver`**: inspects staged vouchers and XML, approves or rejects with a note, and posts approved vouchers to TallyPrime.
   - **`admin`**: manages users/roles and runs legacy JSON/JSONL database migration.

---

## 3. Input File Formats

### A. Core Two-Line Vouchers (`Payment`, `Receipt`, `Journal`, `Contra`)
Sample: `data/samples/transactions.csv`
Columns: `ref_no`, `date`, `voucher_type`, `debit_ledger`, `debit_group`, `credit_ledger`, `credit_group`, `amount`, `narration`

### B. Ledger-Only GST & Credit/Debit Notes (`Sales`, `Purchase`, `Credit Note`, `Debit Note`)
Sample: `data/samples/gst_invoices.csv`
Required columns: `ref_no`, `date`, `voucher_type`, `party_ledger`, `base_ledger`, `taxable_amount`, `gst_type` (`INTRA` / `INTER` / `EXEMPT`), `gst_rate`, `narration`
Optional: `bill_ref_type`, `bill_name`, `cgst_ledger`, `sgst_ledger`, `igst_ledger`

### C. Item-Level GST Invoices & Notes (`ALLINVENTORYENTRIES.LIST`)
Sample: `data/samples/gst_item_invoices.csv`
Required columns: `ref_no`, `date`, `voucher_type`, `party_ledger`, `base_ledger`, `gst_type`, `gst_rate`, `narration`, `item_name`, `hsn_sac`, `quantity`, `unit`, `rate`
- Multiple rows sharing the same `ref_no` are grouped into one multi-item invoice (header fields must match across the group; `base_ledger` and `gst_rate` can vary per item).
- GST, party, and base ledgers are **never auto-created**; ensure they exist in TallyPrime before posting.

### D. Multi-PDF Batch Upload (Digital & Scanned Offline OCR)
- Select **Multi-PDF Batch Upload** as a `preparer` and upload one or more `.pdf` files.
- Digital PDFs extract directly; scanned/image PDFs use local offline OCR (`auto`, `builtin`, `rapidocr`, `tesseract`, or `easyocr`) without sending invoice data to external APIs.
- Invalid PDFs report plain-language errors without aborting valid PDFs in the batch.
- Edit extracted fields in the review table before staging.

---

## 4. Approval, Posting & Reconciliation

1. **Preparer** clicks **Stage Vouchers for Approval** (input files are archived to `data/audit/inputs/`).
2. **Approver** signs in, opens **Approval & Posting Queue**, reviews line totals and XML preview, clicks **Approve Selected** (or **Reject Selected** with a note), and then clicks **Post Selected to TallyPrime** or **Post All Approved Vouchers**.
3. **Reconciliation Dashboard** (available to all signed-in roles) shows live database KPIs, status/voucher charts, posted totals, user-attributed audit logs (`actor_username`, `actor_role`), recorded errors with suggested fixes, and CSV downloads.

---

## 5. CLI & Automated Tests

```powershell
# CLI batch run with actor attribution
python -m src.cli data/samples/transactions.csv --company "Test Company" --actor cli_operator --dry-run

# Full automated test suite
pytest -v
```
