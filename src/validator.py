"""Input file reader and transaction validator for TallyPrime Auto-Posting Model.

Supports Excel (.xlsx, .xls) and CSV (.csv) inputs matching the standard
two-line voucher schema:
    ref_no, date, voucher_type, debit_ledger, debit_group,
    credit_ledger, credit_group, amount, narration
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Iterable

import pandas as pd

REQUIRED_COLUMNS: tuple[str, ...] = (
    "ref_no",
    "date",
    "voucher_type",
    "debit_ledger",
    "debit_group",
    "credit_ledger",
    "credit_group",
    "amount",
    "narration",
)

SUPPORTED_VOUCHER_TYPES: frozenset[str] = frozenset(
    {
        "Payment",
        "Receipt",
        "Journal",
        "Contra",
        "Sales",
        "Purchase",
        "Credit Note",
        "Debit Note",
    }
)

EDUCATIONAL_ALLOWED_DAYS: frozenset[int] = frozenset({1, 2, 31})


@dataclass
class RowValidationResult:
    """Validation outcome for a single transaction row."""

    row_index: int  # 1-based Excel/data row number (excluding header)
    ref_no: str
    data: dict[str, object]
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return not self.errors


@dataclass
class ValidationReport:
    """Full validation report for an uploaded transaction file."""

    file_errors: list[str] = field(default_factory=list)
    rows: list[RowValidationResult] = field(default_factory=list)

    @property
    def valid_rows(self) -> list[RowValidationResult]:
        return [r for r in self.rows if r.is_valid]

    @property
    def invalid_rows(self) -> list[RowValidationResult]:
        return [r for r in self.rows if not r.is_valid]

    @property
    def ok(self) -> bool:
        return not self.file_errors and not self.invalid_rows

    def summary(self) -> str:
        return (
            f"file_errors={len(self.file_errors)}, "
            f"total_rows={len(self.rows)}, "
            f"valid={len(self.valid_rows)}, "
            f"invalid={len(self.invalid_rows)}"
        )


def _is_blank(value: object) -> bool:
    if value is None or pd.isna(value):
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def _parse_date(value: object) -> date | None:
    if _is_blank(value):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%d-%m-%Y", "%d/%m/%Y", "%d/%m/%y", "%d-%m-%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    # Fallback to pandas for Excel-style timestamps
    try:
        parsed = pd.to_datetime(text, errors="raise")
        return parsed.date()
    except (ValueError, TypeError):
        return None


def _parse_amount(value: object) -> float | None:
    if _is_blank(value):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = str(value).strip().replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def load_transactions_file(file_path: str | Path) -> pd.DataFrame:
    """Load an Excel or CSV transaction file, preserving ref_no as string."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Transaction file not found: {path}")

    suffix = path.suffix.casefold()
    if suffix in {".xlsx", ".xls"}:
        df = pd.read_excel(path, dtype={"ref_no": str})
    elif suffix == ".csv":
        df = pd.read_csv(path, dtype={"ref_no": str})
    else:
        raise ValueError(f"Unsupported file type '{suffix}'. Use .xlsx, .xls, or .csv.")

    # Normalize column headers (strip accidental surrounding spaces, lowercase)
    df.columns = [str(col).strip().casefold() for col in df.columns]
    return df


def validate_dataframe(
    df: pd.DataFrame,
    allowed_voucher_types: Iterable[str] = SUPPORTED_VOUCHER_TYPES,
    educational_mode_warning: bool = True,
) -> ValidationReport:
    """Validate a transactions DataFrame against schema and accounting rules."""
    report = ValidationReport()
    normalized_df = df.copy()
    normalized_df.columns = [str(col).strip().casefold() for col in normalized_df.columns]

    missing_cols = [col for col in REQUIRED_COLUMNS if col not in normalized_df.columns]
    if missing_cols:
        report.file_errors.append(f"Missing required column(s): {', '.join(missing_cols)}")
        return report

    if normalized_df.empty:
        report.file_errors.append("Input file contains zero transaction rows.")
        return report

    allowed_vtypes_map = {v.casefold(): v for v in allowed_voucher_types}
    seen_refs: dict[str, int] = {}

    for idx, raw_row in normalized_df.iterrows():
        row_num = int(idx) + 1
        errors: list[str] = []
        warnings: list[str] = []
        row_dict = {col: raw_row[col] for col in REQUIRED_COLUMNS}

        # 1. Blank checks
        for col in REQUIRED_COLUMNS:
            if _is_blank(row_dict[col]):
                errors.append(f"Column '{col}' is blank.")

        # 2. ref_no normalization & duplicate check
        ref_no = "" if _is_blank(row_dict["ref_no"]) else str(row_dict["ref_no"]).strip()
        row_dict["ref_no"] = ref_no
        if ref_no:
            ref_key = ref_no.casefold()
            if ref_key in seen_refs:
                errors.append(f"Duplicate ref_no '{ref_no}' (first seen on row {seen_refs[ref_key]}).")
            else:
                seen_refs[ref_key] = row_num

        # 3. Date parsing + optional Educational-mode date check
        parsed_date = _parse_date(row_dict["date"])
        if not _is_blank(row_dict["date"]) and parsed_date is None:
            errors.append(f"Invalid date '{row_dict['date']}'. Use YYYY-MM-DD.")
        elif parsed_date is not None:
            row_dict["date"] = parsed_date.isoformat()
            if educational_mode_warning and parsed_date.day not in EDUCATIONAL_ALLOWED_DAYS:
                warnings.append(
                    f"Date {parsed_date.isoformat()} may be rejected in TallyPrime Educational mode "
                    "(only days 1, 2, and 31 are allowed)."
                )

        # 4. Voucher type check
        if not _is_blank(row_dict["voucher_type"]):
            vtype_raw = str(row_dict["voucher_type"]).strip()
            canonical_vtype = allowed_vtypes_map.get(vtype_raw.casefold())
            if canonical_vtype is None:
                errors.append(
                    f"Unsupported voucher_type '{vtype_raw}'. "
                    f"Allowed: {', '.join(sorted(allowed_vtypes_map.values()))}."
                )
            else:
                row_dict["voucher_type"] = canonical_vtype

        # 5. Amount check
        parsed_amount = _parse_amount(row_dict["amount"])
        if not _is_blank(row_dict["amount"]):
            if parsed_amount is None:
                errors.append(f"Invalid numeric amount '{row_dict['amount']}'.")
            elif parsed_amount <= 0:
                errors.append(f"Amount must be greater than zero (got {parsed_amount}).")
            else:
                row_dict["amount"] = round(parsed_amount, 2)

        # 6. Strip text fields & check debit != credit
        for text_col in ("debit_ledger", "debit_group", "credit_ledger", "credit_group", "narration"):
            if not _is_blank(row_dict[text_col]):
                row_dict[text_col] = str(row_dict[text_col]).strip()

        dr = row_dict["debit_ledger"]
        cr = row_dict["credit_ledger"]
        if isinstance(dr, str) and isinstance(cr, str) and dr and cr:
            if dr.casefold() == cr.casefold():
                errors.append(f"Debit ledger and credit ledger cannot be the same ('{dr}').")

        report.rows.append(
            RowValidationResult(
                row_index=row_num,
                ref_no=ref_no,
                data=row_dict,
                errors=errors,
                warnings=warnings,
            )
        )

    return report


def validate_file(
    file_path: str | Path,
    allowed_voucher_types: Iterable[str] = SUPPORTED_VOUCHER_TYPES,
    educational_mode_warning: bool = True,
) -> ValidationReport:
    """Load an Excel/CSV file and return a full ValidationReport."""
    try:
        df = load_transactions_file(file_path)
    except Exception as exc:
        return ValidationReport(file_errors=[str(exc)])
    return validate_dataframe(
        df,
        allowed_voucher_types=allowed_voucher_types,
        educational_mode_warning=educational_mode_warning,
    )
