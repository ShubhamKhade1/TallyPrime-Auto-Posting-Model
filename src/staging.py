"""Staged voucher preparation, approval/rejection, and TallyPrime posting workflow."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import sqlite3
from typing import Any
import uuid

from src.auth import User, require_permission
from src.db import Database
from src.error_handler import ErrorLogger, explain_error
from src.gst_vouchers import (
    GSTInvoice,
    GSTLineItem,
    build_gst_voucher_xml,
    check_gst_masters,
)
from src.logger import AuditLogger
from src.masters import (
    build_master_sync_plan,
    create_missing_ledgers,
    fetch_existing_groups,
    fetch_existing_ledgers,
)
from src.tally_client import TallyClient
from src.validator import RowValidationResult
from src.voucher_builder import build_core_voucher_from_row


VALID_STAGING_MODES: frozenset[str] = frozenset(
    {"CORE", "GST", "BANK", "ITEM_GST", "CREDIT_NOTE", "DEBIT_NOTE"}
)
_CORE_MODES: frozenset[str] = frozenset({"CORE", "BANK"})
_GST_MODES: frozenset[str] = frozenset({"GST", "ITEM_GST", "CREDIT_NOTE", "DEBIT_NOTE"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_unique_violation(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.IntegrityError):
        return "unique" in str(exc).casefold()
    return (
        exc.__class__.__name__ == "UniqueViolation"
        or getattr(exc, "sqlstate", None) == "23505"
    )


@dataclass(frozen=True)
class StagedVoucherInput:
    """Input payload for staging one validated voucher for approval."""

    company: str
    mode: str
    ref_no: str
    voucher_type: str
    voucher_date: str
    amount: float
    payload_json: dict[str, Any] | str
    payload_xml: str = ""


@dataclass(frozen=True)
class StagedVoucher:
    """Persisted staged voucher record from ``staged_vouchers``."""

    id: int
    batch_id: str
    company: str
    mode: str
    ref_no: str
    voucher_type: str
    voucher_date: str
    amount: float
    payload_json: str
    payload_xml: str
    status: str
    staged_by: str
    staged_at: str
    reviewed_by: str
    reviewed_at: str
    review_note: str
    posted_at: str


def _row_to_staged_voucher(row: Mapping[str, Any]) -> StagedVoucher:
    return StagedVoucher(
        id=int(row["id"]),
        batch_id=str(row["batch_id"]),
        company=str(row["company"]),
        mode=str(row["mode"]),
        ref_no=str(row["ref_no"]),
        voucher_type=str(row["voucher_type"]),
        voucher_date=str(row["voucher_date"]),
        amount=float(row["amount"]),
        payload_json=str(row["payload_json"]),
        payload_xml=str(row.get("payload_xml", "")),
        status=str(row["status"]),
        staged_by=str(row["staged_by"]),
        staged_at=str(row["staged_at"]),
        reviewed_by=str(row.get("reviewed_by", "")),
        reviewed_at=str(row.get("reviewed_at", "")),
        review_note=str(row.get("review_note", "")),
        posted_at=str(row.get("posted_at", "")),
    )


def _gst_invoice_from_payload(payload: Mapping[str, Any]) -> GSTInvoice:
    raw_items = payload.get("items") or ()
    items = tuple(
        GSTLineItem(
            item_name=str(item["item_name"]),
            hsn_sac=str(item["hsn_sac"]),
            quantity=Decimal(str(item["quantity"])),
            unit=str(item["unit"]),
            rate=Decimal(str(item["rate"])),
            gst_rate=(
                Decimal(str(item["gst_rate"]))
                if item.get("gst_rate") is not None and str(item.get("gst_rate")).strip() != ""
                else None
            ),
            base_ledger=str(item.get("base_ledger", "")),
        )
        for item in raw_items
    )
    return GSTInvoice(
        ref_no=str(payload["ref_no"]),
        date=str(payload["date"]),
        voucher_type=str(payload["voucher_type"]),
        party_ledger=str(payload["party_ledger"]),
        base_ledger=str(payload.get("base_ledger", "")),
        taxable_amount=Decimal(str(payload.get("taxable_amount", "0.00"))),
        gst_type=str(payload["gst_type"]),
        gst_rate=Decimal(str(payload.get("gst_rate", "0"))),
        narration=str(payload.get("narration", "")),
        bill_ref_type=str(payload.get("bill_ref_type", "New Ref")),
        bill_name=str(payload.get("bill_name", "")),
        cgst_ledger=str(payload.get("cgst_ledger", "")),
        sgst_ledger=str(payload.get("sgst_ledger", "")),
        igst_ledger=str(payload.get("igst_ledger", "")),
        items=items,
    )


class StagingService:
    """Manages STAGED -> APPROVED/REJECTED -> POSTED/FAILED voucher workflow."""

    def __init__(
        self,
        db: Database,
        audit_logger: AuditLogger,
        error_logger: ErrorLogger | None = None,
    ) -> None:
        self.db = db
        self.audit_logger = audit_logger
        self.error_logger = error_logger
        self.db.ensure_schema()

    def _get_staged_row(self, staged_id: int) -> dict[str, Any]:
        row = self.db.fetchone(
            "SELECT * FROM staged_vouchers WHERE id = ?",
            (int(staged_id),),
        )
        if row is None:
            raise ValueError(f"Staged voucher {staged_id} not found.")
        return row

    def stage_vouchers(
        self,
        items: Sequence[StagedVoucherInput],
        *,
        actor: User,
        batch_id: str | None = None,
    ) -> list[StagedVoucher]:
        """Stage validated vouchers for approval (preparer role only)."""
        require_permission(actor, "stage_voucher")
        if not items:
            return []

        eff_batch_id = (batch_id or "").strip() or uuid.uuid4().hex
        now = _utc_now_iso()

        seen_in_batch: set[tuple[str, str]] = set()
        normalized_items: list[tuple[StagedVoucherInput, str, str, str, str]] = []

        for item in items:
            company = str(item.company or "").strip()
            if not company:
                raise ValueError("Company cannot be blank when staging a voucher.")

            mode = str(item.mode or "").strip().upper()
            if mode not in VALID_STAGING_MODES:
                raise ValueError(
                    f"Unsupported staging mode {item.mode!r}. "
                    f"Allowed: {', '.join(sorted(VALID_STAGING_MODES))}."
                )

            ref_no = str(item.ref_no or "").strip()
            if not ref_no:
                raise ValueError("Duplicate ref_no or blank ref_no: ref_no cannot be blank.")

            batch_key = (company.casefold(), ref_no.casefold())
            if batch_key in seen_in_batch:
                raise ValueError(
                    f"Duplicate ref_no '{ref_no}' in staging batch for company '{company}'."
                )
            seen_in_batch.add(batch_key)

            if isinstance(item.payload_json, str):
                payload_str = item.payload_json
            else:
                payload_str = json.dumps(item.payload_json, ensure_ascii=False)

            normalized_items.append((item, company, mode, ref_no, payload_str))

        staged_records: list[StagedVoucher] = []
        try:
            with self.db.transaction(immediate=True):
                for item, company, mode, ref_no, payload_str in normalized_items:
                    if self.audit_logger.is_posted(ref_no, company=company):
                        raise ValueError(
                            f"Voucher '{ref_no}' is already posted for company '{company}'."
                        )

                    active = self.db.fetchone(
                        """
                        SELECT id, status
                        FROM staged_vouchers
                        WHERE company = ? AND LOWER(ref_no) = ?
                          AND status IN ('STAGED', 'APPROVED', 'POSTING')
                        LIMIT 1
                        """,
                        (company, ref_no.casefold()),
                    )
                    if active is not None:
                        raise ValueError(
                            f"Voucher '{ref_no}' for company '{company}' already has an active "
                            f"{active['status']} entry (id={active['id']})."
                        )

                    vtype = str(item.voucher_type).strip()
                    vdate = str(item.voucher_date).strip()
                    amt = float(item.amount)
                    new_id = self.db.insert_returning_id(
                        """
                        INSERT INTO staged_vouchers (
                            batch_id, company, mode, ref_no, voucher_type, voucher_date,
                            amount, payload_json, payload_xml, status, staged_by, staged_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'STAGED', ?, ?)
                        """,
                        (
                            eff_batch_id,
                            company,
                            mode,
                            ref_no,
                            vtype,
                            vdate,
                            amt,
                            payload_str,
                            item.payload_xml,
                            actor.username,
                            now,
                        ),
                    )
                    staged_records.append(
                        StagedVoucher(
                            id=new_id,
                            batch_id=eff_batch_id,
                            company=company,
                            mode=mode,
                            ref_no=ref_no,
                            voucher_type=vtype,
                            voucher_date=vdate,
                            amount=amt,
                            payload_json=payload_str,
                            payload_xml=item.payload_xml,
                            status="STAGED",
                            staged_by=actor.username,
                            staged_at=now,
                            reviewed_by="",
                            reviewed_at="",
                            review_note="",
                            posted_at="",
                        )
                    )
        except Exception as exc:
            if _is_unique_violation(exc):
                raise ValueError(
                    "Voucher already has an active STAGED or APPROVED entry."
                ) from exc
            raise

        for rec in staged_records:
            self.audit_logger.record(
                ref_no=rec.ref_no,
                voucher_type=rec.voucher_type,
                status="STAGED",
                company=rec.company,
                payload_xml=rec.payload_xml,
                note=f"Staged in batch {rec.batch_id} ({rec.mode})",
                actor_username=actor.username,
                actor_role=actor.role,
                staged_voucher_id=rec.id,
                amount=rec.amount,
            )

        return staged_records

    def approve_voucher(
        self,
        staged_id: int,
        *,
        actor: User,
        note: str = "",
    ) -> StagedVoucher:
        """Approve a STAGED voucher (approver role only)."""
        require_permission(actor, "approve_voucher")
        now = _utc_now_iso()
        with self.db.transaction(immediate=True):
            res = self.db.execute(
                """
                UPDATE staged_vouchers
                SET status = 'APPROVED', reviewed_by = ?, reviewed_at = ?, review_note = ?
                WHERE id = ? AND status = 'STAGED'
                """,
                (actor.username, now, note, int(staged_id)),
            )
            if res.rowcount != 1:
                row = self._get_staged_row(staged_id)
                raise ValueError(
                    f"Cannot approve voucher {staged_id}: status is '{row['status']}', expected 'STAGED'."
                )
            updated = _row_to_staged_voucher(self._get_staged_row(staged_id))

        self.audit_logger.record(
            ref_no=updated.ref_no,
            voucher_type=updated.voucher_type,
            status="APPROVED",
            company=updated.company,
            payload_xml=updated.payload_xml,
            note=note,
            actor_username=actor.username,
            actor_role=actor.role,
            staged_voucher_id=updated.id,
            amount=updated.amount,
        )
        return updated

    def reject_voucher(
        self,
        staged_id: int,
        *,
        actor: User,
        note: str = "",
    ) -> StagedVoucher:
        """Reject a STAGED or APPROVED voucher (approver role only)."""
        require_permission(actor, "reject_voucher")
        now = _utc_now_iso()
        with self.db.transaction(immediate=True):
            res = self.db.execute(
                """
                UPDATE staged_vouchers
                SET status = 'REJECTED', reviewed_by = ?, reviewed_at = ?, review_note = ?
                WHERE id = ? AND status IN ('STAGED', 'APPROVED')
                """,
                (actor.username, now, note, int(staged_id)),
            )
            if res.rowcount != 1:
                row = self._get_staged_row(staged_id)
                raise ValueError(
                    f"Cannot reject voucher {staged_id}: status is '{row['status']}', "
                    "expected 'STAGED' or 'APPROVED'."
                )
            updated = _row_to_staged_voucher(self._get_staged_row(staged_id))

        self.audit_logger.record(
            ref_no=updated.ref_no,
            voucher_type=updated.voucher_type,
            status="REJECTED",
            company=updated.company,
            payload_xml=updated.payload_xml,
            note=note,
            actor_username=actor.username,
            actor_role=actor.role,
            staged_voucher_id=updated.id,
            amount=updated.amount,
        )
        return updated

    def retry_failed_voucher(
        self,
        staged_id: int,
        *,
        actor: User,
        client: TallyClient,
    ) -> dict[str, Any]:
        """Reset a FAILED voucher back to APPROVED and attempt posting again."""
        require_permission(actor, "post_voucher")
        with self.db.transaction(immediate=True):
            claim = self.db.execute(
                """
                UPDATE staged_vouchers
                SET status = 'APPROVED'
                WHERE id = ? AND status = 'FAILED'
                """,
                (int(staged_id),),
            )
            if claim.rowcount != 1:
                row = self._get_staged_row(staged_id)
                raise ValueError(
                    f"Only FAILED vouchers can be retried (current status: '{row['status']}')."
                )
        return self.post_approved_voucher(staged_id, actor=actor, client=client)

    def post_approved_voucher(
        self,
        staged_id: int,
        *,
        actor: User,
        client: TallyClient,
    ) -> dict[str, Any]:
        """Run pre-post master checks/sync and post an APPROVED voucher to TallyPrime."""
        require_permission(actor, "post_voucher")
        with self.db.transaction(immediate=True):
            claim = self.db.execute(
                """
                UPDATE staged_vouchers
                SET status = 'POSTING'
                WHERE id = ? AND status = 'APPROVED'
                """,
                (int(staged_id),),
            )
            if claim.rowcount != 1:
                row = self._get_staged_row(staged_id)
                raise ValueError(
                    f"Only APPROVED vouchers can be posted (current status: '{row['status']}')."
                )
            row = self._get_staged_row(staged_id)

        ref_no = str(row["ref_no"])
        company = str(row["company"])
        vtype = str(row["voucher_type"])
        mode = str(row["mode"]).strip().upper()
        amount = float(row["amount"])
        payload_xml = str(row.get("payload_xml", ""))

        try:
            if self.audit_logger.is_posted(ref_no, company=company):
                now = _utc_now_iso()
                self.db.execute(
                    "UPDATE staged_vouchers SET status = 'POSTED', posted_at = ? WHERE id = ?",
                    (now, int(staged_id)),
                )
                self.audit_logger.record(
                    ref_no=ref_no,
                    voucher_type=vtype,
                    status="SKIPPED",
                    company=company,
                    payload_xml=payload_xml,
                    note="Already posted",
                    actor_username=actor.username,
                    actor_role=actor.role,
                    staged_voucher_id=int(staged_id),
                    amount=amount,
                )
                return {
                    "status": "SKIPPED",
                    "staged_id": int(staged_id),
                    "ref_no": ref_no,
                    "note": "Already posted",
                }

            payload = json.loads(str(row["payload_json"]))

            if mode in _CORE_MODES:
                row_res = RowValidationResult(row_index=1, ref_no=ref_no, data=payload)
                existing_ledgers = fetch_existing_ledgers(client)
                existing_groups = fetch_existing_groups(client)
                plan = build_master_sync_plan([row_res], existing_ledgers, existing_groups)
                if plan.has_conflicts:
                    conflict_msg = "; ".join(
                        f"[{c.status}] {c.name}: {c.reason}" for c in plan.conflicts
                    )
                    raise ValueError(f"Master check conflict: {conflict_msg}")
                if plan.to_create:
                    created_results = create_missing_ledgers(client, plan)
                    for item, ledger_resp in created_results:
                        if not ledger_resp.ok:
                            raise ValueError(
                                f"Failed to create ledger '{item.name}': {ledger_resp.summary()}"
                            )
                if not payload_xml.strip():
                    payload_xml = build_core_voucher_from_row(row_res)

            elif mode in _GST_MODES:
                invoice = _gst_invoice_from_payload(payload)
                existing_ledgers = fetch_existing_ledgers(client)
                checks = check_gst_masters([invoice], existing_ledgers)
                non_existing = [c for c in checks if c.status != "EXISTS"]
                if non_existing:
                    details = "; ".join(
                        f"Ledger '{c.ledger}' ({c.status}): {c.details}"
                        for c in non_existing
                    )
                    raise ValueError(
                        f"GST master check failed (auto-creation disabled): {details}"
                    )
                if not payload_xml.strip():
                    payload_xml = build_gst_voucher_xml(invoice)

            else:
                raise ValueError(f"Unsupported staging mode '{mode}'.")

            resp = client.import_data("Vouchers", payload_xml)
        except Exception as exc:
            self.db.execute(
                "UPDATE staged_vouchers SET status = 'FAILED' WHERE id = ?",
                (int(staged_id),),
            )
            self.audit_logger.record(
                ref_no=ref_no,
                voucher_type=vtype,
                status="FAILED",
                company=company,
                payload_xml=payload_xml,
                note=str(exc),
                actor_username=actor.username,
                actor_role=actor.role,
                staged_voucher_id=int(staged_id),
                amount=amount,
            )
            friendly = (
                self.error_logger.record(
                    exc,
                    source="STAGING",
                    ref_no=ref_no,
                    company=company,
                    context=f"staged_id={staged_id}",
                    actor_username=actor.username,
                )
                if self.error_logger is not None
                else explain_error(exc)
            )
            return {
                "status": "FAILED",
                "staged_id": int(staged_id),
                "ref_no": ref_no,
                "error": friendly.format_inline(),
                "friendly_error": friendly,
            }

        if resp.posted:
            now = _utc_now_iso()
            self.db.execute(
                "UPDATE staged_vouchers SET status = 'POSTED', posted_at = ? WHERE id = ?",
                (now, int(staged_id)),
            )
            self.audit_logger.record(
                ref_no=ref_no,
                voucher_type=vtype,
                status="POSTED",
                company=company,
                payload_xml=payload_xml,
                response=resp,
                actor_username=actor.username,
                actor_role=actor.role,
                staged_voucher_id=int(staged_id),
                amount=amount,
            )
            return {
                "status": "POSTED",
                "staged_id": int(staged_id),
                "ref_no": ref_no,
                "response": resp,
            }

        err_text = "; ".join(resp.line_errors) if resp.line_errors else resp.summary()
        self.db.execute(
            "UPDATE staged_vouchers SET status = 'FAILED' WHERE id = ?",
            (int(staged_id),),
        )
        self.audit_logger.record(
            ref_no=ref_no,
            voucher_type=vtype,
            status="FAILED",
            company=company,
            payload_xml=payload_xml,
            response=resp,
            note=err_text,
            actor_username=actor.username,
            actor_role=actor.role,
            staged_voucher_id=int(staged_id),
            amount=amount,
        )
        friendly = (
            self.error_logger.record(
                err_text,
                source="STAGING",
                ref_no=ref_no,
                company=company,
                context=f"staged_id={staged_id}",
                actor_username=actor.username,
            )
            if self.error_logger is not None
            else explain_error(err_text)
        )
        return {
            "status": "FAILED",
            "staged_id": int(staged_id),
            "ref_no": ref_no,
            "response": resp,
            "error": friendly.format_inline(),
            "friendly_error": friendly,
        }

    def list_staged(
        self,
        *,
        status: str | None = None,
        company: str | None = None,
    ) -> list[StagedVoucher]:
        """List staged vouchers ordered by id ASC with optional status/company filters."""
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if company is not None:
            clauses.append("company = ?")
            params.append(company)

        sql = "SELECT * FROM staged_vouchers"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id ASC"
        rows = self.db.fetchall(sql, params)
        return [_row_to_staged_voucher(r) for r in rows]
