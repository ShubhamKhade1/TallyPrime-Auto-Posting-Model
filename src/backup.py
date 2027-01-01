"""One-click ZIP backup and restore for rules, settings, and posting history."""

from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import zipfile

from config import AUDIT_DIR, RULES_DIR

_ALLOWED_AUDIT_FILES: tuple[str, ...] = (
    "preferences.json",
    "bank_profiles.json",
    "draft_bank.json",
    "posted.json",
    "audit.jsonl",
    "errors.jsonl",
    "tally_poster.db",
)
_ALLOWED_RULES_FILES: tuple[str, ...] = ("ledger_rules.csv",)


def create_backup_zip(
    audit_dir: str | Path = AUDIT_DIR,
    rules_dir: str | Path = RULES_DIR,
) -> bytes:
    """Create an in-memory ZIP archive containing rules, settings, and posting history."""
    a_dir = Path(audit_dir)
    r_dir = Path(rules_dir)
    buf = BytesIO()
    included: list[str] = []

    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname in _ALLOWED_RULES_FILES:
            fpath = r_dir / fname
            if fpath.is_file():
                arc = f"rules/{fname}"
                zf.write(fpath, arcname=arc)
                included.append(arc)

        for fname in _ALLOWED_AUDIT_FILES:
            fpath = a_dir / fname
            if fpath.is_file():
                arc = f"audit/{fname}"
                zf.write(fpath, arcname=arc)
                included.append(arc)

        manifest = {
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "files": included,
        }
        zf.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")

    return buf.getvalue()


def restore_backup_zip(
    zip_bytes: bytes,
    audit_dir: str | Path = AUDIT_DIR,
    rules_dir: str | Path = RULES_DIR,
) -> list[str]:
    """Safely restore rules, settings, and posting history from a backup ZIP.

    Only whitelisted files under `rules/` and `audit/` are extracted.
    """
    a_dir = Path(audit_dir)
    r_dir = Path(rules_dir)
    a_dir.mkdir(parents=True, exist_ok=True)
    r_dir.mkdir(parents=True, exist_ok=True)
    restored: list[str] = []

    with zipfile.ZipFile(BytesIO(zip_bytes), mode="r") as zf:
        for info in zf.infolist():
            member = info.filename.replace("\\", "/")
            pure = PurePosixPath(member)
            if pure.is_absolute() or ".." in pure.parts or info.is_dir():
                raise ValueError(f"Unsafe path in backup archive: {info.filename!r}")
            if len(pure.parts) != 2:
                continue
            folder, fname = pure.parts
            if folder == "rules" and fname in _ALLOWED_RULES_FILES:
                dest = r_dir / fname
            elif folder == "audit" and fname in _ALLOWED_AUDIT_FILES:
                dest = a_dir / fname
            else:
                continue
            dest.write_bytes(zf.read(info.filename))
            restored.append(f"{folder}/{fname}")

    return sorted(restored)
