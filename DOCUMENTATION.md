# TallyPrime Auto-Poster — Technical Documentation & Production Deployment

**Project Location:** `C:\Users\Shubham Khade\.gemini\antigravity\scratch\tally-auto-poster`  
**Status:** Production-Extended (Security & RBAC, Offline OCR & Batch PDF, Item-Level GST & Credit/Debit Notes, Unified SQLite/PostgreSQL DB, Reconciliation Dashboard, Deployment Stack)

---

## 1. Executive Summary

The **TallyPrime Auto-Poster** is an accounting automation platform for finance teams. It ingests spreadsheets (Excel/CSV), bank statements, and digital or scanned PDF invoices (via strictly-offline local OCR), validates double-entry & GST/inventory rules, verifies TallyPrime masters without auto-creating GST/party/base ledgers, enforces two-person separation of duties (`preparer` → `approver`, managed by `admin`), posts balanced XML vouchers over TallyPrime's HTTP XML gateway (port `9000` restricted to localhost or trusted LAN), and persists full user-attributed state in SQLite (default) or PostgreSQL alongside backward-compatible audit logs.

---

## 2. System Architecture & Staged Approval Workflow

```mermaid
flowchart LR
    A["Preparer Login (RBAC)"] --> B["Upload CSV / Excel / Multi-PDF (Offline OCR) / Bank Statement"]
    B --> C["Validate Double-Entry, Item-GST (HSN/SAC) & Credit/Debit Notes"]
    C --> D["Stage Vouchers + Archive Inputs (src/staging.py)"]
    D --> E["Approver Login (RBAC)"]
    E --> F["Inspect XML + Approve / Reject (with note)"]
    F --> G["Pre-Post Master Check (Never Auto-Create GST/Party/Base)"]
    G --> H["Post Balanced XML to TallyPrime (localhost / trusted LAN :9000)"]
    H --> I["Unified DB (SQLite / PostgreSQL) + audit.jsonl + errors.jsonl + Reconciliation Dashboard"]
```

---

## 3. Repository & Module Inventory

| Path | Role |
| :--- | :--- |
| `config.py` | Central paths and env-var config (`TALLY_URL`, `DATABASE_URL`, `TALLY_DB_PATH`, `ALLOW_LAN_TALLY`, `TALLY_TRUSTED_HOSTS`, `TALLY_TRUSTED_CIDRS`, `OCR_ENGINE`, `TALLY_ADMIN_USER`, `TALLY_ADMIN_PASSWORD`, `MAX_UPLOAD_MB`) |
| `app.py` | Role-gated Streamlit UI (auth gate, `preparer` staging across Core / GST & Item-GST & Notes / Multi-PDF Batch / Bank Auto-Map, `approver` queue & posting, `admin` user management & migration, DB-backed Reconciliation Dashboard) |
| `src/db.py` | Unified SQLite (WAL + FK) & PostgreSQL (`psycopg`/`psycopg2`) persistence for `users`, `staged_vouchers`, `posted`, `audit`, `errors` + idempotent `migrate_legacy_audit_dir()` |
| `src/auth.py` | Salted `hashlib.scrypt` password hashing, constant-time verification, `AuthManager`, and RBAC (`preparer`, `approver`, `admin`) |
| `src/staging.py` | `StagingService` managing `STAGED -> APPROVED/REJECTED -> POSTED/FAILED` lifecycle with mandatory pre-post master checks |
| `src/tally_client.py` | HTTP XML gateway client with `validate_tally_url()` restricting port `9000` to localhost / trusted LAN, inline TDL builders, strict `TallyResponse` parser |
| `src/validator.py` | Excel/CSV loader and row-level validation (`Payment`, `Receipt`, `Journal`, `Contra`, `Sales`, `Purchase`, `Credit Note`, `Debit Note`) |
| `src/masters.py` | TDL existing-ledger/group/stock-item fetcher, XML sanitizer, near-duplicate & conflict detection, safe master creation (Core/Bank only) |
| `src/voucher_builder.py` | Core two-line, general balanced `VoucherLine`, and `InventoryLine` (`ALLINVENTORYENTRIES.LIST`) XML builders |
| `src/gst_vouchers.py` | Ledger-only & item-level GST (`GSTLineItem`, HSN/SAC, qty, unit, rate), `Credit Note` & `Debit Note`, `BILLALLOCATIONS.LIST`, and non-mutating `check_gst_masters()` |
| `src/pdf_extractor.py` | Pure-offline digital + scanned PDF extraction (`pypdf`/`fitz`/fallback + `rapidocr`/`tesseract`/`easyocr offline`/built-in OpenCV+Pillow OCR) and `extract_gst_invoices_batch()` |
| `src/bank_parser.py` | Bank statement header auto-promotion, column detection, and review mapping |
| `src/mapper.py` | Rules-first keyword ledger suggestion engine |
| `src/logger.py` | DB-backed `AuditLogger` syncing `posted.json`, append-only `audit.jsonl` (with `actor_username` & `actor_role`), and input file archiving |
| `src/error_handler.py` | Plain-language `explain_error()` translator and DB + `errors.jsonl` `ErrorLogger` |
| `src/reconcile.py` | `reconcile_file_with_audit()` and DB-backed `get_reconciliation_dashboard_data()` |
| `src/cli.py` | CLI pipeline runner with `--dry-run` and `--actor` attribution |
| `Dockerfile`, `docker-compose.yml`, `deploy/*` | Containerized non-root Streamlit + PostgreSQL stack, Nginx TLS reverse proxy, systemd unit, and firewall checklist |

---

## 4. Security, Offline Privacy & Accounting Guardrails

1. **Authentication & RBAC:** Passwords are stored exclusively as per-user random 16-byte salted `scrypt` hashes (`scrypt$16384$8$1$...`) and verified via `hmac.compare_digest`. Separation of duties prevents a `preparer` from posting directly or an `approver` from managing users.
2. **TallyPrime Port 9000 Restriction:** `validate_tally_url()` rejects public IPs and external domains before any HTTP call. `docker-compose.yml` and `deploy/nginx.conf` never publish or proxy port `9000`.
3. **No Auto-Creation of GST / Party / Base Ledgers:** `check_gst_masters()` and `StagingService.post_approved_voucher()` never auto-create GST, party, or base ledgers; missing or near-duplicate ledgers block posting with plain-language guidance.
4. **Offline PDF OCR:** `src/pdf_extractor.py` performs zero external network or cloud API calls; all digital and OCR processing stays strictly local.
5. **Double-Entry & Item Reconciliation:** `calculate_gst()` and `assert_balanced()` verify item taxable sums (`quantity * rate`), GST splits, and `debits == credits` within `0.01` before XML emission.

---

## 5. Database Configuration & Legacy Migration

- **SQLite (Default):** Leave `DATABASE_URL` empty; data persists to `data/audit/tally_poster.db` (override with `TALLY_DB_PATH`).
- **PostgreSQL:** Set `DATABASE_URL=postgresql://user:pass@host:5432/tally_poster` (used automatically in `docker-compose.yml`). Monetary columns use `NUMERIC(14, 2)` in PostgreSQL.
- **Migrating Existing Flat Files:** Sign in as `admin` → **User Management** → **Run Legacy Migration**, or call `migrate_legacy_audit_dir("data/audit", Database.from_config())` to idempotently import `posted.json`, `audit.jsonl`, and `errors.jsonl`.

---

## 6. Verification Commands

```powershell
python -m py_compile app.py config.py src/*.py
pytest -v
```
