# TallyPrime Auto-Posting Model — User Guide

This tool reads transaction spreadsheets (Excel/CSV), validates rows, checks existing TallyPrime masters to prevent duplicates, posts balanced vouchers via TallyPrime's HTTP XML gateway (port `9000`), and records an idempotent audit trail.

---

## 1. One-Time Setup

### A. Install Python Dependencies
```powershell
cd "C:\Users\Shubham Khade\.gemini\antigravity\scratch\tally-auto-poster"
pip install -r requirements.txt
```

### B. Create a Dummy Test Company in TallyPrime
1. Open **TallyPrime** (Educational mode works for testing; voucher dates must be the **1st, 2nd, or 31st**).
2. Press **`Alt + K`** → **Create** → create a separate test company (e.g. `Test Company`).
3. *(Optional for GST)* Enable **Goods and Services Tax (GST)** in Company Features (`F11`).
4. Press **`F1`** (Help) → **Settings** → **Connectivity** → **Client/Server configuration**.
5. Set **TallyPrime acts as** to `Both` (or `Server`) on **Port `9000`**, then save.
6. Verify `http://localhost:9000` shows Tally's running message in a browser.

> **Never develop or test against live books.**

---

## 2. Input File Formats

### A. Core Two-Line Vouchers (`Payment`, `Receipt`, `Journal`, `Contra`)
Sample file: `data/samples/transactions.csv`

Required columns:
`ref_no`, `date`, `voucher_type`, `debit_ledger`, `debit_group`, `credit_ledger`, `credit_group`, `amount`, `narration`

### B. GST Invoices (`Sales`, `Purchase`)
Sample file: `data/samples/gst_invoices.csv`

Required columns:
`ref_no`, `date`, `voucher_type`, `party_ledger`, `base_ledger`, `taxable_amount`, `gst_type` (`INTRA` / `INTER` / `EXEMPT`), `gst_rate`, `narration`

Optional columns:
`bill_ref_type` (`New Ref` / `Agst Ref` / `Advance` / `On Account`), `bill_name`, `cgst_ledger`, `sgst_ledger`, `igst_ledger`

---

## 3. Running the Tool

### Smoke Test (Single Voucher)
```powershell
python smoke_test.py --check
python smoke_test.py --dry-run
python smoke_test.py --company "Test Company" --post --create-ledger
```

### CLI Batch Pipeline
```powershell
# Preview and validate without touching Tally
python -m src.cli data/samples/transactions.csv --dry-run

# Run against your open TEST company (safe to re-run; posted refs are skipped)
python -m src.cli data/samples/transactions.csv --company "Test Company"
```

### Streamlit Web UI (Recommended for Operators)
```powershell
streamlit run app.py
```
1. Confirm the green **Connected** banner and verify the target company name.
2. Upload your `.xlsx` / `.xls` / `.csv` file.
3. Inspect **Transactions Preview**, **Totals by Voucher Type**, and **Masters Preview**.
4. Resolve any invalid rows or master conflicts (`NEAR_DUPLICATE`, `INVALID_GROUP`, `GROUP_CONFLICT`).
5. Check the explicit approval box and click **Post Approved Vouchers**.
6. Download `posting_results.csv` for your records.

---

## 4. Customizing Ledger Rules
Edit `data/rules/ledger_rules.csv` to map recurring narration keywords to default voucher types and debit/credit ledgers.
- `confidence=HIGH`: auto-suggested with `needs_review=False`.
- `confidence=LOW` or unmatched (or AI fallback): always flagged `needs_review=True` for human approval.

---

## 5. Reconciliation & Audit Trail

Every live run writes to `data/audit/`:
- `posted.json` — sorted list of posted `ref_no` values (prevents duplicate posting on re-runs).
- `audit.jsonl` — append-only log with timestamp, SHA-256 payload hash, Tally counts, line errors, and raw XML responses.
- `inputs/` — timestamped copies of processed input files.

Reconcile totals after each run:
1. Run `reconcile_file_with_audit(input_file, "data/audit")` in Python to verify every row is marked `POSTED` and totals match to the paisa.
2. Compare **Day Book** and **Trial Balance** totals in TallyPrime against your Excel/CSV totals.

---

## 6. Mandatory Controls Before Live Use

- [ ] **Back up** the live TallyPrime company data before every batch run.
- [ ] **Preview & approve** all transactions and new masters in Streamlit before posting.
- [ ] **Human review for uncertainty**: never auto-post `LOW` confidence / AI-suggested ledgers.
- [ ] **Retain audit trail**: keep archived inputs and `audit.jsonl`.
- [ ] **Network security**: keep port `9000` strictly inside localhost / a trusted LAN; never expose it to the internet.
- [ ] **Accountant sign-off**: have an accountant verify group mappings, voucher types, and GST treatment.

---

## 7. Running Automated Tests
```powershell
pytest -v
```
