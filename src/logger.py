"""Idempotent state tracking and append-only audit logging.

Maintains inside the audit directory (default: data/audit/):
- posted.json          Sorted list of successfully posted ref_no values (for idempotency)
- audit.jsonl          Append-only JSON Lines log of every posting attempt & raw Tally XML
- inputs/<timestamp>_  Archived copy of each processed input file for audit trail
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
from typing import Any

from config import AUDIT_DIR
from src.tally_client import TallyResponse


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def payload_sha256(xml_payload: str) -> str:
    """Compute a stable SHA-256 hex digest for an XML payload."""
    return hashlib.sha256(xml_payload.encode("utf-8")).hexdigest()


class AuditLogger:
    """Manages posted ref_no state, JSONL audit logs, and archived input files."""

    def __init__(self, audit_dir: str | Path = AUDIT_DIR) -> None:
        self.audit_dir = Path(audit_dir)
        self.posted_path = self.audit_dir / "posted.json"
        self.log_path = self.audit_dir / "audit.jsonl"
        self.inputs_dir = self.audit_dir / "inputs"
        self.audit_dir.mkdir(parents=True, exist_ok=True)
        self._posted: set[str] = self._load_posted()

    def _load_posted(self) -> set[str]:
        if not self.posted_path.exists():
            return set()
        raw = self.posted_path.read_text(encoding="utf-8").strip()
        if not raw:
            return set()
        data = json.loads(raw)
        if not isinstance(data, list):
            raise ValueError(f"Expected JSON list in {self.posted_path}")
        return {str(item) for item in data}

    def _save_posted(self) -> None:
        self.posted_path.write_text(
            json.dumps(sorted(self._posted), indent=2) + "\n",
            encoding="utf-8",
        )

    def is_posted(self, ref_no: str) -> bool:
        """True if ref_no has already been posted successfully."""
        return ref_no.strip() in self._posted

    @property
    def posted_refs(self) -> frozenset[str]:
        return frozenset(self._posted)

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
    ) -> dict[str, Any]:
        """Append one structured audit event to audit.jsonl and update posted.json on POSTED."""
        ref_clean = ref_no.strip()
        entry: dict[str, Any] = {
            "timestamp": _utc_now_iso(),
            "company": company,
            "ref_no": ref_clean,
            "voucher_type": voucher_type,
            "status": status,  # POSTED | SKIPPED | FAILED | DRY_RUN
            "payload_sha256": payload_sha256(payload_xml) if payload_xml else "",
            "created": response.created if response else 0,
            "altered": response.altered if response else 0,
            "deleted": response.deleted if response else 0,
            "errors": response.errors if response else 0,
            "exceptions": response.exceptions if response else 0,
            "line_errors": response.line_errors if response else [],
            "raw_response": response.raw_xml if response else "",
            "note": note,
        }

        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        if status == "POSTED" and ref_clean:
            self._posted.add(ref_clean)
            self._save_posted()

        return entry

    def read_events(self) -> list[dict[str, Any]]:
        """Read all recorded JSONL audit events (useful for reporting and tests)."""
        if not self.log_path.exists():
            return []
        events: list[dict[str, Any]] = []
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
        return events
