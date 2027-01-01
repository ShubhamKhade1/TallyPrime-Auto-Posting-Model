"""Existing-master lookup, near-duplicate detection, and safe ledger creation.

Before creating any ledger in TallyPrime, this module:
1. Exports existing Ledgers and Groups from the active company.
2. Checks every requested parent group against Tally's exact group names.
3. Skips exact ledger matches (never alters existing masters).
4. Flags near-duplicates (case, extra spaces, or punctuation differences) for human review.
5. Creates only genuinely missing ledgers with ACTION="Create".
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Iterable
import xml.etree.ElementTree as ET

from src.tally_client import TallyClient, TallyResponse, build_collection_tdl
from src.validator import RowValidationResult


COMMON_GROUP_ALIASES: dict[str, str] = {
    "sundry creditor": "Sundry Creditors",
    "creditor": "Sundry Creditors",
    "creditors": "Sundry Creditors",
    "sundry debtor": "Sundry Debtors",
    "debtor": "Sundry Debtors",
    "debtors": "Sundry Debtors",
    "current liability": "Current Liabilities",
    "current asset": "Current Assets",
    "loan liability": "Loans (Liability)",
    "loan liabilities": "Loans (Liability)",
    "loans liability": "Loans (Liability)",
    "current capital": "Capital Account",
    "capital": "Capital Account",
    "indirect expense": "Indirect Expenses",
    "direct expense": "Direct Expenses",
    "indirect income": "Indirect Incomes",
    "direct income": "Direct Incomes",
    "bank account": "Bank Accounts",
    "cash in hand": "Cash-in-Hand",
    "fixed asset": "Fixed Assets",
    "salary payable": "Current Liabilities",
    "salaries payable": "Current Liabilities",
    "duty and tax": "Duties & Taxes",
    "duties and taxes": "Duties & Taxes",
}


def resolve_group_name(raw_group: str, existing_groups: set[str] | None = None) -> tuple[str, bool]:
    """Normalize common singular/typo group names to exact TallyPrime group names.

    Returns `(resolved_name, was_changed)`. Never overrides a name that already
    exists verbatim in `existing_groups` (e.g., a custom sub-group like 'Salary Payable').
    """
    cleaned = raw_group.strip()
    if not cleaned:
        return cleaned, False

    if existing_groups:
        if cleaned in existing_groups:
            return cleaned, False
        # Exact case-insensitive match against company's actual groups
        ci_map = {g.casefold(): g for g in existing_groups}
        if cleaned.casefold() in ci_map:
            canonical = ci_map[cleaned.casefold()]
            return canonical, canonical != cleaned

    norm = re.sub(r"\s+", " ", cleaned.casefold())
    if norm in COMMON_GROUP_ALIASES:
        target = COMMON_GROUP_ALIASES[norm]
        if existing_groups is None or target in existing_groups:
            return target, target != cleaned

    return cleaned, False


def _normalize_name(name: str) -> str:
    """Normalize a master name for near-duplicate detection."""
    collapsed = re.sub(r"\s+", " ", name.strip()).casefold()
    return re.sub(r"[^a-z0-9 ]+", "", collapsed)


_INVALID_XML_CHAR_REF_RE = re.compile(
    r"&#(?:[0-8]|1[12]|1[4-9]|2[0-9]|3[01]|x(?:0?[0-8bcBC]|0?[eEfF]|1[0-9a-fA-F]));"
)
_INVALID_XML_CTRL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def sanitize_tally_xml(raw_xml: str) -> str:
    """Strip illegal XML 1.0 control characters/refs (e.g. `&#4;`) emitted by TallyPrime."""
    cleaned = _INVALID_XML_CHAR_REF_RE.sub("", raw_xml)
    return _INVALID_XML_CTRL_CHAR_RE.sub("", cleaned)


def _extract_collection_names(raw_xml: str, tag_name: str) -> dict[str, str]:
    """Parse NAME attributes (or child <NAME> tags) from a Tally Export Collection XML."""
    result: dict[str, str] = {}
    if not raw_xml.strip():
        return result

    try:
        root = ET.fromstring(sanitize_tally_xml(raw_xml))
    except ET.ParseError as exc:
        raise ValueError(f"Failed to parse Tally XML export for {tag_name}: {exc}") from exc

    for elem in root.iter():
        if elem.tag.casefold() != tag_name.casefold():
            continue
        name = elem.attrib.get("NAME") or elem.findtext("NAME") or ""
        name = name.strip()
        if not name:
            continue
        parent = (elem.findtext("PARENT") or "").strip()
        result[name] = parent
    return result


def parse_ledgers_xml(raw_xml: str) -> dict[str, str]:
    """Return {ledger_name: parent_group} parsed from a Tally Ledgers export."""
    return _extract_collection_names(raw_xml, "LEDGER")


def parse_groups_xml(raw_xml: str) -> set[str]:
    """Return set of exact Tally group names parsed from a Tally Groups export."""
    return set(_extract_collection_names(raw_xml, "GROUP").keys())


def parse_stock_items_xml(raw_xml: str) -> dict[str, str]:
    """Return {stock_item_name: parent_group} parsed from a Tally StockItems export."""
    return _extract_collection_names(raw_xml, "STOCKITEM")


@dataclass
class LedgerPlanItem:
    """Planned action for one required ledger referenced by input rows."""

    name: str
    group: str
    status: str  # "EXISTS" | "CREATE" | "NEAR_DUPLICATE" | "INVALID_GROUP" | "GROUP_CONFLICT"
    reason: str = ""
    matched_existing: str | None = None


@dataclass
class MasterSyncPlan:
    """Result of comparing required ledgers against Tally's existing masters."""

    items: list[LedgerPlanItem] = field(default_factory=list)

    @property
    def to_create(self) -> list[LedgerPlanItem]:
        return [i for i in self.items if i.status == "CREATE"]

    @property
    def existing(self) -> list[LedgerPlanItem]:
        return [i for i in self.items if i.status == "EXISTS"]

    @property
    def conflicts(self) -> list[LedgerPlanItem]:
        return [
            i
            for i in self.items
            if i.status in {"NEAR_DUPLICATE", "INVALID_GROUP", "GROUP_CONFLICT"}
        ]

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)

    def summary(self) -> str:
        return (
            f"existing={len(self.existing)}, "
            f"to_create={len(self.to_create)}, "
            f"conflicts={len(self.conflicts)}"
        )


def collect_required_ledgers(
    rows: Iterable[RowValidationResult],
) -> tuple[dict[str, str], list[LedgerPlanItem]]:
    """Collect unique {ledger_name: group_name} from valid rows and detect group conflicts."""
    required: dict[str, str] = {}
    conflicts: list[LedgerPlanItem] = []

    for row in rows:
        if not row.is_valid:
            continue
        for ledger_col, group_col in (
            ("debit_ledger", "debit_group"),
            ("credit_ledger", "credit_group"),
        ):
            name = str(row.data[ledger_col]).strip()
            group = str(row.data[group_col]).strip()
            if name in required and required[name] != group:
                conflicts.append(
                    LedgerPlanItem(
                        name=name,
                        group=group,
                        status="GROUP_CONFLICT",
                        reason=(
                            f"Conflicting groups in input file for '{name}': "
                            f"'{required[name]}' vs '{group}'."
                        ),
                    )
                )
            else:
                required[name] = group

    return required, conflicts


def build_master_sync_plan(
    rows: Iterable[RowValidationResult],
    existing_ledgers: dict[str, str],
    existing_groups: set[str],
) -> MasterSyncPlan:
    """Compare required ledgers/groups against existing Tally masters without modifying Tally."""
    required, group_conflicts = collect_required_ledgers(rows)
    plan = MasterSyncPlan(items=list(group_conflicts))
    conflicted_names = {c.name for c in group_conflicts}

    # Build normalized lookup for near-duplicate detection
    norm_to_existing: dict[str, str] = {}
    for ledger_name in existing_ledgers:
        norm_to_existing.setdefault(_normalize_name(ledger_name), ledger_name)

    for name, group in sorted(required.items()):
        if name in conflicted_names:
            continue

        # 1. Exact existing ledger match -> skip (never modify existing masters)
        if name in existing_ledgers:
            plan.items.append(
                LedgerPlanItem(
                    name=name,
                    group=existing_ledgers[name] or group,
                    status="EXISTS",
                    reason="Already exists in TallyPrime.",
                    matched_existing=name,
                )
            )
            continue

        # 2. Near-duplicate check (case/whitespace/punctuation mismatch)
        norm = _normalize_name(name)
        if norm in norm_to_existing:
            existing_match = norm_to_existing[norm]
            plan.items.append(
                LedgerPlanItem(
                    name=name,
                    group=group,
                    status="NEAR_DUPLICATE",
                    reason=(
                        f"Looks like a near-duplicate of existing ledger '{existing_match}'. "
                        "Use the exact Tally name or confirm manually."
                    ),
                    matched_existing=existing_match,
                )
            )
            continue

        # 3. Validate parent group matches Tally's exact group name
        if group not in existing_groups:
            plan.items.append(
                LedgerPlanItem(
                    name=name,
                    group=group,
                    status="INVALID_GROUP",
                    reason=f"Parent group '{group}' does not match an exact Tally group name.",
                )
            )
            continue

        # 4. Safe to create
        plan.items.append(
            LedgerPlanItem(
                name=name,
                group=group,
                status="CREATE",
                reason="Missing in TallyPrime; will be created.",
            )
        )

    return plan


def fetch_existing_ledgers(client: TallyClient) -> dict[str, str]:
    """Query TallyPrime for all existing ledgers and their parent groups using TDL."""
    raw_xml = client.export_data(
        export_id="AllLedgers",
        export_type="Collection",
        extra_vars={"SVEXPORTFORMAT": "$$SysName:XML"},
        tdl_xml=build_collection_tdl("AllLedgers", "Ledger", ("NAME", "PARENT")),
    )
    return parse_ledgers_xml(raw_xml)


def fetch_existing_groups(client: TallyClient) -> set[str]:
    """Query TallyPrime for all existing account group names using TDL."""
    raw_xml = client.export_data(
        export_id="AllGroups",
        export_type="Collection",
        extra_vars={"SVEXPORTFORMAT": "$$SysName:XML"},
        tdl_xml=build_collection_tdl("AllGroups", "Group", ("NAME", "PARENT")),
    )
    return parse_groups_xml(raw_xml)


def fetch_existing_stock_items(client: TallyClient) -> dict[str, str]:
    """Query TallyPrime for all existing stock items and their parent groups using TDL."""
    raw_xml = client.export_data(
        export_id="AllStockItems",
        export_type="Collection",
        extra_vars={"SVEXPORTFORMAT": "$$SysName:XML"},
        tdl_xml=build_collection_tdl("AllStockItems", "StockItem", ("NAME", "PARENT")),
    )
    return parse_stock_items_xml(raw_xml)


def create_missing_ledgers(
    client: TallyClient,
    plan: MasterSyncPlan,
) -> list[tuple[LedgerPlanItem, TallyResponse]]:
    """Create every ledger marked status='CREATE' in the plan.

    Refuses to proceed if the plan has unresolved conflicts.
    """
    if plan.has_conflicts:
        details = "; ".join(f"{c.name}: {c.reason}" for c in plan.conflicts)
        raise ValueError(f"Resolve master conflicts before creating ledgers: {details}")

    results: list[tuple[LedgerPlanItem, TallyResponse]] = []
    for item in plan.to_create:
        response = client.create_ledger(item.name, item.group)
        results.append((item, response))
    return results
