# TallyPrime Auto-Posting Model — Technical Documentation & Live Hosting Requirements

**Project Location:** `C:\Users\Shubham Khade\.gemini\antigravity\scratch\tally-auto-poster`  
**Version:** v1.0 (Phases 1–7 Complete, Live-Verified on TallyPrime EDU)  
**Date:** December 29, 2026

---

## 1. Executive Summary

The **TallyPrime Auto-Posting Model** is a Python automation system that ingests accounting transactions (Excel/CSV), validates them against double-entry and schema rules, inspects existing TallyPrime masters to prevent duplicates, requires explicit human approval via a Streamlit web UI, posts balanced vouchers over TallyPrime's HTTP XML gateway (port `9000`), and maintains an idempotent audit trail.

### Live Verification Status
- **Automated Test Suite:** `69 passed` (`pytest -v`) across all modules (client, validator, masters, voucher builder, GST builder, mapper, logger, CLI, negative cases, reconciliation).
- **Live TallyPrime EDU Verification (`Test Company`):**
  - Successfully connected to TallyPrime on `http://localhost:9000`.
  - Posted **6 vouchers** (1 Phase 1 smoke test + 5 batch entries `T001`–`T005` covering `Payment`, `Receipt`, `Contra`, and `Journal`).
  - **Trial Balance reconciled to the paisa:** `₹66,850.00` Dr = `₹66,850.00` Cr.
  - **Idempotency verified live:** Re-uploading `transactions.csv` safely reported `Already Posted: 5`, `Pending to Post: 0`, and blocked duplicate posting.

---

## 2. System Architecture & Data Flow

```mermaid
flowchart LR
    A["Excel / CSV Upload"] --> B["Validator (src/validator.py)"]
    B --> C["Idempotency Check (posted.json)"]
    C --> D["TDL Master Check (src/masters.py)"]
    D --> E["Streamlit Preview & Human Approval (app.py)"]
    E --> F["Create Missing Ledgers"]
    F --> G["Post Balanced XML Vouchers (port 9000)"]
    G --> H["Audit Log & Input Archive (src/logger.py)"]
    H --> I["Reconciliation (src/reconcile.py) & Tally Day Book"]
```

---

## 3. Repository & Module Inventory

| Path | Role | Status |
| :--- | :--- | :--- |
| [config.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/config.py) | Central paths and env-var overrides (`TALLY_URL`, `TALLY_COMPANY`, `TALLY_TIMEOUT`) | Live |
| [app.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/app.py) | Streamlit web UI with connection status, validation preview, totals, master plan, approval gate, and CSV export | Live (core 2-line) |
| [smoke_test.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/smoke_test.py) | Single-voucher connectivity & posting test (`--check`, `--dry-run`, `--post`, `--create-ledger`) | Live |
| [src/tally_client.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/src/tally_client.py) | HTTP XML gateway client, safe escaping, inline TDL builder, strict `TallyResponse` parser | Live |
| [src/validator.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/src/validator.py) | Excel/CSV loader and row-level validation (blanks, dates, Educational mode warnings, amounts, duplicates, ledger checks) | Live |
| [src/masters.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/src/masters.py) | TDL existing-ledger/group fetcher, XML sanitizer, near-duplicate & group conflict detection, safe master creation | Live |
| [src/voucher_builder.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/src/voucher_builder.py) | Core two-line (`Payment`, `Receipt`, `Journal`, `Contra`) + general balanced multi-line `VoucherLine` XML builder | Live |
| [src/gst_vouchers.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/src/gst_vouchers.py) | Multi-line `Sales`/`Purchase` GST builder (`INTRA` CGST+SGST, `INTER` IGST, `EXEMPT`) + `BILLALLOCATIONS.LIST` | Unit-tested (not yet wired into UI/CLI) |
| [src/mapper.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/src/mapper.py) | Rules-first keyword ledger suggestion engine with mandatory `NEEDS_REVIEW` safety override for low-confidence / AI suggestions | Unit-tested |
| [src/logger.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/src/logger.py) | Idempotent `posted.json`, append-only `audit.jsonl` (SHA-256 hash + raw XML), timestamped input archiving | Live |
| [src/cli.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/src/cli.py) | End-to-end CLI pipeline runner with `--dry-run` | Live |
| [src/reconcile.py](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/src/reconcile.py) | Compares input file row counts & totals against `posted.json` | Unit-tested |
| [data/samples/transactions.csv](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/data/samples/transactions.csv) | 5-row core voucher sample (`T001`–`T005`) | Live |
| [data/samples/gst_invoices.csv](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/data/samples/gst_invoices.csv) | 5-row GST invoice sample (`S001`–`S003`, `P001`–`P002`) | Sample |
| [data/rules/ledger_rules.csv](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/data/rules/ledger_rules.csv) | Starter keyword-to-ledger rules | Sample |
| [USER_GUIDE.md](file:///C:/Users/Shubham%20Khade/.gemini/antigravity/scratch/tally-auto-poster/USER_GUIDE.md) | Quick-start operator guide & pre-live checklist | Complete |

---

## 4. Key Technical Decisions & Real-World TallyPrime Fixes

1. **Double-Entry Sign Convention:**
   - Debit entry: `ISDEEMEDPOSITIVE=Yes`, negative `AMOUNT` (e.g., `-15000.00`).
   - Credit entry: `ISDEEMEDPOSITIVE=No`, positive `AMOUNT` (e.g., `15000.00`).
   - Strict `Decimal` balancing check (`assert_balanced`) enforced before any XML leaves Python.
2. **Inline TDL Collections (Fixed 30s Master-Query Timeout):**
   - Initially querying `<TYPE>Collection</TYPE><ID>List of Accounts</ID>` caused TallyPrime to hang for 30s.
   - Replaced with lightweight inline TDL collections (`TYPE=Ledger` / `TYPE=Group`, `FETCH=NAME,PARENT`) in `src/tally_client.py` and `src/masters.py`, returning almost instantaneously.
3. **Illegal XML 1.0 Character Reference Sanitization:**
   - TallyPrime emits illegal control-character references like `&#4;` (`&#4; Primary`), causing Python's `xml.etree.ElementTree` to fail with `reference to invalid character number`.
   - Added `sanitize_tally_xml()` in `src/masters.py` to strip illegal XML 1.0 character references and control characters before parsing.
4. **Strict Response Parsing:**
   - Never trusts HTTP `200` alone. Checks `CREATED`, `ALTERED`, `DELETED`, `IGNORED`, `EXCEPTIONS`, `ERRORS`, and `<LINEERROR>` tags (unescaping `&apos;` and `&quot;` explicitly).
5. **Near-Duplicate & Conflict Blocking:**
   - Normalizes whitespace, case, and punctuation so e.g. `"office  rent"` is flagged against `"Office Rent"` instead of creating duplicate ledgers.
   - Rejects invalid parent groups and conflicting group assignments before creating any master.
6. **Streamlit API Compatibility:**
   - Updated deprecated `use_container_width=True` calls in `app.py` to `width="stretch"`.

---

## 5. Live Trial Balance Reconciliation Proof

Reconciled against `Test Company` (`1-Apr-26 to 2-Apr-26`, TallyPrime EDU):

| Group / Ledger | Entries | Closing Balance |
| :--- | :--- | ---: |
| **Indirect Expenses** | Smoke test (`15,000`) + `T001` (`15,000`) + `T002` (`3,200`) + `T005` (`1,850`) | `35,050.00` Dr |
| **Current Liabilities** | `T005` Office Supplies Vendor (`1,850`) | `1,850.00` Cr |
| **Current Assets (Dr)** | `HDFC Bank`: `45,000` Dr − `3,200` Cr − `10,000` Cr | `31,800.00` Dr |
| **Current Assets (Cr)** | `Cash`: `20,000` Cr (net) + `Apex Traders`: `45,000` Cr | `65,000.00` Cr |
| **Grand Total** | **Balanced** | **`66,850.00` Dr / `66,850.00` Cr** |

---

## 6. Requirements for Live Hosting & Production Deployment

> [!CAUTION]
> **Never expose TallyPrime port `9000` directly to the public internet.** Tally's HTTP XML gateway has no built-in TLS, modern auth, or rate limiting.

### A. Recommended Hosting Topologies

| Option | How It Works | Best For |
| :--- | :--- | :--- |
| **1. On-Premise LAN (Recommended First)** | Run Streamlit + Python on the same Windows PC (or a LAN server) as licensed TallyPrime. Access via internal IP over HTTPS reverse proxy or localhost. | Single office / 1–5 staff |
| **2. Private VPN / Zero-Trust Tunnel** | Host the app internally and give remote reviewers access via **Tailscale / WireGuard** rather than opening firewall ports. | Remote accountants / small teams |
| **3. Cloud Web App + Local Tally Relay Agent** | Host the UI/API/DB in the cloud (auth, uploads, approvals queue). A lightweight outbound-only Windows agent running beside TallyPrime polls approved jobs and posts locally to `http://localhost:9000`. | Multi-branch / SaaS / external clients |

### B. Security & Access Control
- **Authentication & RBAC:** Add user login (e.g., SSO/OAuth or hashed credentials) with distinct roles:
  - *Preparer*: upload files, fix validation errors, request approval.
  - *Approver (Accountant)*: review masters/totals and approve posting.
  - *Admin*: manage company connections, rules, backups, and user accounts.
- **Transport Security:** Terminate **HTTPS/TLS** (Nginx/Caddy/reverse proxy) in front of the Streamlit UI.
- **Secrets Management:** Store Tally URLs, DB credentials, and API keys (for future AI/OCR) in environment variables or a secret manager—never hardcoded or committed to Git.
- **CSRF / Input Limits:** Enforce upload file-size caps, MIME/extension checks, and sanitized logging.

### C. Database, Persistence & Concurrency
- **Replace flat files (`posted.json`, `audit.jsonl`) with PostgreSQL** (or SQLite for single-host deployments):
  - Multi-user safe transactions (prevents race conditions if two users approve simultaneously).
  - Atomic idempotency via a `UNIQUE (company_id, ref_no)` database constraint.
  - Indexed audit history for fast search, filtering, and export.
- **Object Storage for Input Archives:** Store uploaded Excel/CSV/PDF files in encrypted local storage or S3-compatible storage with retention policies (e.g., 7–8 years for accounting compliance).

### D. Operational Readiness & Reliability
- **Licensed TallyPrime:** Replace Educational mode so all calendar dates are accepted.
- **Automated Pre-Post Backup:** Take a scheduled/pre-batch backup of the TallyPrime company folder before every live posting batch.
- **Process Supervision:** Run the app as a managed Windows Service (e.g., NSSM) or Docker container with auto-restart on crash/reboot.
- **Monitoring & Alerting:** Health-check alerts (email/Slack/WhatsApp) if TallyPrime goes offline, a batch fails, or disk space drops low.
- **Accountant Sign-Off:** Verify exact group mappings, voucher types, GST tax ledgers, and numbering series before enabling live posting.

---

## 7. Future Scope Roadmap (Prioritized)

### Near-Term (v1.1 — Complete Live Readiness)
1. **Wire GST Invoices (`src/gst_vouchers.py`) into Streamlit UI & CLI** with mode switch (`Core 2-Line Vouchers` vs. `GST Sales/Purchase`).
2. **In-App Audit History & Reconciliation Tab** in `app.py` to view `audit.jsonl`, filter by date/status, and run `reconcile_file_with_audit()`.
3. **Auto-Apply Ledger Rules (`src/mapper.py`) in UI** so raw narration spreadsheets can be auto-mapped and only `NEEDS_REVIEW` rows highlighted for manual selection.
4. **Live TallyPrime Day Book Export Comparison** to automatically cross-check posted voucher counts and totals directly against TallyPrime.

### Mid-Term (v1.2 — Broader Accounting Coverage)
5. **Inventory / Item-Level Invoices** (`ALLINVENTORYENTRIES.LIST`, HSN/SAC codes, quantity, unit, godown, rate).
6. **Credit Notes, Debit Notes & Cost Centres** support.
7. **Bank Statement Parsers** (HDFC, ICICI, SBI, Axis CSV/Excel templates) feeding directly into the rule-based mapper.
8. **TallyPrime 7.0+ Native JSON Adapter** as an optional backend alongside XML.

### Long-Term (v2.0 — Intelligent & Multi-Tenant Automation)
9. **PDF Invoice OCR & Extraction** (extract vendor, invoice no., date, GSTIN, line items, and tax totals into the approval queue).
10. **AI-Assisted Ledger Classification** using the existing `fallback_suggester` hook (always gated behind mandatory human approval).
11. **Multi-Company & Multi-Client Portal** with Cloud UI + Local Windows Relay Agent, RBAC, and PostgreSQL audit database.
12. **One-Click Batch Rollback Manifest** tracking voucher GUIDs/master IDs so a mistaken batch can be cleanly cancelled/reversed.
