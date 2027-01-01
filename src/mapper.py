"""Rules-first ledger suggestion engine with human-review safety flags (Phase 6).

How it works:
1. Matches transaction narration (and optional party text) against keyword rules
   loaded from `data/rules/ledger_rules.csv`.
2. High-confidence rule matches return `confidence="HIGH"`, `needs_review=False`.
3. Optional AI/custom fallback hook can run when no rule matches, but fallback
   suggestions are ALWAYS tagged `confidence="LOW"`, `needs_review=True` so they
   are routed to a human before posting.
4. Unmatched rows return `status="NEEDS_REVIEW"`, `needs_review=True`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

import pandas as pd

RULE_REQUIRED_COLUMNS: tuple[str, ...] = (
    "keyword",
    "voucher_type",
    "debit_ledger",
    "debit_group",
    "credit_ledger",
    "credit_group",
)


@dataclass(frozen=True)
class LedgerRule:
    """One keyword-to-accounting rule."""

    keyword: str
    voucher_type: str
    debit_ledger: str
    debit_group: str
    credit_ledger: str
    credit_group: str
    confidence: str = "HIGH"  # "HIGH" | "LOW"
    priority: int = 100
    direction: str = ""  # "" / "ANY" | "WITHDRAWAL" | "DEPOSIT"


@dataclass(frozen=True)
class LedgerSuggestion:
    """Suggested accounting entry for a raw narration / description."""

    narration: str
    voucher_type: str
    debit_ledger: str
    debit_group: str
    credit_ledger: str
    credit_group: str
    confidence: str  # "HIGH" | "LOW" | "NONE"
    needs_review: bool
    source: str  # "RULE:<keyword>" | "AI_FALLBACK" | "UNMATCHED"


FallbackSuggester = Callable[[str], LedgerSuggestion | None]


def load_rules_csv(file_path: str | Path) -> list[LedgerRule]:
    """Load keyword rules from a CSV file, sorted by priority (lowest number first)."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Ledger rules file not found: {path}")

    df = pd.read_csv(path)
    df.columns = [str(c).strip().casefold() for c in df.columns]
    missing = [c for c in RULE_REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required rule column(s): {', '.join(missing)}")

    rules: list[LedgerRule] = []
    for _, row in df.iterrows():
        keyword = str(row["keyword"]).strip()
        if not keyword:
            continue
        conf = (
            str(row["confidence"]).strip().upper()
            if "confidence" in df.columns and pd.notna(row["confidence"])
            else "HIGH"
        )
        if conf not in {"HIGH", "LOW"}:
            conf = "LOW"
        prio = (
            int(row["priority"])
            if "priority" in df.columns and pd.notna(row["priority"])
            else 100
        )
        direction = (
            str(row["direction"]).strip().upper()
            if "direction" in df.columns and pd.notna(row["direction"])
            else ""
        )
        if direction not in {"WITHDRAWAL", "DEPOSIT"}:
            direction = ""
        rules.append(
            LedgerRule(
                keyword=keyword,
                voucher_type=str(row["voucher_type"]).strip(),
                debit_ledger=str(row["debit_ledger"]).strip(),
                debit_group=str(row["debit_group"]).strip(),
                credit_ledger=str(row["credit_ledger"]).strip(),
                credit_group=str(row["credit_group"]).strip(),
                confidence=conf,
                priority=prio,
                direction=direction,
            )
        )
    rules.sort(key=lambda r: (r.priority, -len(r.keyword)))
    return rules


def _rule_matches_direction(rule: LedgerRule, direction: str | None) -> bool:
    """Return True if `rule` is allowed for the transaction's money `direction`."""
    if not direction:
        return True
    dir_norm = direction.strip().upper()
    if dir_norm not in {"WITHDRAWAL", "DEPOSIT"}:
        return True
    if rule.direction and rule.direction.strip().upper() != dir_norm:
        return False
    # Implicit safety: Payment rules only apply to withdrawals; Receipt rules only to deposits.
    vtype = rule.voucher_type.strip().casefold()
    if dir_norm == "DEPOSIT" and vtype == "payment":
        return False
    if dir_norm == "WITHDRAWAL" and vtype == "receipt":
        return False
    return True


def suggest_ledger(
    narration: str,
    rules: Iterable[LedgerRule],
    *,
    party: str = "",
    direction: str | None = None,
    fallback_suggester: FallbackSuggester | None = None,
) -> LedgerSuggestion:
    """Suggest voucher type and debit/credit ledgers for a transaction description."""
    haystack = f"{narration} {party}".strip().casefold()

    for rule in rules:
        if not _rule_matches_direction(rule, direction):
            continue
        if rule.keyword.strip().casefold() in haystack:
            return LedgerSuggestion(
                narration=narration,
                voucher_type=rule.voucher_type,
                debit_ledger=rule.debit_ledger,
                debit_group=rule.debit_group,
                credit_ledger=rule.credit_ledger,
                credit_group=rule.credit_group,
                confidence=rule.confidence,
                needs_review=(rule.confidence != "HIGH"),
                source=f"RULE:{rule.keyword}",
            )

    if fallback_suggester is not None:
        ai_result = fallback_suggester(f"{narration} {party}".strip())
        if ai_result is not None:
            # Safety control: AI suggestions always require human review.
            return LedgerSuggestion(
                narration=narration,
                voucher_type=ai_result.voucher_type,
                debit_ledger=ai_result.debit_ledger,
                debit_group=ai_result.debit_group,
                credit_ledger=ai_result.credit_ledger,
                credit_group=ai_result.credit_group,
                confidence="LOW",
                needs_review=True,
                source="AI_FALLBACK",
            )

    return LedgerSuggestion(
        narration=narration,
        voucher_type="",
        debit_ledger="",
        debit_group="",
        credit_ledger="",
        credit_group="",
        confidence="NONE",
        needs_review=True,
        source="UNMATCHED",
    )


def suggest_batch(
    narrations: Iterable[str],
    rules: Iterable[LedgerRule],
    *,
    fallback_suggester: FallbackSuggester | None = None,
) -> list[LedgerSuggestion]:
    """Run ledger suggestions across a list of transaction narrations."""
    rule_list = list(rules)
    return [
        suggest_ledger(text, rule_list, fallback_suggester=fallback_suggester)
        for text in narrations
    ]
