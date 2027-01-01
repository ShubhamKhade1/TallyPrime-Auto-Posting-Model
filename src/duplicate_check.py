"""Detect possible duplicate vouchers by comparing date, amount, and ledger against TallyPrime."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable
import xml.etree.ElementTree as ET

from src.masters import sanitize_tally_xml
from src.tally_client import TallyClient, build_collection_tdl


@dataclass(frozen=True)
class TallyVoucherRecord:
    """Minimal summary of an existing voucher exported from TallyPrime."""

    date: str  # YYYY-MM-DD
    voucher_type: str
    amount: float
    ledgers: frozenset[str]
    reference: str = ""


@dataclass(frozen=True)
class DuplicateMatch:
    """A pending entry that looks similar to a voucher already present in TallyPrime."""

    ref_no: str
    date: str
    amount: float
    matched_ledger: str
    existing_voucher_type: str
    existing_reference: str = ""


def _tally_date_to_iso(raw: str) -> str:
    text = raw.strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return text


def parse_tally_vouchers_xml(raw_xml: str) -> list[TallyVoucherRecord]:
    """Parse voucher date, type, reference, amounts, and ledger names from Tally XML."""
    if not raw_xml.strip():
        return []
    try:
        root = ET.fromstring(sanitize_tally_xml(raw_xml))
    except ET.ParseError as exc:
        raise ValueError(f"Failed to parse Tally XML export for VOUCHER: {exc}") from exc

    records: list[TallyVoucherRecord] = []
    for elem in root.iter():
        if elem.tag.casefold() != "voucher":
            continue
        raw_date = (elem.findtext("DATE") or "").strip()
        iso_date = _tally_date_to_iso(raw_date)
        vtype = (elem.findtext("VOUCHERTYPENAME") or elem.attrib.get("VCHTYPE") or "").strip()
        reference = (elem.findtext("REFERENCE") or "").strip()

        ledgers: set[str] = set()
        debit_total = 0.0
        credit_total = 0.0
        for child in elem.iter():
            if child.tag.casefold() != "allledgerentries.list":
                continue
            lname = (child.findtext("LEDGERNAME") or "").strip()
            if lname:
                ledgers.add(lname.casefold())
            raw_amt = (child.findtext("AMOUNT") or "").strip().replace(",", "")
            try:
                val = float(raw_amt)
            except ValueError:
                continue
            if val < 0:
                debit_total += abs(val)
            else:
                credit_total += abs(val)

        amount = round(max(debit_total, credit_total), 2)
        if iso_date and ledgers and amount > 0:
            records.append(
                TallyVoucherRecord(
                    date=iso_date,
                    voucher_type=vtype,
                    amount=amount,
                    ledgers=frozenset(ledgers),
                    reference=reference,
                )
            )
    return records


def fetch_tally_vouchers(
    client: TallyClient,
    from_date: str,
    to_date: str,
) -> list[TallyVoucherRecord]:
    """Export existing vouchers in `[from_date, to_date]` (YYYY-MM-DD) from TallyPrime."""
    sv_from = from_date.replace("-", "")
    sv_to = to_date.replace("-", "")
    raw_xml = client.export_data(
        export_id="ExistingVouchers",
        export_type="Collection",
        extra_vars={
            "SVEXPORTFORMAT": "$$SysName:XML",
            "SVFROMDATE": sv_from,
            "SVTODATE": sv_to,
        },
        tdl_xml=build_collection_tdl(
            "ExistingVouchers",
            "Voucher",
            ("DATE", "VOUCHERTYPENAME", "REFERENCE", "ALLLEDGERENTRIES.LIST"),
        ),
    )
    return parse_tally_vouchers_xml(raw_xml)


def find_possible_duplicates(
    candidates: Iterable[tuple[str, str, float, Iterable[str]]],
    tally_vouchers: Iterable[TallyVoucherRecord],
    *,
    tolerance: float = 0.01,
) -> list[DuplicateMatch]:
    """Compare `(ref_no, iso_date, amount, ledgers)` against existing TallyPrime vouchers."""
    existing = list(tally_vouchers)
    matches: list[DuplicateMatch] = []

    for ref_no, iso_date, amount, cand_ledgers in candidates:
        cand_date = str(iso_date).strip()
        cand_amt = round(float(amount), 2)
        cand_map = {str(l).strip().casefold(): str(l).strip() for l in cand_ledgers if str(l).strip()}
        if not cand_date or cand_amt <= 0 or not cand_map:
            continue

        for tv in existing:
            if tv.date != cand_date:
                continue
            if abs(tv.amount - cand_amt) > tolerance:
                continue
            overlap = set(cand_map.keys()) & tv.ledgers
            if overlap:
                matched_key = sorted(overlap)[0]
                matches.append(
                    DuplicateMatch(
                        ref_no=ref_no,
                        date=cand_date,
                        amount=cand_amt,
                        matched_ledger=cand_map[matched_key],
                        existing_voucher_type=tv.voucher_type,
                        existing_reference=tv.reference,
                    )
                )
                break

    return matches
