# TallyPrime Auto-Poster

A lightweight local Python & Streamlit tool that validates Excel/CSV/digital PDF accounting data, checks TallyPrime masters to prevent duplicates, lets you fix errors and review summaries on screen, and posts balanced vouchers to TallyPrime via its HTTP XML gateway (port `9000`).

---

## Features

- **One-click Windows launch:** Double-click `start.bat` to create `.venv`, install dependencies, and open the app.
- **Startup Setup Check:** Verifies TallyPrime is reachable, the right company is open, and required ledgers exist—with clear fix hints beside every ❌.
- **Guided 7-Step Wizard:** `Connect → Choose type → Upload → Fix errors → Check ledgers → Approve → Result`, with **Safe Practice Mode** demo data (no posting).
- **Direct Single-Workflow Modes** (Preview → one **`Approve and post`** button):
  - **Core 2-Line Vouchers:** `Payment`, `Receipt`, `Journal`, `Contra`
  - **GST Invoices:** `Sales`, `Purchase`, `Credit Note`, `Debit Note` (CGST/SGST/IGST, bill references, digital `.pdf` upload, exact **`Create Under Group`** guidance—never auto-creates GST ledgers)
  - **Bank Statement Import:** auto-detects headers below bank metadata rows, direction-aware keyword rules, inline editing, **Bulk edit**, **searchable TallyPrime ledger & group dropdowns**, **Needs attention** filter, one-click **"Always use this ledger for `<keyword>`?"**, **Saved bank profiles**, **Save & Resume draft**, and explicit `ERROR` rows for unreadable amounts.
- **Safety & Auditability:**
  - Company-scoped idempotency (`(company, ref_no)`) so re-runs skip already-posted entries without affecting other companies.
  - **Possible-duplicate warning** comparing date, amount, and ledger against existing TallyPrime vouchers.
  - **Posting summary** with counts and totals before approval.
  - **Plain-English results** (`X posted, Y failed`) with suggested fixes, **Retry Failed Rows**, CSV export, and **Day Book** reminder.
  - **One-click Backup & Restore** (`.zip`) for rules, settings, bank profiles, and posting history.
  - Persistent preferences and local history (`data/audit/`).

---

## Quick Start

### 1. Set Up TallyPrime (Test Company First)
1. Open **TallyPrime** with a separate **test company** loaded. *(Educational Mode only accepts voucher dates on the **1st, 2nd, or 31st**.)*
2. Go to **`F1` (Help) → Settings → Connectivity → Client/Server configuration**.
3. Set **TallyPrime acts as** to `Both` (or `Server`) on **Port `9000`**, then save.
4. Keep the company open on the **Gateway of Tally** screen.

### 2. Run the App
- **Windows (one-click):**
  Double-click **`start.bat`**.
- **Manual:**
  ```bash
  pip install -r requirements.txt
  streamlit run app.py
  ```
The app opens at `http://localhost:8501`.

---

## Sample Templates & Rules

Sample CSV templates are included in `data/samples/` (also downloadable right beside every upload box in the app):
- `data/samples/transactions.csv` — Core two-line vouchers (`Payment`, `Receipt`, `Journal`, `Contra`)
- `data/samples/gst_invoices.csv` — GST `Sales` / `Purchase` invoices (`INTRA`, `INTER`, `EXEMPT`)
- `data/samples/gst_item_invoices.csv` — Item-level GST invoices
- `data/samples/bank_statement.csv` — Bank statement sample
- `data/rules/ledger_rules.csv` — Keyword-to-ledger rules (direction-aware)

---

## CLI Usage & Tests

```bash
# Single-voucher connectivity check / dry run
python smoke_test.py --check
python smoke_test.py --dry-run

# Validate and preview a batch without posting
python -m src.cli data/samples/transactions.csv --dry-run

# Run automated tests
pytest -v
```

---

## Project Structure

```text
tally-auto-poster/
├── app.py                   # Streamlined Streamlit app (Wizard, Core, GST, Bank)
├── start.bat                # One-click Windows launcher
├── config.py                # Environment-overridable configuration
├── smoke_test.py            # Connectivity & single-voucher smoke test
├── requirements.txt
├── data/
│   ├── rules/               # ledger_rules.csv
│   └── samples/             # Sample CSV & PDF templates
├── scripts/
│   └── generate_sample_pdfs.py
├── src/
│   ├── tally_client.py      # HTTP XML gateway client & response parser
│   ├── validator.py         # Schema, date (dd/mm/yy & ISO), amount & duplicate checks
│   ├── masters.py           # TDL master lookup, XML sanitizer, group alias normalization
│   ├── voucher_builder.py   # Balanced XML builders for Payment/Receipt/Journal/Contra
│   ├── gst_vouchers.py      # GST Sales/Purchase/Notes builder + master check
│   ├── bank_parser.py       # Bank header auto-detect, mapping, deterministic refs
│   ├── mapper.py            # Direction-aware rules-first ledger suggestions
│   ├── pdf_extractor.py     # Digital PDF invoice reader
│   ├── duplicate_check.py   # Date + amount + ledger check against TallyPrime
│   ├── setup_check.py       # Startup gateway / company / ledger checklist
│   ├── wizard.py            # 7-step guided workflow gating logic
│   ├── preferences.py       # Saved settings, bank profiles, drafts & learned rules
│   ├── backup.py            # One-click ZIP backup & restore
│   ├── error_handler.py     # Plain-language error translator & logger
│   ├── logger.py            # Company-scoped posting history & audit log
│   ├── db.py                # SQLite/PostgreSQL persistence layer
│   ├── reconcile.py         # File-vs-audit reconciliation helper
│   └── cli.py               # CLI pipeline runner
└── tests/
```

---

## Safety Notes Before Live Use
- Always test against a **separate test company** before running on live books.
- Take a **TallyPrime backup** before posting batches.
- Keep port **`9000`** strictly on `localhost` or a trusted private LAN/VPN—never expose it to the public internet.
- Have an accountant verify group mappings and GST ledger configurations.
- Never commit `.env` or `data/audit/` (both are ignored by `.gitignore`).
