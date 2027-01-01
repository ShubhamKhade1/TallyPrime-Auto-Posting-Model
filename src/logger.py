"""Idempotent state tracking and append-only audit logging.

Persists state in the unified SQLite/PostgreSQL database (``src/db.py``) while
maintaining backward-compatible artifacts inside the audit directory (default:
``data/audit/``):
- posted.json          Sorted list of successfully posted ref_no values (synced from DB)
- audit.jsonl          Append-only JSON Lines log of every posting/auth/staging event
- inputs/<timestamp>_  Archived copy of each processed input file for audit trail
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
from typing import Any
import uuid

from config import AUDIT_DIR
from src.db import Database, migrate_legacy_audit_dir
from src.tally_client import TallyResponse


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def payload_sha256(xml_payload: str) -> str:
    """Compute a stable SHA-256 hex digest for an XML payload."""
    return hashlib.sha256(xml_payload.encode("utf-8")).hexdigest()


class AuditLogger:
    """Manages posted ref_no state, DB + JSONL audit logs, and archived input files."""

    def __init__(
        self,
        audit_dir: str | Path = AUDIT_DIR,
        *,
        db: Database | None = None,
        database_url: str | None = None,
        auto_migrate: bool = True,
    ) -> None:
        self.audit_dir = Path(audit_dir)
        self.posted_path = self.audit_dir / "posted.json"
        self.log_path = self.audit_dir / "audit.jsonl"
        self.inputs_dir = self.audit_dir / "inputs"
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

        self._posted: set[str] = self._load_posted()

    def _load_posted(self) -> set[str]:
        rows = self.db.fetchall("SELECT DISTINCT ref_no FROM posted ORDER BY ref_no")
        return {str(row["ref_no"]) for row in rows if str(row.get("ref_no", "")).strip()}

    def _save_posted(self) -> None:
        rows = self.db.fetchall("SELECT DISTINCT ref_no FROM posted ORDER BY ref_no")
        refs = [str(row["ref_no"]) for row in rows if str(row.get("ref_no", "")).strip()]
        self._posted = set(refs)
        self.posted_path.write_text(
            json.dumps(refs, indent=2) + "\n",
            encoding="utf-8",
        )

    def is_posted(self, ref_no: str, company: str | None = None) -> bool:
        """True if ref_no has already been posted successfully (scoped to company when provided)."""
        ref_clean = ref_no.strip()
        if not ref_clean:
            return False
        if company is None:
            row = self.db.fetchone(
                "SELECT 1 AS found FROM posted WHERE ref_no = ? LIMIT 1",
                (ref_clean,),
            )
        else:
            row = self.db.fetchone(
                "SELECT 1 AS found FROM posted WHERE (company = ? OR company = '') AND ref_no = ? LIMIT 1",
                (company.strip(), ref_clean),
            )
        return row is not None

    @property
    def posted_refs(self) -> frozenset[str]:
        return frozenset(self._load_posted())

    def archive_input_file(self, source_path: str | Path) -> Path:
        """Copy the processed input file into audit/inputs/ with a UTC timestamp prefix."""
        src = Path(source_path)
        self.inputs_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = self.inputs_dir / f"{stamp}_{src.name}"
        shutil.copy2(src, dest)
        return dest

    def record(
        self,
        *,
        ref_no: str,
        voucher_type: str,
        status: str,
        company: str,
        payload_xml: str = "",
        response: TallyResponse | None = None,
        note: str = "",
        actor_username: str = "",
        actor_role: str = "",
        staged_voucher_id: int | None = None,
        amount: float = 0.0,
    ) -> dict[str, Any]:
        """Record one structured audit event to DB and audit.jsonl, and update posted on POSTED."""
        ref_clean = ref_no.strip()
        timestamp = _utc_now_iso()
        event_uid = uuid.uuid4().hex
        p_hash = payload_sha256(payload_xml) if payload_xml else ""
        created = response.created if response else 0
        altered = response.altered if response else 0
        deleted = response.deleted if response else 0
        errors = response.errors if response else 0
        exceptions = response.exceptions if response else 0
        line_errors = list(response.line_errors) if response else []
        raw_response = response.raw_xml if response else ""
        amt = float(amount or 0.0)

        entry: dict[str, Any] = {
            "event_uid": event_uid,
            "timestamp": timestamp,
            "company": company,
            "ref_no": ref_clean,
            "voucher_type": voucher_type,
            "status": status,
            "actor_username": actor_username,
            "actor_role": actor_role,
            "staged_voucher_id": staged_voucher_id,
            "amount": amt,
            "payload_sha256": p_hash,
            "created": created,
            "altered": altered,
            "deleted": deleted,
            "errors": errors,
            "exceptions": exceptions,
            "line_errors": line_errors,
            "raw_response": raw_response,
            "note": note,
        }

        line_errors_json = json.dumps(line_errors, ensure_ascii=False)
        with self.db.transaction():
            self.db.execute(
                """
                INSERT INTO audit (
                    event_uid, timestamp, company, ref_no, voucher_type, status,
                    actor_username, actor_role, staged_voucher_id, amount,
                    payload_sha256, created, altered, deleted, errors, exceptions,
                    line_errors_json, raw_response, note
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_uid) DO NOTHING
                """,
                (
                    event_uid,
                    timestamp,
                    company,
                    ref_clean,
                    voucher_type,
                    status,
                    actor_username,
                    actor_role,
                    staged_voucher_id,
                    amt,
                    p_hash,
                    created,
                    altered,
                    deleted,
                    errors,
                    exceptions,
                    line_errors_json,
                    raw_response,
                    note,
                ),
            )
            if status == "POSTED" and ref_clean:
                self.db.execute(
                    """
                    INSERT INTO posted (
                        company, ref_no, voucher_type, amount,
                        payload_sha256, posted_by, posted_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(company, ref_no) DO NOTHING
                    """,
                    (
                        company,
                        ref_clean,
                        voucher_type,
                        amt,
                        p_hash,
                        actor_username,
                        timestamp,
                    ),
                )

        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        if status == "POSTED" and ref_clean:
            self._save_posted()

        return entry

    def read_events(
        self,
        *,
        status: str | None = None,
        company: str | None = None,
        actor_username: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Read recorded audit events from the database (oldest to newest)."""
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if company is not None:
            clauses.append("company = ?")
            params.append(company)
        if actor_username is not None:
            clauses.append("actor_username = ?")
            params.append(actor_username)

        sql = (
            "SELECT event_uid, timestamp, company, ref_no, voucher_type, status, "
            "actor_username, actor_role, staged_voucher_id, amount, payload_sha256, "
            "created, altered, deleted, errors, exceptions, line_errors_json, "
            "raw_response, note FROM audit"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        rows = self.db.fetchall(sql, params)
        events: list[dict[str, Any]] = []
        for row in rows:
            raw_le = row.get("line_errors_json", "[]")
            try:
                line_errors = json.loads(raw_le) if raw_le else []
            except (TypeError, ValueError):
                line_errors = []
            if not isinstance(line_errors, list):
                line_errors = [str(line_errors)]
            events.append(
                {
                    "event_uid": row.get("event_uid", ""),
                    "timestamp": row.get("timestamp", ""),
                    "company": row.get("company", ""),
                    "ref_no": row.get("ref_no", ""),
                    "voucher_type": row.get("voucher_type", ""),
                    "status": row.get("status", ""),
                    "actor_username": row.get("actor_username", ""),
                    "actor_role": row.get("actor_role", ""),
                    "staged_voucher_id": row.get("staged_voucher_id"),
                    "amount": float(row.get("amount", 0.0) or 0.0),
                    "payload_sha256": row.get("payload_sha256", ""),
                    "created": int(row.get("created", 0) or 0),
                    "altered": int(row.get("altered", 0) or 0),
                    "deleted": int(row.get("deleted", 0) or 0),
                    "errors": int(row.get("errors", 0) or 0),
                    "exceptions": int(row.get("exceptions", 0) or 0),
                    "line_errors": line_errors,
                    "raw_response": row.get("raw_response", ""),
                    "note": row.get("note", ""),
                }
            )
        return events
