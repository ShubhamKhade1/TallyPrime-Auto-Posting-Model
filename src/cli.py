"""CLI pipeline runner for TallyPrime Auto-Posting Model (Phase 3).

Usage:
    python -m src.cli data/samples/transactions.csv --dry-run
    python -m src.cli data/samples/transactions.xlsx --company "Test Company"
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import sys

from config import AUDIT_DIR, TALLY_COMPANY, TALLY_URL
from src.logger import AuditLogger
from src.masters import (
    build_master_sync_plan,
    create_missing_ledgers,
    fetch_existing_groups,
    fetch_existing_ledgers,
)
from src.tally_client import TallyClient, TallyConnectionError
from src.validator import validate_file
from src.voucher_builder import build_core_voucher_from_row


@dataclass
class RunSummary:
    total_valid: int = 0
    total_invalid: int = 0
    posted: int = 0
    skipped: int = 0
    failed: int = 0
    dry_run: int = 0
    ledgers_created: int = 0

    def as_text(self) -> str:
        return (
            f"valid={self.total_valid}, invalid={self.total_invalid}, "
            f"posted={self.posted}, skipped={self.skipped}, "
            f"failed={self.failed}, dry_run={self.dry_run}, "
            f"ledgers_created={self.ledgers_created}"
        )


def run_pipeline(
    input_file: str | Path,
    *,
    company: str = TALLY_COMPANY,
    url: str = TALLY_URL,
    audit_dir: str | Path = AUDIT_DIR,
    dry_run: bool = False,
    client: TallyClient | None = None,
    actor: str = "",
) -> tuple[int, RunSummary]:
    """Execute: validate -> idempotency check -> master sync -> post -> log & archive."""
    summary = RunSummary()
    actor_clean = str(actor or "").strip()
    actor_role = "cli" if actor_clean else ""
    report = validate_file(input_file)

    if report.file_errors:
        for err in report.file_errors:
            print(f"[FILE ERROR] {err}")
        return 1, summary

    summary.total_valid = len(report.valid_rows)
    summary.total_invalid = len(report.invalid_rows)

    print(f"Validation: {report.summary()}")
    for row in report.invalid_rows:
        print(f"  [INVALID row {row.row_index} / {row.ref_no or '<blank>'}] {'; '.join(row.errors)}")
    for row in report.valid_rows:
        for warn in row.warnings:
            print(f"  [WARN row {row.row_index} / {row.ref_no}] {warn}")

    if report.invalid_rows:
        print("Aborting: fix invalid rows before posting.")
        return 2, summary

    logger = AuditLogger(audit_dir=audit_dir)

    pending_rows = []
    for row in report.valid_rows:
        if logger.is_posted(row.ref_no, company=company):
            print(f"  [SKIP] {row.ref_no} already posted in '{company}'.")
            summary.skipped += 1
            if not dry_run:
                logger.record(
                    ref_no=row.ref_no,
                    voucher_type=str(row.data["voucher_type"]),
                    status="SKIPPED",
                    company=company,
                    note="Already present in posted.json",
                    actor_username=actor_clean,
                    actor_role=actor_role,
                    amount=float(row.data["amount"]),
                )
        else:
            pending_rows.append(row)

    if not pending_rows:
        print(f"Nothing to post. Summary: {summary.as_text()}")
        return 0, summary

    if dry_run:
        print(f"\n=== DRY RUN ({len(pending_rows)} pending voucher(s)) ===")
        for row in pending_rows:
            xml = build_core_voucher_from_row(row)
            summary.dry_run += 1
            print(
                f"  [DRY RUN] {row.ref_no} | {row.data['date']} | {row.data['voucher_type']} | "
                f"{row.data['debit_ledger']} Dr -> {row.data['credit_ledger']} Cr | "
                f"{float(row.data['amount']):.2f} ({len(xml)} bytes XML)"
            )
        print(f"Summary: {summary.as_text()}")
        return 0, summary

    active_client = client or TallyClient(url=url, company=company)
    conn = active_client.check_connection()
    if not conn["reachable"]:
        print(f"[FAIL] TallyPrime unreachable at {url}: {conn['message']}")
        return 3, summary

    # Archive input file before making any Tally modifications
    archived = logger.archive_input_file(input_file)
    print(f"Archived input file to: {archived}")

    # Query existing masters and block if there are conflicts / near-duplicates
    try:
        existing_ledgers = fetch_existing_ledgers(active_client)
        existing_groups = fetch_existing_groups(active_client)
    except (TallyConnectionError, ValueError) as exc:
        print(f"[FAIL] Could not fetch existing Tally masters: {exc}")
        return 3, summary

    plan = build_master_sync_plan(pending_rows, existing_ledgers, existing_groups)
    print(f"Master sync plan: {plan.summary()}")
    if plan.has_conflicts:
        for conflict in plan.conflicts:
            print(f"  [{conflict.status}] {conflict.name}: {conflict.reason}")
        print("Aborting: resolve master conflicts before posting.")
        return 4, summary

    if plan.to_create:
        created_results = create_missing_ledgers(active_client, plan)
        for item, resp in created_results:
            if resp.ok:
                summary.ledgers_created += 1
                print(f"  [LEDGER CREATED] {item.name} ({item.group})")
            else:
                print(f"  [LEDGER FAILED] {item.name}: {resp.summary()}")
                return 5, summary

    for row in pending_rows:
        vtype = str(row.data["voucher_type"])
        try:
            voucher_xml = build_core_voucher_from_row(row)
            resp = active_client.import_data("Vouchers", voucher_xml)
        except Exception as exc:
            summary.failed += 1
            logger.record(
                ref_no=row.ref_no,
                voucher_type=vtype,
                status="FAILED",
                company=company,
                note=str(exc),
                actor_username=actor_clean,
                actor_role=actor_role,
                amount=float(row.data["amount"]),
            )
            print(f"  [FAILED] {row.ref_no}: {exc}")
            continue

        if resp.posted:
            summary.posted += 1
            logger.record(
                ref_no=row.ref_no,
                voucher_type=vtype,
                status="POSTED",
                company=company,
                payload_xml=voucher_xml,
                response=resp,
                actor_username=actor_clean,
                actor_role=actor_role,
                amount=float(row.data["amount"]),
            )
            print(f"  [POSTED] {row.ref_no} ({vtype})")
        else:
            summary.failed += 1
            logger.record(
                ref_no=row.ref_no,
                voucher_type=vtype,
                status="FAILED",
                company=company,
                payload_xml=voucher_xml,
                response=resp,
                actor_username=actor_clean,
                actor_role=actor_role,
                amount=float(row.data["amount"]),
            )
            print(f"  [FAILED] {row.ref_no}: {resp.summary()}")

    print(f"Summary: {summary.as_text()}")
    return (0 if summary.failed == 0 else 6), summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Post validated transactions to TallyPrime")
    parser.add_argument("input_file", help="Path to .xlsx, .xls, or .csv transactions file")
    parser.add_argument("--url", default=TALLY_URL, help=f"Tally gateway URL (default: {TALLY_URL})")
    parser.add_argument("--company", default=TALLY_COMPANY, help=f"Tally company (default: {TALLY_COMPANY})")
    parser.add_argument("--audit-dir", default=str(AUDIT_DIR), help=f"Audit directory (default: {AUDIT_DIR})")
    parser.add_argument("--dry-run", action="store_true", help="Validate and preview XML without posting")
    parser.add_argument("--actor", default="", help="Optional actor username for audit attribution")
    args = parser.parse_args()

    code, _ = run_pipeline(
        args.input_file,
        company=args.company,
        url=args.url,
        audit_dir=args.audit_dir,
        dry_run=args.dry_run,
        actor=args.actor,
    )
    return code


if __name__ == "__main__":
    sys.exit(main())
