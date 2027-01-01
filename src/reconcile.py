"""Reconciliation helpers: file-vs-audit reconciliation and DB-backed dashboard summaries."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import pandas as pd

from src.db import Database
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


@dataclass(frozen=True)
class DashboardSummary:
    """Database-backed summary of posted, staged, audit, and error records."""

    posted_count: int
    posted_total: Decimal
    staged_counts: dict[str, int]
    audit_counts: dict[str, int]
    voucher_type_counts: dict[str, int]
    error_count: int
    error_counts_by_category: dict[str, int]
    posted_df: pd.DataFrame
    staged_df: pd.DataFrame
    audit_df: pd.DataFrame
    errors_df: pd.DataFrame
    status_breakdown_df: pd.DataFrame
    voucher_type_breakdown_df: pd.DataFrame
    companies: list[str]
    actors: list[str]


def _q2_decimal(value: Any) -> Decimal:
    return Decimal(str(value or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_reconciliation_dashboard_data(
    db: Database,
    *,
    company: str | None = None,
    status: str | None = None,
    actor_username: str | None = None,
) -> DashboardSummary:
    """Aggregate ``posted``, ``staged_vouchers``, ``audit``, and ``errors`` for the dashboard."""
    db.ensure_schema()

    comp_filter = company.strip() if company and company.strip() else None
    status_filter = status.strip().upper() if status and status.strip() else None
    actor_filter = actor_username.strip().casefold() if actor_username and actor_username.strip() else None

    # Available filter values across tables
    comp_rows = db.fetchall(
        """
        SELECT DISTINCT company FROM (
            SELECT company FROM posted WHERE company <> ''
            UNION
            SELECT company FROM staged_vouchers WHERE company <> ''
            UNION
            SELECT company FROM audit WHERE company <> ''
            UNION
            SELECT company FROM errors WHERE company <> ''
        ) AS c
        ORDER BY company ASC
        """
    )
    companies = [str(r["company"]) for r in comp_rows if str(r.get("company", "")).strip()]

    actor_rows = db.fetchall(
        """
        SELECT DISTINCT actor FROM (
            SELECT posted_by AS actor FROM posted WHERE posted_by <> ''
            UNION
            SELECT staged_by AS actor FROM staged_vouchers WHERE staged_by <> ''
            UNION
            SELECT reviewed_by AS actor FROM staged_vouchers WHERE reviewed_by <> ''
            UNION
            SELECT actor_username AS actor FROM audit WHERE actor_username <> ''
            UNION
            SELECT actor_username AS actor FROM errors WHERE actor_username <> ''
        ) AS a
        ORDER BY actor ASC
        """
    )
    actors = [str(r["actor"]) for r in actor_rows if str(r.get("actor", "")).strip()]

    # 1. Posted table query
    posted_clauses: list[str] = []
    posted_params: list[Any] = []
    if comp_filter is not None:
        posted_clauses.append("company = ?")
        posted_params.append(comp_filter)
    if actor_filter is not None:
        posted_clauses.append("LOWER(posted_by) = ?")
        posted_params.append(actor_filter)
    posted_sql = (
        "SELECT id, company, ref_no, voucher_type, amount, payload_sha256, posted_by, posted_at "
        "FROM posted"
    )
    if posted_clauses:
        posted_sql += " WHERE " + " AND ".join(posted_clauses)
    posted_sql += " ORDER BY id DESC"
    posted_rows = db.fetchall(posted_sql, posted_params)
    posted_df = pd.DataFrame(
        posted_rows,
        columns=[
            "id",
            "company",
            "ref_no",
            "voucher_type",
            "amount",
            "payload_sha256",
            "posted_by",
            "posted_at",
        ],
    )
    if not posted_df.empty:
        posted_df["amount"] = posted_df["amount"].astype(float).round(2)

    # If status filter is set to something other than POSTED, posted rows may still show overall posted KPI
    # unless filtered; wait: when status_filter is set, filter posted_df only if it's non-POSTED?
    # Keep posted_count/posted_total aligned with posted_df (or empty if filtering specifically for non-POSTED?):
    # Actually, posted table always holds POSTED entries; if status_filter is set and != 'POSTED', keep posted_df empty for consistency.
    if status_filter is not None and status_filter != "POSTED":
        posted_df_filtered = posted_df.iloc[0:0].copy()
    else:
        posted_df_filtered = posted_df

    posted_count = len(posted_df_filtered)
    posted_total = sum(
        (_q2_decimal(val) for val in posted_df_filtered["amount"].tolist()),
        Decimal("0.00"),
    )

    # 2. Staged vouchers table query
    staged_clauses: list[str] = []
    staged_params: list[Any] = []
    if comp_filter is not None:
        staged_clauses.append("company = ?")
        staged_params.append(comp_filter)
    if status_filter is not None:
        staged_clauses.append("status = ?")
        staged_params.append(status_filter)
    if actor_filter is not None:
        staged_clauses.append("(LOWER(staged_by) = ? OR LOWER(reviewed_by) = ?)")
        staged_params.extend([actor_filter, actor_filter])

    staged_sql = (
        "SELECT id, batch_id, company, mode, ref_no, voucher_type, voucher_date, amount, "
        "status, staged_by, staged_at, reviewed_by, reviewed_at, review_note, posted_at "
        "FROM staged_vouchers"
    )
    if staged_clauses:
        staged_sql += " WHERE " + " AND ".join(staged_clauses)
    staged_sql += " ORDER BY id DESC"
    staged_rows = db.fetchall(staged_sql, staged_params)
    staged_df = pd.DataFrame(
        staged_rows,
        columns=[
            "id",
            "batch_id",
            "company",
            "mode",
            "ref_no",
            "voucher_type",
            "voucher_date",
            "amount",
            "status",
            "staged_by",
            "staged_at",
            "reviewed_by",
            "reviewed_at",
            "review_note",
            "posted_at",
        ],
    )
    if not staged_df.empty:
        staged_df["amount"] = staged_df["amount"].astype(float).round(2)

    staged_counts: dict[str, int] = {
        "STAGED": 0,
        "APPROVED": 0,
        "REJECTED": 0,
        "POSTED": 0,
        "FAILED": 0,
    }
    for row in staged_rows:
        st_val = str(row.get("status", "")).upper()
        if st_val:
            staged_counts[st_val] = staged_counts.get(st_val, 0) + 1

    # 3. Audit table query
    audit_clauses: list[str] = []
    audit_params: list[Any] = []
    if comp_filter is not None:
        audit_clauses.append("company = ?")
        audit_params.append(comp_filter)
    if status_filter is not None:
        audit_clauses.append("status = ?")
        audit_params.append(status_filter)
    if actor_filter is not None:
        audit_clauses.append("LOWER(actor_username) = ?")
        audit_params.append(actor_filter)

    audit_sql = (
        "SELECT id, timestamp, company, ref_no, voucher_type, status, actor_username, "
        "actor_role, staged_voucher_id, amount, created, errors, note "
        "FROM audit"
    )
    if audit_clauses:
        audit_sql += " WHERE " + " AND ".join(audit_clauses)
    audit_sql += " ORDER BY id DESC"
    audit_rows = db.fetchall(audit_sql, audit_params)
    audit_df = pd.DataFrame(
        audit_rows,
        columns=[
            "id",
            "timestamp",
            "company",
            "ref_no",
            "voucher_type",
            "status",
            "actor_username",
            "actor_role",
            "staged_voucher_id",
            "amount",
            "created",
            "errors",
            "note",
        ],
    )
    if not audit_df.empty:
        audit_df["amount"] = audit_df["amount"].astype(float).round(2)

    audit_counts: dict[str, int] = {}
    voucher_type_counts: dict[str, int] = {}
    for row in audit_rows:
        st_val = str(row.get("status", "")).strip()
        if st_val:
            audit_counts[st_val] = audit_counts.get(st_val, 0) + 1
        vt_val = str(row.get("voucher_type", "")).strip()
        if vt_val and vt_val != "AUTH":
            voucher_type_counts[vt_val] = voucher_type_counts.get(vt_val, 0) + 1

    # 4. Errors table query
    err_clauses: list[str] = []
    err_params: list[Any] = []
    if comp_filter is not None:
        err_clauses.append("company = ?")
        err_params.append(comp_filter)
    if actor_filter is not None:
        err_clauses.append("LOWER(actor_username) = ?")
        err_params.append(actor_filter)

    err_sql = (
        "SELECT id, timestamp, source, company, ref_no, actor_username, category, "
        "title, message, suggested_fix, context, raw_error "
        "FROM errors"
    )
    if err_clauses:
        err_sql += " WHERE " + " AND ".join(err_clauses)
    err_sql += " ORDER BY id DESC"
    err_rows = db.fetchall(err_sql, err_params)
    errors_df = pd.DataFrame(
        err_rows,
        columns=[
            "id",
            "timestamp",
            "source",
            "company",
            "ref_no",
            "actor_username",
            "category",
            "title",
            "message",
            "suggested_fix",
            "context",
            "raw_error",
        ],
    )
    error_counts_by_category: dict[str, int] = {}
    for row in err_rows:
        cat = str(row.get("category", "GENERAL")).strip() or "GENERAL"
        error_counts_by_category[cat] = error_counts_by_category.get(cat, 0) + 1

    status_breakdown_df = pd.DataFrame(
        [{"status": k, "count": v} for k, v in sorted(audit_counts.items())],
        columns=["status", "count"],
    )
    voucher_type_breakdown_df = pd.DataFrame(
        [{"voucher_type": k, "count": v} for k, v in sorted(voucher_type_counts.items())],
        columns=["voucher_type", "count"],
    )

    return DashboardSummary(
        posted_count=posted_count,
        posted_total=posted_total,
        staged_counts=staged_counts,
        audit_counts=audit_counts,
        voucher_type_counts=voucher_type_counts,
        error_count=len(err_rows),
        error_counts_by_category=error_counts_by_category,
        posted_df=posted_df_filtered,
        staged_df=staged_df,
        audit_df=audit_df,
        errors_df=errors_df,
        status_breakdown_df=status_breakdown_df,
        voucher_type_breakdown_df=voucher_type_breakdown_df,
        companies=companies,
        actors=actors,
    )
