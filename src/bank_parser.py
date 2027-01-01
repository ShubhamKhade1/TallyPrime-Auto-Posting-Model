"""Generic bank statement parser & rule-based mapper for TallyPrime Auto-Posting.

Converts raw CSV/Excel bank statements (Withdrawals / Deposits) into standard
two-line voucher rows compatible with `src.validator.validate_dataframe`,
`src.masters.build_master_sync_plan`, and `src.voucher_builder`.

Key design choices:
- Auto-detects common Indian & international bank column names (`Date`, `Narration`,
  `Withdrawal Amt.`, `Deposit Amt.`, `Chq./Ref.No.`, etc.).
- Assigns deterministic `ref_no` values so re-uploading the same statement is
  idempotent with `posted.json`.
- Uses `src.mapper` (`data/rules/ledger_rules.csv`) rules-first:
  - HIGH confidence matches auto-fill counterparty ledger, group & voucher type.
  - LOW confidence or unmatched rows are flagged `NEEDS_REVIEW` for inline editing
    before posting—never auto-posted blindly.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Iterable

import pandas as pd

from src.mapper import LedgerRule, suggest_ledger
from src.validator import _is_blank, _parse_date

_DATE_HINTS = ("txn date", "transaction date", "value date", "date")
_DESC_HINTS = ("narration", "description", "particulars", "remarks", "details")
_DEBIT_HINTS = ("withdrawal amt", "withdrawal", "debit amt", "debit", "dr")
_CREDIT_HINTS = ("deposit amt", "deposit", "credit amt", "credit", "cr")
_REF_HINTS = ("chq./ref.no", "chq/ref", "ref no", "reference", "utr", "cheque")


@dataclass(frozen=True)
class BankColumnMapping:
    """Column mapping from a raw bank statement DataFrame."""

    date_col: str
    desc_col: str
    debit_col: str
    credit_col: str
    ref_col: str | None = None


def _find_best_column(columns: list[str], hints: tuple[str, ...], exclude: set[str] | None = None) -> str | None:
    excluded = exclude or set()
    lowered = [(col, re.sub(r"\s+", " ", str(col).strip().casefold())) for col in columns if col not in excluded]
    # Exact match first
    for hint in hints:
        for orig, norm in lowered:
            if norm == hint:
                return orig
    # Substring match fallback
    for hint in hints:
        for orig, norm in lowered:
            if hint in norm:
                return orig
    return None


_ALL_HEADER_HINTS = (
    "date",
    "narration",
    "description",
    "particulars",
    "remarks",
    "withdrawal",
    "debit",
    "deposit",
    "credit",
    "balance",
    "chq",
    "ref",
    "utr",
)


def _header_score(cells: Iterable[object]) -> int:
    score = 0
    for cell in cells:
        if _is_blank(cell):
            continue
        norm = re.sub(r"\s+", " ", str(cell).strip().casefold())
        if len(norm) > 40:
            continue
        if any(hint in norm for hint in _ALL_HEADER_HINTS):
            score += 1
    return score


def auto_promote_bank_header(df: pd.DataFrame, max_scan_rows: int = 30) -> pd.DataFrame:
    """Detect and promote the real header row in bank exports with top metadata rows."""
    if df.empty:
        return df

    if _header_score(df.columns) >= 3:
        return df

    best_idx: int | None = None
    best_score = 0
    scan_limit = min(len(df), max_scan_rows)

    for i in range(scan_limit):
        score = _header_score(df.iloc[i].tolist())
        if score > best_score:
            best_score = score
            best_idx = i

    if best_idx is None or best_score < 2:
        return df

    new_cols: list[str] = []
    seen: dict[str, int] = {}
    for col_idx, val in enumerate(df.iloc[best_idx].tolist()):
        name = f"col_{col_idx}" if _is_blank(val) else str(val).strip()
        count = seen.get(name, 0) + 1
        seen[name] = count
        new_cols.append(name if count == 1 else f"{name}_{count}")

    cleaned = df.iloc[best_idx + 1 :].copy()
    cleaned.columns = new_cols
    cleaned = cleaned.dropna(how="all").reset_index(drop=True)
    return cleaned


def detect_bank_columns(columns: Iterable[str]) -> BankColumnMapping:
    """Auto-detect standard bank statement columns from header names."""
    cols = list(columns)
    used: set[str] = set()

    date_col = _find_best_column(cols, _DATE_HINTS, used) or (cols[0] if cols else "")
    used.add(date_col)
    desc_col = _find_best_column(cols, _DESC_HINTS, used) or (cols[1] if len(cols) > 1 else date_col)
    used.add(desc_col)
    debit_col = _find_best_column(cols, _DEBIT_HINTS, used) or ""
    if debit_col:
        used.add(debit_col)
    credit_col = _find_best_column(cols, _CREDIT_HINTS, used) or ""
    if credit_col:
        used.add(credit_col)
    ref_col = _find_best_column(cols, _REF_HINTS, used)

    return BankColumnMapping(
        date_col=date_col,
        desc_col=desc_col,
        debit_col=debit_col,
        credit_col=credit_col,
        ref_col=ref_col,
    )


def _parse_money_checked(value: object) -> tuple[float, str | None]:
    """Parse a bank amount cell, returning `(amount, error_message)`.

    Legitimately blank/dash/NIL cells return `(0.0, None)`. Unparseable non-blank
    text (such as ``"INR 1,200.00"`` or ``"N/A"``) returns `(0.0, error)` so rows
    are surfaced as errors instead of being silently dropped.
    """
    if _is_blank(value):
        return 0.0, None
    raw = str(value).strip()
    if not raw or raw in {"-", "--", "NIL", "nil"}:
        return 0.0, None
    text = raw.replace(",", "")
    # Strip trailing Cr/Dr markers if present
    text = re.sub(r"\s*(cr|dr)\.?$", "", text, flags=re.IGNORECASE).strip()
    try:
        return round(abs(float(text)), 2), None
    except ValueError:
        return 0.0, f"Unreadable amount {raw!r}"


def _parse_money(value: object) -> float:
    amount, _ = _parse_money_checked(value)
    return amount


def _make_bank_ref(
    bank_ledger: str,
    iso_date: str,
    direction: str,
    amount: float,
    narration: str,
    raw_ref: str,
    occurrence: int,
) -> str:
    """Generate a deterministic, idempotent ref_no for a bank statement row.

    Always incorporates bank, date, direction, and amount (plus reference number
    or narration) so placeholder references like `000000000000` across different
    months, banks, directions, or amounts never collide.
    """
    cleaned_ref = re.sub(r"[^A-Za-z0-9_-]+", "", raw_ref.strip())
    date_part = iso_date.replace("-", "")
    identity = f"{bank_ledger.strip().casefold()}|{iso_date}|{direction}|{amount:.2f}"
    if cleaned_ref:
        digest = hashlib.sha1(f"{identity}|{cleaned_ref.casefold()}".encode("utf-8")).hexdigest()[:8].upper()
        base = f"BNK-{date_part}-{cleaned_ref}-{digest}"
    else:
        digest = hashlib.sha1(f"{identity}|{narration.strip().casefold()}".encode("utf-8")).hexdigest()[:8].upper()
        base = f"BNK-{date_part}-{digest}"
    return base if occurrence == 1 else f"{base}-{occurrence}"


def map_bank_statement(
    df: pd.DataFrame,
    mapping: BankColumnMapping,
    bank_ledger: str,
    rules: Iterable[LedgerRule],
    *,
    bank_group: str = "Bank Accounts",
) -> pd.DataFrame:
    """Convert raw bank statement rows into an editable voucher-mapping DataFrame.

    Returns columns:
        selected, ref_no, date, direction, amount, voucher_type,
        counterparty_ledger, counterparty_group, debit_ledger, debit_group,
        credit_ledger, credit_group, narration, confidence, review_status, rule_source
    """
    rule_list = list(rules)
    bank_name = bank_ledger.strip()
    records: list[dict[str, object]] = []
    seen_base_counts: dict[str, int] = {}

    for _, row in df.iterrows():
        parsed_date = _parse_date(row[mapping.date_col]) if mapping.date_col in df.columns else None
        if parsed_date is None:
            # Skip summary/header/blank trailing rows in bank exports
            continue

        iso_date = parsed_date.isoformat()
        narration = "" if mapping.desc_col not in df.columns or _is_blank(row[mapping.desc_col]) else str(row[mapping.desc_col]).strip()
        debit_amt, debit_err = (
            _parse_money_checked(row[mapping.debit_col])
            if mapping.debit_col and mapping.debit_col in df.columns
            else (0.0, None)
        )
        credit_amt, credit_err = (
            _parse_money_checked(row[mapping.credit_col])
            if mapping.credit_col and mapping.credit_col in df.columns
            else (0.0, None)
        )

        raw_ref = ""
        if mapping.ref_col and mapping.ref_col in df.columns and not _is_blank(row[mapping.ref_col]):
            raw_ref = str(row[mapping.ref_col]).strip()

        # Surface rows with unreadable amounts as explicit ERROR rows instead of dropping them
        amount_errors = [err for err in (debit_err, credit_err) if err]
        if amount_errors:
            err_msg = "; ".join(amount_errors)
            is_withdrawal = debit_err is not None or debit_amt > 0
            direction = "WITHDRAWAL" if is_withdrawal else "DEPOSIT"
            base_ref = _make_bank_ref(bank_name, iso_date, direction, 0.0, f"{narration}|{err_msg}", raw_ref, 1)
            count = seen_base_counts.get(base_ref, 0) + 1
            seen_base_counts[base_ref] = count
            ref_no = _make_bank_ref(bank_name, iso_date, direction, 0.0, f"{narration}|{err_msg}", raw_ref, count)
            records.append(
                {
                    "include": False,
                    "ref_no": ref_no,
                    "date": iso_date,
                    "direction": direction,
                    "amount": 0.0,
                    "voucher_type": "Payment" if is_withdrawal else "Receipt",
                    "counterparty_ledger": "",
                    "counterparty_group": "",
                    "debit_ledger": "" if is_withdrawal else bank_name,
                    "debit_group": "" if is_withdrawal else bank_group,
                    "credit_ledger": bank_name if is_withdrawal else "",
                    "credit_group": bank_group if is_withdrawal else "",
                    "narration": narration,
                    "confidence": "NONE",
                    "review_status": "ERROR",
                    "rule_source": f"ERROR: {err_msg}",
                }
            )
            continue

        # Ignore genuinely empty zero-value or opening/closing balance lines
        if debit_amt <= 0 and credit_amt <= 0:
            continue

        is_withdrawal = debit_amt > 0
        direction = "WITHDRAWAL" if is_withdrawal else "DEPOSIT"
        amount = debit_amt if is_withdrawal else credit_amt

        base_ref = _make_bank_ref(bank_name, iso_date, direction, amount, narration, raw_ref, 1)
        count = seen_base_counts.get(base_ref, 0) + 1
        seen_base_counts[base_ref] = count
        ref_no = _make_bank_ref(bank_name, iso_date, direction, amount, narration, raw_ref, count)

        suggestion = suggest_ledger(narration, rule_list, direction=direction)
        if is_withdrawal:
            vtype = suggestion.voucher_type or "Payment"
            counterparty = suggestion.debit_ledger
            counterparty_group = suggestion.debit_group
        else:
            vtype = suggestion.voucher_type or "Receipt"
            counterparty = suggestion.credit_ledger
            counterparty_group = suggestion.credit_group

        if is_withdrawal:
            dr_ledger, dr_group = counterparty, counterparty_group
            cr_ledger, cr_group = bank_name, bank_group
        else:
            dr_ledger, dr_group = bank_name, bank_group
            cr_ledger, cr_group = counterparty, counterparty_group

        records.append(
            {
                "include": not suggestion.needs_review,
                "ref_no": ref_no,
                "date": iso_date,
                "direction": direction,
                "amount": amount,
                "voucher_type": vtype,
                "counterparty_ledger": counterparty,
                "counterparty_group": counterparty_group,
                "debit_ledger": dr_ledger,
                "debit_group": dr_group,
                "credit_ledger": cr_ledger,
                "credit_group": cr_group,
                "narration": narration,
                "confidence": suggestion.confidence,
                "review_status": "NEEDS_REVIEW" if suggestion.needs_review else "READY",
                "rule_source": suggestion.source,
            }
        )

    return pd.DataFrame(records)


def bank_review_df_to_vouchers_df(
    reviewed_df: pd.DataFrame,
    bank_ledger: str,
    *,
    bank_group: str = "Bank Accounts",
) -> pd.DataFrame:
    """Convert user-reviewed bank rows (where `include` is True) into the 9-column core schema."""
    selected = reviewed_df[reviewed_df["include"] == True]  # noqa: E712
    bank_name = bank_ledger.strip()
    rows: list[dict[str, object]] = []

    for _, row in selected.iterrows():
        direction = str(row["direction"]).strip().upper()
        counterparty = str(row.get("counterparty_ledger", "") or "").strip()
        counterparty_group = str(row.get("counterparty_group", "") or "").strip()

        if direction == "WITHDRAWAL":
            dr_ledger, dr_group = counterparty, counterparty_group
            cr_ledger, cr_group = bank_name, bank_group
        else:
            dr_ledger, dr_group = bank_name, bank_group
            cr_ledger, cr_group = counterparty, counterparty_group

        rows.append(
            {
                "ref_no": str(row["ref_no"]).strip(),
                "date": str(row["date"]).strip(),
                "voucher_type": str(row["voucher_type"]).strip(),
                "debit_ledger": dr_ledger,
                "debit_group": dr_group,
                "credit_ledger": cr_ledger,
                "credit_group": cr_group,
                "amount": float(row["amount"]),
                "narration": str(row["narration"]).strip(),
            }
        )

    return pd.DataFrame(rows)
