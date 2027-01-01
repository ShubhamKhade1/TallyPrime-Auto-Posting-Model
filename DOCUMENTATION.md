# TallyPrime Auto-Poster — Project Documentation

**Repository:** `TallyPrime-Auto-Posting-Model`  
**Project Root:** `./` (`tally-auto-poster`)  
**Updated:** January 1, 2027

---

## 1. Overview

**TallyPrime Auto-Poster** is a local Python & Streamlit tool that helps accounting teams import transactions safely into TallyPrime without manual re-entry.

It reads **Excel, CSV, and digital PDF** files, validates entries against double-entry rules, checks existing TallyPrime masters and vouchers to prevent duplicates, lets you fix errors and bulk-edit ledgers on screen, shows a clear **counts & totals summary**, posts balanced XML vouchers via TallyPrime's HTTP gateway (port `9000`), and records a persistent local posting/error history.

### Core Workflow
```mermaid
flowchart LR
    A["start.bat / streamlit run app.py"] --> B["Startup Setup Check (Tally, Company, Ledgers)"]
    B --> C["Upload CSV / Excel / PDF (or Demo Data)"]
    C --> D["Validate & Fix Errors On Screen"]
    D --> E["Master & Possible-Duplicate Checks"]
    E --> F["Summary Before Approval"]
    F --> G["One 'Approve and post' Button"]
    G --> H["Plain Results, Retry Failed & Day Book Reminder"]
    H --> I["Audit Log, Error Log & ZIP Backup"]
```

---

## 2. Key Features

### Streamlined Single-Workflow UI (`app.py`)
- **No logins, passwords, roles, staging queues, or server deployment required**—opens straight into the workspace.
- **Four direct modes:**
  1. **Guided Wizard (7 Steps):** `1. Connect → 2. Choose type → 3. Upload → 4. Fix errors → 5. Check ledgers → 6. Approve → 7. Result`. Enables **`Next →`** only when the current step is complete and explains why when disabled. Includes **Safe Practice Mode** demo data (no posting).
  2. **Core 2-Line Vouchers:** `Payment`, `Receipt`, `Journal`, `Contra`.
  3. **GST Invoices:** `Sales`, `Purchase`, `Credit Note`, `Debit Note` (intra-state CGST+SGST, inter-state IGST, exempt, bill references, item-level GST, and digital `.pdf` upload). Never auto-creates GST ledgers—always shows the exact **`Create Under Group`**.
  4. **Bank Statement Import:** auto-promotes header rows below bank metadata, parses `dd/mm/yy` & `dd-mm-yy` day-first dates, flags unreadable amounts (like `INR 1,200.00`) as explicit `ERROR` rows, direction-aware keyword rules, **Bulk edit**, **searchable TallyPrime ledger & group dropdowns**, **Needs attention** filter, one-click **"Always use `<ledger>` for `<keyword>`?"**, **Saved bank profiles**, and **Save & Resume draft**.

### Safety & Productivity
- **One-click Windows launch:** `start.bat` creates `.venv`, installs packages only when `requirements.txt` changes, copies `.env.example` → `.env` if missing, and launches Streamlit.
- **Startup Setup Check:** Displays ✅ or ❌ for **TallyPrime reachable**, **Correct company open**, and **Required ledgers present**, with a concrete fix beside each ❌.
- **Company-scoped idempotency:** Keyed by `(company, ref_no)` so posting `T001` to a test company never blocks `T001` in a live company.
- **Deterministic bank row IDs:** Incorporates bank ledger, date, direction, amount, and reference/narration so placeholder refs like `000000000000` across months never collide.
- **Possible-duplicate warning:** Compares date, amount, and ledger against vouchers already in TallyPrime before posting.
- **Plain-language errors & retry:** Translates technical errors into human-readable explanations with suggested fixes, logs them to `data/audit/errors.jsonl`, and provides a **`Retry Failed Rows`** button.
- **One-click Backup & Restore:** Exports/imports rules, preferences, bank profiles, drafts, and posting history as a single validated `.zip` archive.

---

## 3. Module Inventory

| Path | Responsibility |
| :--- | :--- |
| `app.py` | Streamlined Streamlit UI (Setup Check, Guided Wizard, Core, GST, Bank, Backup & Restore, Audit/Error Log) |
| `start.bat` | One-click Windows launcher (`.venv` creation, conditional pip install, browser launch) |
| `config.py` | Central paths and env-var defaults (`TALLY_URL`, `TALLY_COMPANY`, `TALLY_TIMEOUT`, `MAX_UPLOAD_MB`) |
| `smoke_test.py` | Connectivity and single-voucher smoke test (`--check`, `--dry-run`, `--post`) |
| `src/tally_client.py` | HTTP XML gateway client, safe escaping, inline TDL builder, strict `TallyResponse` parser |
| `src/validator.py` | Excel/CSV reader & validator (including day-first `%d/%m/%y` and `%d-%m-%y` dates, EDU-mode warnings) |
| `src/masters.py` | TDL ledger/group lookup, illegal XML control-char sanitization (`&#4;`), alias normalization, conflict detection |
| `src/voucher_builder.py` | Balanced XML builders for `Payment`, `Receipt`, `Journal`, `Contra`, and multi-line vouchers |
| `src/gst_vouchers.py` | GST `Sales`, `Purchase`, `Credit Note`, `Debit Note` builder + `check_gst_masters()` with `suggested_group` |
| `src/bank_parser.py` | Bank header auto-detection, checked money parsing, deterministic refs, direction-aware mapping |
| `src/mapper.py` | Direction-aware keyword rules engine (`WITHDRAWAL` vs `DEPOSIT`, `Payment` vs `Receipt` guard) |
| `src/pdf_extractor.py` | Digital PDF invoice text extractor for GST review |
| `src/duplicate_check.py` | Exports TallyPrime vouchers in date range and warns on matching date + amount + ledger |
| `src/setup_check.py` | Verifies gateway reachability, open company match, and required ledgers |
| `src/wizard.py` | 7-step guided wizard state/gating logic with disabled-reason messages |
| `src/preferences.py` | Persistent preferences, bank profiles, bank drafts, `extract_short_keyword()`, and `save_ledger_rule()` |
| `src/backup.py` | Safe ZIP backup and restore for rules, settings, and posting history |
| `src/error_handler.py` | Plain-English error translator and append-only `errors.jsonl` logger |
| `src/logger.py` | Company-scoped posting history (`posted.json` + DB) and `audit.jsonl` writer |
| `src/db.py` | SQLite/PostgreSQL persistence layer for posting, audit, and error history |
| `src/reconcile.py` | File-vs-audit reconciliation helper (`reconcile_file_with_audit`) |
| `src/cli.py` | Command-line batch pipeline runner with `--dry-run` |

---

## 4. Key Bug Fixes & Design Decisions

1. **Day-first 2-digit years:** Added `%d/%m/%y` and `%d-%m-%y` to `_parse_date` so `05/04/26` parses as `2026-04-05` instead of `2026-05-04`.
2. **No silent bank-ref collisions:** `_make_bank_ref()` hashes `bank|date|direction|amount|ref_no` so repeated placeholder references (`000000000000`) across months/banks/amounts stay unique.
3. **Company-scoped posting checks:** `src/cli.py`, `src/reconcile.py`, and `app.py` all pass `company` to `logger.is_posted(ref_no, company=company)`.
4. **No silently dropped unreadable amounts:** `_parse_money_checked()` surfaces values like `"INR 1,200.00"` as explicit `ERROR` rows (`include=False`) instead of returning `0.0`.
5. **Direction-aware rules:** `suggest_ledger()` respects rule `direction` and automatically blocks `Payment` rules on deposits (e.g., `"SALARY REVERSAL"`) and `Receipt` rules on withdrawals.
6. **TallyPrime XML robustness:** Inline TDL collections avoid 30s `List of Accounts` timeouts; `sanitize_tally_xml()` strips illegal `&#4;` control-char references; `<LINEERROR>` unescapes `&apos;` and `&quot;`.

---

## 5. Local Data & Storage

All runtime state is stored locally under `data/audit/` (excluded from Git via `.gitignore`):
- `tally_poster.db` — SQLite history database (or PostgreSQL via `DATABASE_URL`).
- `posted.json` — Posted reference list mirror.
- `audit.jsonl` — Append-only posting event log with SHA-256 payload hashes.
- `errors.jsonl` — Plain-English error log with suggested fixes and raw technical messages.
- `preferences.json` — Saved company, bank ledger, and default GST ledger names.
- `bank_profiles.json` — Saved per-bank column mappings and ledger names.
- `draft_bank.json` — In-progress bank statement draft for **Resume draft**.
- `inputs/` — Archived copies of processed spreadsheets.

---

## 6. Testing & Verification

Run the automated test suite:
```bash
pytest -v
```
All core modules (validator, masters, voucher builder, GST, bank parser, mapper, PDF parser, preferences/profiles/drafts, setup check, wizard gates, duplicate check, backup/restore, error handler, logger, CLI, DB, and negative cases) have dedicated unit tests under `tests/`.
