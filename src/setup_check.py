"""Startup setup checklist verifying TallyPrime gateway, open company, and ledgers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable
import xml.etree.ElementTree as ET

from src.masters import fetch_existing_ledgers, sanitize_tally_xml
from src.tally_client import TallyClient, TallyConnectionError, build_collection_tdl


@dataclass(frozen=True)
class SetupCheckItem:
    """Single row in the startup Setup Check panel."""

    label: str
    ok: bool
    detail: str
    fix: str = ""


@dataclass(frozen=True)
class SetupCheckReport:
    """Full startup setup verification result."""

    items: list[SetupCheckItem]
    open_companies: list[str]
    existing_ledgers_count: int = 0

    @property
    def all_ok(self) -> bool:
        return bool(self.items) and all(item.ok for item in self.items)

    @property
    def passed_count(self) -> int:
        return sum(1 for item in self.items if item.ok)


def parse_open_companies_xml(raw_xml: str) -> list[str]:
    """Parse currently open company names from a TallyPrime TDL Company collection."""
    if not raw_xml.strip():
        return []
    try:
        root = ET.fromstring(sanitize_tally_xml(raw_xml))
    except ET.ParseError as exc:
        raise ValueError(f"Failed to parse Tally XML export for COMPANY: {exc}") from exc

    names: list[str] = []
    seen: set[str] = set()
    for elem in root.iter():
        if elem.tag.casefold() != "company":
            continue
        name = (elem.attrib.get("NAME") or elem.findtext("NAME") or "").strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def fetch_open_companies(client: TallyClient) -> list[str]:
    """Query TallyPrime for all currently open companies using an inline TDL collection."""
    raw_xml = client.export_data(
        export_id="OpenCompanies",
        export_type="Collection",
        extra_vars={"SVEXPORTFORMAT": "$$SysName:XML"},
        tdl_xml=build_collection_tdl("OpenCompanies", "Company", ("NAME",)),
    )
    return parse_open_companies_xml(raw_xml)


def run_setup_check(
    client: TallyClient,
    company_name: str,
    required_ledgers: Iterable[str] = ("Cash",),
) -> SetupCheckReport:
    """Check TallyPrime reachability, target company open, and required ledgers present."""
    target_company = company_name.strip()
    req_list = [name.strip() for name in required_ledgers if name and name.strip()]
    items: list[SetupCheckItem] = []

    # 1. Gateway reachability
    conn = client.check_connection()
    if not conn["reachable"]:
        items.append(
            SetupCheckItem(
                label="TallyPrime reachable",
                ok=False,
                detail=f"Cannot reach {client.url} ({conn['message']}).",
                fix="Open TallyPrime, go to F1 (Help) > Settings > Connectivity, enable Server (or Both) on port 9000, and retry.",
            )
        )
        items.append(
            SetupCheckItem(
                label="Correct company open",
                ok=False,
                detail="Skipped because TallyPrime is unreachable.",
                fix=f"Start TallyPrime and open '{target_company}' first.",
            )
        )
        items.append(
            SetupCheckItem(
                label="Required ledgers present",
                ok=False,
                detail="Skipped because TallyPrime is unreachable.",
                fix="Connect to TallyPrime first so ledgers can be checked.",
            )
        )
        return SetupCheckReport(items=items, open_companies=[])

    items.append(
        SetupCheckItem(
            label="TallyPrime reachable",
            ok=True,
            detail=f"Gateway responded on {client.url} (HTTP {conn['status_code']}).",
        )
    )

    # 2. Target company open
    open_companies: list[str] = []
    try:
        open_companies = fetch_open_companies(client)
    except (TallyConnectionError, ValueError) as exc:
        items.append(
            SetupCheckItem(
                label="Correct company open",
                ok=False,
                detail=f"Could not read open companies: {exc}",
                fix="Close any open dialog/popup inside TallyPrime and stay on the Gateway of Tally screen, then re-run.",
            )
        )
        items.append(
            SetupCheckItem(
                label="Required ledgers present",
                ok=False,
                detail="Skipped because open companies could not be verified.",
                fix=f"Open '{target_company}' on Gateway of Tally and re-run the check.",
            )
        )
        return SetupCheckReport(items=items, open_companies=[])

    company_match = target_company in open_companies
    if company_match:
        items.append(
            SetupCheckItem(
                label="Correct company open",
                ok=True,
                detail=f"'{target_company}' is open in TallyPrime.",
            )
        )
    else:
        open_desc = ", ".join(f"'{c}'" for c in open_companies) if open_companies else "none"
        items.append(
            SetupCheckItem(
                label="Correct company open",
                ok=False,
                detail=f"'{target_company}' is not open (currently open: {open_desc}).",
                fix=f"Open '{target_company}' in TallyPrime (Alt+K > Select), or update Company Name in the sidebar to match an open company.",
            )
        )
        items.append(
            SetupCheckItem(
                label="Required ledgers present",
                ok=False,
                detail=f"Skipped because '{target_company}' is not open.",
                fix=f"Open '{target_company}' in TallyPrime first, then re-run Setup Check.",
            )
        )
        return SetupCheckReport(items=items, open_companies=open_companies)

    # 3. Required ledgers present
    try:
        existing_ledgers = fetch_existing_ledgers(client)
    except (TallyConnectionError, ValueError) as exc:
        items.append(
            SetupCheckItem(
                label="Required ledgers present",
                ok=False,
                detail=f"Could not fetch ledgers: {exc}",
                fix="Ensure no dialog is open in TallyPrime and re-run Setup Check.",
            )
        )
        return SetupCheckReport(items=items, open_companies=open_companies)

    missing = [name for name in req_list if name not in existing_ledgers]
    if missing:
        items.append(
            SetupCheckItem(
                label="Required ledgers present",
                ok=False,
                detail=f"Missing: {', '.join(missing)}",
                fix="Create these ledgers in TallyPrime (Gateway of Tally > Create > Ledger), or adjust the default GST ledger names in the sidebar.",
            )
        )
    else:
        items.append(
            SetupCheckItem(
                label="Required ledgers present",
                ok=True,
                detail=f"All {len(req_list)} required ledger(s) found ({len(existing_ledgers)} total in company).",
            )
        )

    return SetupCheckReport(
        items=items,
        open_companies=open_companies,
        existing_ledgers_count=len(existing_ledgers),
    )
