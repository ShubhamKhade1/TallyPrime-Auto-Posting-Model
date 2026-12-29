"""Plain-language error translation, fix suggestions, and persistent error logging.

Stores every runtime/validation/posting error in `data/audit/errors.jsonl` while
translating technical messages (Tally XML line errors, Python tracebacks, network
timeouts, missing libraries) into clear, non-technical explanations with actionable
fix steps.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from config import AUDIT_DIR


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
    """Append-only logger storing every user-facing error in `data/audit/errors.jsonl`."""

    def __init__(self, audit_dir: str | Path = AUDIT_DIR) -> None:
        self.audit_dir = Path(audit_dir)
        self.log_path = self.audit_dir / "errors.jsonl"
        self.audit_dir.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        raw_error: object,
        *,
        source: str = "UI",
        ref_no: str = "",
        company: str = "",
        context: str = "",
    ) -> FriendlyError:
        """Translate and append an error entry to `errors.jsonl`."""
        friendly = explain_error(raw_error)
        entry: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source": source,
            "company": company,
            "ref_no": ref_no,
            "category": friendly.category,
            "title": friendly.title,
            "message": friendly.message,
            "suggested_fix": friendly.suggested_fix,
            "context": context,
            "raw_error": friendly.raw_error,
        }
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return friendly

    def read_events(self) -> list[dict[str, Any]]:
        """Return all recorded errors (oldest to newest)."""
        if not self.log_path.exists():
            return []
        events: list[dict[str, Any]] = []
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
        return events
