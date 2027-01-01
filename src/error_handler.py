"""Plain-language error translation, fix suggestions, and persistent error logging.

Stores every runtime/validation/posting error in the unified database (``errors``
table) and appends to ``data/audit/errors.jsonl`` while translating technical
messages (Tally XML line errors, Python tracebacks, network timeouts, missing
libraries) into clear, non-technical explanations with actionable fix steps.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
import uuid

from config import AUDIT_DIR
from src.db import Database, migrate_legacy_audit_dir


@dataclass(frozen=True)
class FriendlyError:
    """User-friendly explanation paired with a suggested fix and raw technical text."""

    category: str
    title: str
    message: str
    suggested_fix: str
    raw_error: str

    def format_inline(self) -> str:
        return f"{self.title} — {self.suggested_fix}"


_ERROR_RULES: tuple[tuple[tuple[str, ...], str, str, str, str], ...] = (
    (
        ("voucher date is", "date is not allowed", "educational mode", "date outside"),
        "DATE_RESTRICTED",
        "TallyPrime Educational Mode blocked this date",
        "Educational Mode only accepts voucher dates on the 1st, 2nd, or 31st of a month.",
        "For testing, change the date to the 1st, 2nd, or 31st. For real daily dates, use a Licensed TallyPrime.",
    ),
    (
        ("read timed out", "timed out"),
        "TALLY_TIMEOUT",
        "TallyPrime took too long to respond",
        "The request reached port 9000, but TallyPrime did not reply in time.",
        "Make sure no popup or dialog box is open inside TallyPrime, keep the company on the Gateway of Tally screen, and try again.",
    ),
    (
        ("connection refused", "failed to communicate", "unreachable", "max retries exceeded"),
        "TALLY_OFFLINE",
        "Could not connect to TallyPrime",
        "The tool cannot reach TallyPrime on the configured URL (normally http://localhost:9000).",
        "Open TallyPrime with your company loaded, go to F1 (Help) > Settings > Connectivity, set it to Server (or Both) on port 9000, and click Test Connection.",
    ),
    (
        ("does not exist", "ledger", "not found in tally"),
        "MISSING_LEDGER",
        "A ledger account is missing in TallyPrime",
        "One of the ledger names in your entry does not exist in the open TallyPrime company.",
        "Create the ledger in TallyPrime (Gateway of Tally > Create > Ledger) or update the name in your file to match TallyPrime exactly.",
    ),
    (
        ("invalid_group", "parent group"),
        "INVALID_GROUP",
        "Account group name does not match TallyPrime",
        "TallyPrime requires its exact built-in group names (for example, plural names).",
        "Select an exact group from the dropdown (e.g., 'Sundry Creditors', 'Sundry Debtors', 'Loans (Liability)', 'Capital Account').",
    ),
    (
        ("near_duplicate", "near-duplicate"),
        "NEAR_DUPLICATE",
        "Similar ledger name already exists",
        "To prevent duplicate accounts, the tool stopped because a very similar ledger name is already in TallyPrime.",
        "Use the exact spelling already saved in TallyPrime.",
    ),
    (
        ("no bank transaction rows could be parsed",),
        "BANK_PDF_LAYOUT",
        "Could not read transactions from this bank statement PDF",
        "Text was found in the PDF, but its table layout did not match standard dated transaction rows.",
        "Download the statement as CSV or Excel (.xlsx) from your bank portal for the most accurate import.",
    ),
    (
        ("no selectable text", "scanned", "image-only"),
        "SCANNED_PDF",
        "This PDF looks like a scanned image",
        "There is no selectable text inside the PDF for the digital reader to extract.",
        "Enter the invoice in CSV/Excel format instead (OCR support for scanned PDFs is planned for a later update).",
    ),
    (
        ("no module named 'pypdf'", "requires 'pypdf'"),
        "MISSING_LIBRARY",
        "PDF reader library is not installed",
        "The 'pypdf' package is needed to read digital PDF invoices.",
        "Open PowerShell in the project folder, run `pip install pypdf`, then restart Streamlit.",
    ),
    (
        ("no module named 'openpyxl'",),
        "MISSING_LIBRARY",
        "Excel reader library is not installed",
        "The 'openpyxl' package is needed to open .xlsx Excel files.",
        "Open PowerShell in the project folder, run `pip install openpyxl`, then restart Streamlit.",
    ),
    (
        ("duplicate ref_no", "already posted"),
        "DUPLICATE_REF",
        "Duplicate reference number detected",
        "Each transaction needs a unique ref_no so it is not posted twice.",
        "Change the repeated ref_no to a unique value, or remove the duplicate row.",
    ),
    (
        ("cannot be the same", "must differ"),
        "SAME_LEDGER",
        "Debit and credit ledgers cannot be the same",
        "A balanced entry must move value between two different accounts.",
        "Select two different accounts (for example, 'Office Rent' and 'HDFC Bank').",
    ),
    (
        ("greater than zero", "must be positive", "invalid numeric amount", "invalid taxable_amount"),
        "INVALID_AMOUNT",
        "Invalid transaction amount",
        "Amounts must be numbers greater than zero.",
        "Replace blank, text, zero, or negative values with a positive number like 15000 or 15000.50.",
    ),
    (
        ("invalid xml", "reference to invalid character", "failed to parse tally xml"),
        "XML_PARSE",
        "TallyPrime returned unreadable data",
        "An unexpected symbol or malformed XML character was received from TallyPrime.",
        "Check for unusual control symbols in company/ledger names and try clicking Test Connection again.",
    ),
    (
        ("missing required column", "missing required gst column"),
        "MISSING_COLUMNS",
        "Your spreadsheet is missing required column headers",
        "The uploaded file does not contain all column names expected for this mode.",
        "Compare your header row with the sample CSV in `data/samples/` and add the missing column(s).",
    ),
    (
        ("untrusted tallyprime url", "localhost or a trusted lan"),
        "UNTRUSTED_TALLY_URL",
        "TallyPrime URL is not on localhost or a trusted LAN",
        "For security, TallyPrime port 9000 connections are restricted to localhost or explicitly allowlisted LAN hosts/IPs.",
        "Use http://localhost:9000 (or a private LAN IP / host listed in TALLY_TRUSTED_HOSTS or TALLY_TRUSTED_CIDRS).",
    ),
    (
        ("ocr engine", "rapidocr", "pytesseract"),
        "OCR_UNAVAILABLE",
        "Local OCR engine could not read the scanned PDF",
        "No compatible local OCR engine or readable text was available for this scanned document.",
        "Install rapidocr-onnxruntime or pytesseract + Tesseract locally, or enter the invoice details manually in the review table.",
    ),
    (
        ("invalid username or password", "account is disabled", "authentication failed"),
        "AUTH_ERROR",
        "Sign-in failed",
        "The username or password is incorrect, or the account is currently disabled.",
        "Verify your username and password, or ask an administrator to re-enable or reset your account.",
    ),
    (
        ("not permitted", "requires role", "permission denied", "authorizationerror"),
        "PERMISSION_DENIED",
        "Your role does not permit this action",
        "Access control blocked this action because your account role lacks the required permission.",
        "Use an account with the required role (preparer to stage, approver to approve/post, admin to manage users).",
    ),
    (
        (
            "hsn/sac",
            "hsn code",
            "sac code",
            "missing hsn",
            "invalid quantity",
            "quantity must be",
            "invalid rate",
            "rate must be",
        ),
        "INVALID_HSN",
        "Invalid item-level GST details (HSN/SAC, quantity, or rate)",
        "One or more invoice line items have a missing HSN/SAC code, unit, or non-positive quantity/rate.",
        "Provide a valid HSN/SAC code, non-blank unit (e.g. Nos), quantity > 0, and rate > 0 for every item row.",
    ),
)


def explain_error(raw_error: object) -> FriendlyError:
    """Convert any raw exception or Tally XML error into a FriendlyError with a fix."""
    raw_text = str(raw_error or "").strip()
    lowered = raw_text.casefold()

    for keywords, category, title, message, suggested_fix in _ERROR_RULES:
        if any(kw in lowered for kw in keywords):
            return FriendlyError(
                category=category,
                title=title,
                message=message,
                suggested_fix=suggested_fix,
                raw_error=raw_text,
            )

    return FriendlyError(
        category="GENERAL",
        title="Something went wrong",
        message="An unexpected error occurred while processing your request.",
        suggested_fix="Double-check your input file and TallyPrime status, then try again. Share the technical details below if the issue continues.",
        raw_error=raw_text,
    )


class ErrorLogger:
    """Persistent logger storing every user-facing error in DB ``errors`` and ``errors.jsonl``."""

    def __init__(
        self,
        audit_dir: str | Path = AUDIT_DIR,
        *,
        db: Database | None = None,
        database_url: str | None = None,
        auto_migrate: bool = True,
    ) -> None:
        self.audit_dir = Path(audit_dir)
        self.log_path = self.audit_dir / "errors.jsonl"
        self.audit_dir.mkdir(parents=True, exist_ok=True)

        if db is not None:
            self.db = db
        elif database_url is not None:
            self.db = Database.from_config(audit_dir=self.audit_dir, database_url=database_url)
        elif self.audit_dir.resolve() != Path(AUDIT_DIR).resolve():
            self.db = Database(self.audit_dir / "tally_poster.db")
        else:
            self.db = Database.from_config(audit_dir=self.audit_dir)

        self.db.ensure_schema()
        if auto_migrate:
            migrate_legacy_audit_dir(self.audit_dir, self.db)

    def record(
        self,
        raw_error: object,
        *,
        source: str = "UI",
        ref_no: str = "",
        company: str = "",
        context: str = "",
        actor_username: str = "",
    ) -> FriendlyError:
        """Translate and persist an error entry to DB ``errors`` and ``errors.jsonl``."""
        friendly = explain_error(raw_error)
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        error_uid = uuid.uuid4().hex
        entry: dict[str, Any] = {
            "error_uid": error_uid,
            "timestamp": timestamp,
            "source": source,
            "company": company,
            "ref_no": ref_no,
            "actor_username": actor_username,
            "category": friendly.category,
            "title": friendly.title,
            "message": friendly.message,
            "suggested_fix": friendly.suggested_fix,
            "context": context,
            "raw_error": friendly.raw_error,
        }
        with self.db.transaction():
            self.db.execute(
                """
                INSERT INTO errors (
                    error_uid, timestamp, source, company, ref_no,
                    actor_username, category, title, message,
                    suggested_fix, context, raw_error
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(error_uid) DO NOTHING
                """,
                (
                    error_uid,
                    timestamp,
                    source,
                    company,
                    ref_no,
                    actor_username,
                    friendly.category,
                    friendly.title,
                    friendly.message,
                    friendly.suggested_fix,
                    context,
                    friendly.raw_error,
                ),
            )
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return friendly

    def read_events(
        self,
        *,
        category: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return recorded errors from DB (oldest to newest)."""
        clauses: list[str] = []
        params: list[Any] = []
        if category is not None:
            clauses.append("category = ?")
            params.append(category)

        sql = (
            "SELECT error_uid, timestamp, source, company, ref_no, actor_username, "
            "category, title, message, suggested_fix, context, raw_error FROM errors"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        return self.db.fetchall(sql, params)
