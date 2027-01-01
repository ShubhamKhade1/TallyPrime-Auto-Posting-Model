"""Persistent user preferences and helper to save manual corrections as rules."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path

import pandas as pd

from config import AUDIT_DIR, RULES_DIR, TALLY_COMPANY

PREFS_FILENAME = "preferences.json"
DEFAULT_RULES_PATH = RULES_DIR / "ledger_rules.csv"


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
