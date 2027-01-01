"""Reconciliation helper: compare input file totals against posted history."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from src.logger import AuditLogger
from src.validator import validate_file


@dataclass(frozen=True)
class ReconciliationSummary:
    """Comparison between valid input file rows and posted ref_no entries in audit log."""

    input_row_count: int
    input_total: Decimal
    posted_count: int
    posted_total: Decimal
    missing_refs: list[str]

    @property
    def is_matched(self) -> bool:
        return not self.missing_refs and self.input_total == self.posted_total

    def as_text(self) -> str:
        status = "MATCHED" if self.is_matched else "MISMATCH"
        return (
            f"[{status}] input={self.input_row_count} rows (INR {self.input_total:.2f}), "
            f"posted={self.posted_count} rows (INR {self.posted_total:.2f}), "
            f"missing_refs={self.missing_refs}"
        )


def reconcile_file_with_audit(
    input_file: str | Path,
    audit_dir: str | Path,
    *,
    company: str | None = None,
) -> ReconciliationSummary:
    """Check that every valid row in `input_file` has been recorded as POSTED in `audit_dir`."""
    report = validate_file(input_file)
    if report.file_errors:
        raise ValueError(f"Input file errors: {'; '.join(report.file_errors)}")

    logger = AuditLogger(audit_dir=audit_dir)
    input_total = Decimal("0.00")
    posted_total = Decimal("0.00")
    posted_count = 0
    missing_refs: list[str] = []

    for row in report.valid_rows:
        amt = Decimal(str(row.data["amount"])).quantize(Decimal("0.01"))
        input_total += amt
        if logger.is_posted(row.ref_no, company=company):
            posted_count += 1
            posted_total += amt
        else:
            missing_refs.append(row.ref_no)

    return ReconciliationSummary(
        input_row_count=len(report.valid_rows),
        input_total=input_total,
        posted_count=posted_count,
        posted_total=posted_total,
        missing_refs=missing_refs,
    )
