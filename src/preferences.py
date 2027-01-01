"""Persistent user preferences and helper to save manual corrections as rules."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re

import pandas as pd

from config import AUDIT_DIR, RULES_DIR, TALLY_COMPANY

PREFS_FILENAME = "preferences.json"
DEFAULT_RULES_PATH = RULES_DIR / "ledger_rules.csv"

_BOILERPLATE_TOKENS: frozenset[str] = frozenset(
    {
        "neft", "imps", "rtgs", "upi", "ach", "ecs", "nach", "mmt", "ift",
        "pos", "atm", "cr", "dr", "paid", "payment", "transfer", "from",
        "to", "by", "for", "ref", "utr", "txn", "bank", "inr", "rs",
        "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec", "jan",
    }
)


def extract_short_keyword(narration: str) -> str:
    """Pick the most recognizable merchant/party token from a bank narration.

    Example: ``"UPI/12345678/JIO/RECHARGE"`` -> ``"Jio"``.
    """
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9&]{2,}", str(narration or ""))
    for token in tokens:
        if token.casefold() in _BOILERPLATE_TOKENS:
            continue
        # Skip mixed alphanumeric ref/UTR tokens containing 3+ digits
        if sum(ch.isdigit() for ch in token) >= 3:
            continue
        return token.title() if token.isupper() else token
    return str(narration or "").strip()[:25]


@dataclass(frozen=True)
class UserPreferences:
    """Saved UI choices restored automatically on the next session."""

    company_name: str = TALLY_COMPANY
    bank_ledger: str = "HDFC Bank"
    bank_group: str = "Bank Accounts"
    output_cgst: str = "Output CGST"
    output_sgst: str = "Output SGST"
    output_igst: str = "Output IGST"
    input_cgst: str = "Input CGST"
    input_sgst: str = "Input SGST"
    input_igst: str = "Input IGST"


def load_preferences(audit_dir: str | Path = AUDIT_DIR) -> UserPreferences:
    """Load saved preferences from `<audit_dir>/preferences.json`, falling back to defaults."""
    path = Path(audit_dir) / PREFS_FILENAME
    if not path.exists():
        return UserPreferences()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return UserPreferences()
        defaults = asdict(UserPreferences())
        merged = {
            key: str(raw[key]).strip() if key in raw and str(raw[key]).strip() else val
            for key, val in defaults.items()
        }
        return UserPreferences(**merged)
    except (OSError, ValueError, TypeError):
        return UserPreferences()


def save_preferences(prefs: UserPreferences, audit_dir: str | Path = AUDIT_DIR) -> Path:
    """Persist user preferences to `<audit_dir>/preferences.json`."""
    target_dir = Path(audit_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / PREFS_FILENAME
    path.write_text(json.dumps(asdict(prefs), indent=2) + "\n", encoding="utf-8")
    return path


def save_ledger_rule(
    rules_path: str | Path = DEFAULT_RULES_PATH,
    *,
    keyword: str,
    voucher_type: str,
    debit_ledger: str,
    debit_group: str,
    credit_ledger: str,
    credit_group: str,
    confidence: str = "HIGH",
    priority: int = 20,
    direction: str = "",
) -> bool:
    """Append a new keyword rule to `ledger_rules.csv` if not already present.

    Returns `True` if added, `False` if a matching `(keyword, direction)` already exists.
    """
    kw = keyword.strip()
    if not kw:
        raise ValueError("Keyword cannot be blank.")
    dir_clean = direction.strip().upper()
    if dir_clean not in {"", "WITHDRAWAL", "DEPOSIT"}:
        raise ValueError(f"Invalid direction '{direction}'.")

    path = Path(rules_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = [
        "keyword",
        "voucher_type",
        "debit_ledger",
        "debit_group",
        "credit_ledger",
        "credit_group",
        "confidence",
        "priority",
        "direction",
    ]
    if path.exists():
        df = pd.read_csv(path)
        for col in cols:
            if col not in df.columns:
                df[col] = ""
        df = df[cols]
    else:
        df = pd.DataFrame(columns=cols)

    existing_keys = {
        (
            str(r["keyword"]).strip().casefold(),
            "" if pd.isna(r["direction"]) else str(r["direction"]).strip().upper(),
        )
        for _, r in df.iterrows()
    }
    if (kw.casefold(), dir_clean) in existing_keys:
        return False

    new_row = pd.DataFrame(
        [
            {
                "keyword": kw,
                "voucher_type": voucher_type.strip(),
                "debit_ledger": debit_ledger.strip(),
                "debit_group": debit_group.strip(),
                "credit_ledger": credit_ledger.strip(),
                "credit_group": credit_group.strip(),
                "confidence": confidence.strip().upper() if confidence else "HIGH",
                "priority": int(priority),
                "direction": dir_clean,
            }
        ]
    )
    updated = pd.concat([df, new_row], ignore_index=True)
    updated.to_csv(path, index=False)
    return True


BANK_PROFILES_FILENAME = "bank_profiles.json"


@dataclass(frozen=True)
class BankProfile:
    """Saved bank statement profile remembering ledger, group, and column mapping."""

    name: str
    bank_ledger: str
    bank_group: str = "Bank Accounts"
    date_col: str = ""
    desc_col: str = ""
    debit_col: str = ""
    credit_col: str = ""
    ref_col: str = ""


def load_bank_profiles(audit_dir: str | Path = AUDIT_DIR) -> dict[str, BankProfile]:
    """Load saved bank profiles from `<audit_dir>/bank_profiles.json`."""
    path = Path(audit_dir) / BANK_PROFILES_FILENAME
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        profiles: dict[str, BankProfile] = {}
        for key, item in raw.items():
            if not isinstance(item, dict):
                continue
            pname = str(item.get("name") or key).strip()
            if not pname:
                continue
            profiles[pname] = BankProfile(
                name=pname,
                bank_ledger=str(item.get("bank_ledger", "")).strip(),
                bank_group=str(item.get("bank_group", "Bank Accounts")).strip() or "Bank Accounts",
                date_col=str(item.get("date_col", "")).strip(),
                desc_col=str(item.get("desc_col", "")).strip(),
                debit_col=str(item.get("debit_col", "")).strip(),
                credit_col=str(item.get("credit_col", "")).strip(),
                ref_col=str(item.get("ref_col", "")).strip(),
            )
        return profiles
    except (OSError, ValueError, TypeError):
        return {}


def save_bank_profile(profile: BankProfile, audit_dir: str | Path = AUDIT_DIR) -> Path:
    """Create or update a saved bank profile in `<audit_dir>/bank_profiles.json`."""
    name = profile.name.strip()
    if not name:
        raise ValueError("Profile name cannot be blank.")
    profiles = load_bank_profiles(audit_dir)
    profiles[name] = BankProfile(
        name=name,
        bank_ledger=profile.bank_ledger.strip(),
        bank_group=profile.bank_group.strip() or "Bank Accounts",
        date_col=profile.date_col.strip(),
        desc_col=profile.desc_col.strip(),
        debit_col=profile.debit_col.strip(),
        credit_col=profile.credit_col.strip(),
        ref_col=profile.ref_col.strip(),
    )
    target_dir = Path(audit_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / BANK_PROFILES_FILENAME
    payload = {k: asdict(v) for k, v in sorted(profiles.items())}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def delete_bank_profile(name: str, audit_dir: str | Path = AUDIT_DIR) -> bool:
    """Delete a saved bank profile by name. Returns True if it existed."""
    profiles = load_bank_profiles(audit_dir)
    if name not in profiles:
        return False
    del profiles[name]
    path = Path(audit_dir) / BANK_PROFILES_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: asdict(v) for k, v in sorted(profiles.items())}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return True


BANK_DRAFT_FILENAME = "draft_bank.json"


def save_bank_draft(
    *,
    filename: str,
    bank_ledger: str,
    bank_group: str,
    rows: list[dict],
    audit_dir: str | Path = AUDIT_DIR,
) -> Path:
    """Persist an in-progress bank statement review table so closing the app keeps edits."""
    from datetime import datetime, timezone

    target_dir = Path(audit_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / BANK_DRAFT_FILENAME
    payload = {
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "filename": filename,
        "bank_ledger": bank_ledger,
        "bank_group": bank_group,
        "rows": rows,
    }
    path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
    return path


def load_bank_draft(audit_dir: str | Path = AUDIT_DIR) -> dict | None:
    """Load the saved bank statement draft if present and valid."""
    path = Path(audit_dir) / BANK_DRAFT_FILENAME
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("rows"), list):
            return None
        return raw
    except (OSError, ValueError, TypeError):
        return None


def clear_bank_draft(audit_dir: str | Path = AUDIT_DIR) -> bool:
    """Delete the saved bank statement draft if it exists."""
    path = Path(audit_dir) / BANK_DRAFT_FILENAME
    if not path.exists():
        return False
    path.unlink(missing_ok=True)
    return True
