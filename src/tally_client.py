"""Minimal HTTP XML client for TallyPrime's Gateway Server (port 9000).

Phase 1 scope:
- Build properly escaped XML envelopes for Import Data and Export Data.
- Send requests to TallyPrime and handle connection/timeout errors clearly.
- Parse CREATED/ALTERED/DELETED/ERRORS/LINEERROR fields (never trust HTTP 200 alone).
- Build and post a simple balanced two-line voucher using Tally's sign convention.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
import ipaddress
import os
import re
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import escape, unescape

import requests
from urllib3.util import parse_url

from config import (
    ALLOW_LAN_TALLY,
    TALLY_COMPANY,
    TALLY_TIMEOUT,
    TALLY_TRUSTED_CIDRS,
    TALLY_TRUSTED_HOSTS,
    TALLY_URL,
)

_IPV4_LAN_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("169.254.0.0/16"),
)
_IPV6_ULA_NETWORK = ipaddress.IPv6Network("fc00::/7")
_IPV6_LINK_LOCAL_NETWORK = ipaddress.IPv6Network("fe80::/10")


def validate_tally_url(
    url: str,
    *,
    allow_lan: bool | None = None,
    trusted_hosts: Iterable[str] | None = None,
    trusted_cidrs: Iterable[str] | None = None,
) -> str:
    """Validate that a TallyPrime gateway URL targets localhost or a trusted LAN host.

    Reads ``ALLOW_LAN_TALLY``, ``TALLY_TRUSTED_HOSTS``, and ``TALLY_TRUSTED_CIDRS``
    dynamically from environment variables when the corresponding optional arguments
    are ``None``. Raises ``ValueError`` for public IPs, external domains, or invalid URLs.
    """
    raw_input = str(url or "")
    raw = raw_input.strip()
    if not raw:
        raise ValueError(
            "Untrusted TallyPrime URL '': URL must not be empty. "
            "Port 9000 must only target localhost or a trusted LAN host."
        )

    if (
        "\\" in raw_input
        or any(ord(c) < 32 or ord(c) == 127 for c in raw_input)
        or any(ord(c) <= 32 or ord(c) == 127 for c in raw)
    ):
        raise ValueError(
            f"Untrusted TallyPrime URL {url!r}: URL must not contain backslashes, whitespace, or control characters. "
            "Port 9000 must only target localhost or a trusted LAN host."
        )

    parsed = urlsplit(raw)
    if parsed.scheme.casefold() not in {"http", "https"}:
        raise ValueError(
            f"Untrusted TallyPrime URL {url!r}: scheme must be http or https. "
            "Port 9000 must only target localhost or a trusted LAN host."
        )

    if parsed.username is not None or parsed.password is not None:
        raise ValueError(
            f"Untrusted TallyPrime URL {url!r}: URL userinfo is not allowed. "
            "Port 9000 must only target localhost or a trusted LAN host."
        )

    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(
            f"Untrusted TallyPrime URL {url!r}: invalid port ({exc}). "
            "Port 9000 must only target localhost or a trusted LAN host."
        ) from exc

    hostname = (parsed.hostname or "").strip().casefold()
    if not hostname:
        raise ValueError(
            f"Untrusted TallyPrime URL {url!r}: missing host. "
            "Port 9000 must only target localhost or a trusted LAN host."
        )

    try:
        u3_parsed = parse_url(raw)
    except Exception as exc:
        raise ValueError(
            f"Untrusted TallyPrime URL {url!r}: malformed URL ({exc}). "
            "Port 9000 must only target localhost or a trusted LAN host."
        ) from exc

    if u3_parsed.auth is not None:
        raise ValueError(
            f"Untrusted TallyPrime URL {url!r}: URL userinfo is not allowed. "
            "Port 9000 must only target localhost or a trusted LAN host."
        )

    u3_host = (u3_parsed.host or "").strip().casefold()
    if u3_host.startswith("[") and u3_host.endswith("]"):
        u3_host = u3_host[1:-1]
    if not u3_host or u3_host != hostname:
        raise ValueError(
            f"Untrusted TallyPrime URL {url!r}: ambiguous host ({u3_host!r} vs {hostname!r}). "
            "Port 9000 must only target localhost or a trusted LAN host."
        )

    if allow_lan is None:
        env_lan = os.getenv("ALLOW_LAN_TALLY")
        effective_allow_lan = (
            env_lan.strip().casefold() in {"1", "true", "yes"}
            if env_lan is not None
            else ALLOW_LAN_TALLY
        )
    else:
        effective_allow_lan = bool(allow_lan)

    if trusted_hosts is None:
        env_hosts = os.getenv("TALLY_TRUSTED_HOSTS")
        host_source: Iterable[str] = (
            (item.strip() for item in env_hosts.split(",") if item.strip())
            if env_hosts is not None
            else TALLY_TRUSTED_HOSTS
        )
    else:
        host_source = trusted_hosts
    effective_hosts = {str(h).strip().casefold() for h in host_source if str(h).strip()}

    if trusted_cidrs is None:
        env_cidrs = os.getenv("TALLY_TRUSTED_CIDRS")
        cidr_source: Iterable[str] = (
            (item.strip() for item in env_cidrs.split(",") if item.strip())
            if env_cidrs is not None
            else TALLY_TRUSTED_CIDRS
        )
    else:
        cidr_source = trusted_cidrs
    effective_cidrs = [str(c).strip() for c in cidr_source if str(c).strip()]

    # 1. Always allow localhost / loopback
    if hostname in {"localhost", "127.0.0.1", "::1"}:
        return raw.rstrip("/")

    try:
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None

    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped

        if ip.is_loopback:
            return raw.rstrip("/")

        if effective_allow_lan and not ip.is_unspecified and not ip.is_multicast:
            if isinstance(ip, ipaddress.IPv4Address):
                if any(ip in net for net in _IPV4_LAN_NETWORKS):
                    return raw.rstrip("/")
            elif isinstance(ip, ipaddress.IPv6Address):
                if (ip in _IPV6_ULA_NETWORK) or (ip in _IPV6_LINK_LOCAL_NETWORK):
                    return raw.rstrip("/")

            for cidr in effective_cidrs:
                try:
                    network = ipaddress.ip_network(cidr, strict=False)
                except ValueError:
                    continue
                if ip.version == network.version and ip in network:
                    return raw.rstrip("/")

        raise ValueError(
            f"Untrusted TallyPrime URL {url!r}: IP {hostname!r} is outside localhost/trusted LAN. "
            "Port 9000 must only target localhost or a trusted LAN host."
        )

    # Hostname (non-IP)
    if effective_allow_lan:
        if (hostname.endswith(".local") and len(hostname) > len(".local")) or (
            hostname in effective_hosts
        ):
            return raw.rstrip("/")

    raise ValueError(
        f"Untrusted TallyPrime URL {url!r}: host {hostname!r} is not localhost or an allowlisted LAN host. "
        "Port 9000 must only target localhost or a trusted LAN host."
    )


class TallyConnectionError(RuntimeError):
    """Raised when TallyPrime cannot be reached on the configured URL."""


@dataclass
class TallyResponse:
    """Structured result parsed from a TallyPrime XML import response."""

    raw_xml: str
    created: int = 0
    altered: int = 0
    deleted: int = 0
    ignored: int = 0
    exceptions: int = 0
    errors: int = 0
    line_errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True only when Tally reports zero errors and zero LINEERROR messages."""
        return self.errors == 0 and self.exceptions == 0 and not self.line_errors

    @property
    def posted(self) -> bool:
        """True when the request succeeded AND at least one record was created."""
        return self.ok and self.created > 0

    def summary(self) -> str:
        parts = [
            f"created={self.created}",
            f"altered={self.altered}",
            f"deleted={self.deleted}",
            f"ignored={self.ignored}",
            f"exceptions={self.exceptions}",
            f"errors={self.errors}",
        ]
        if self.line_errors:
            parts.append(f"line_errors={self.line_errors}")
        return ", ".join(parts)


def escape_xml_text(value: Any) -> str:
    """Escape text content for safe embedding inside XML elements."""
    return escape(str(value))


def escape_xml_attr(value: Any) -> str:
    """Escape text content for safe embedding inside double-quoted XML attributes."""
    return escape(str(value), entities={'"': "&quot;", "'": "&apos;"})


def _extract_int_tag(xml_text: str, tag: str) -> int:
    match = re.search(rf"<{tag}>\s*(\d+)\s*</{tag}>", xml_text, flags=re.IGNORECASE)
    return int(match.group(1)) if match else 0


def parse_tally_response(raw_xml: str) -> TallyResponse:
    """Parse counts and error messages from TallyPrime's XML response body."""
    line_error_matches = re.findall(
        r"<LINEERROR>(.*?)</LINEERROR>",
        raw_xml,
        flags=re.IGNORECASE | re.DOTALL,
    )
    line_errors = [
        unescape(err.strip(), entities={"&apos;": "'", "&quot;": '"'})
        for err in line_error_matches
        if err.strip()
    ]

    return TallyResponse(
        raw_xml=raw_xml,
        created=_extract_int_tag(raw_xml, "CREATED"),
        altered=_extract_int_tag(raw_xml, "ALTERED"),
        deleted=_extract_int_tag(raw_xml, "DELETED"),
        ignored=_extract_int_tag(raw_xml, "IGNORED"),
        exceptions=_extract_int_tag(raw_xml, "EXCEPTIONS"),
        errors=_extract_int_tag(raw_xml, "ERRORS"),
        line_errors=line_errors,
    )


def build_import_envelope(report_name: str, body_xml: str, company: str) -> str:
    """Wrap a Tally import message inside a standard Import Data XML envelope."""
    return (
        "<ENVELOPE>"
        "<HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>"
        "<BODY><IMPORTDATA>"
        "<REQUESTDESC>"
        f"<REPORTNAME>{escape_xml_text(report_name)}</REPORTNAME>"
        f"<STATICVARIABLES><SVCURRENTCOMPANY>{escape_xml_text(company)}</SVCURRENTCOMPANY></STATICVARIABLES>"
        "</REQUESTDESC>"
        f'<REQUESTDATA><TALLYMESSAGE xmlns:UDF="TallyUDF">{body_xml}</TALLYMESSAGE></REQUESTDATA>'
        "</IMPORTDATA></BODY>"
        "</ENVELOPE>"
    )


def build_export_envelope(
    export_id: str,
    company: str,
    export_type: str = "Collection",
    extra_vars: dict[str, str] | None = None,
    tdl_xml: str = "",
) -> str:
    """Build a standard Export Data XML envelope (with optional inline TDL)."""
    vars_xml = f"<SVCURRENTCOMPANY>{escape_xml_text(company)}</SVCURRENTCOMPANY>"
    if extra_vars:
        for key, val in extra_vars.items():
            vars_xml += f"<{key}>{escape_xml_text(val)}</{key}>"

    return (
        "<ENVELOPE>"
        "<HEADER>"
        "<VERSION>1</VERSION>"
        "<TALLYREQUEST>Export</TALLYREQUEST>"
        f"<TYPE>{escape_xml_text(export_type)}</TYPE>"
        f"<ID>{escape_xml_text(export_id)}</ID>"
        "</HEADER>"
        "<BODY><DESC>"
        f"<STATICVARIABLES>{vars_xml}</STATICVARIABLES>"
        f"{tdl_xml}"
        "</DESC></BODY>"
        "</ENVELOPE>"
    )


def build_collection_tdl(
    collection_name: str,
    object_type: str,
    fetch_fields: tuple[str, ...] = ("NAME", "PARENT"),
) -> str:
    """Build an inline TDL Collection block for fast TallyPrime master queries."""
    fields_str = ",".join(fetch_fields)
    return (
        "<TDL><TDLMESSAGE>"
        f'<COLLECTION NAME="{escape_xml_attr(collection_name)}" ISMODIFY="No">'
        f"<TYPE>{escape_xml_text(object_type)}</TYPE>"
        f"<FETCH>{escape_xml_text(fields_str)}</FETCH>"
        "</COLLECTION>"
        "</TDLMESSAGE></TDL>"
    )


def _format_tally_date(value: str | date | datetime) -> str:
    """Convert YYYY-MM-DD, YYYYMMDD, or date/datetime into Tally's YYYYMMDD format."""
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y%m%d")
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y%m%d")
        except ValueError:
            continue
    raise ValueError(f"Unsupported date format: {value!r}. Use YYYY-MM-DD.")


def _ledger_entry_xml(ledger: str, amount: float, is_debit: bool) -> str:
    """Build one ALLLEDGERENTRIES.LIST line following Tally's sign convention.

    Debit  -> ISDEEMEDPOSITIVE=Yes, negative AMOUNT
    Credit -> ISDEEMEDPOSITIVE=No,  positive AMOUNT
    """
    signed_amount = -amount if is_debit else amount
    deemed_positive = "Yes" if is_debit else "No"
    return (
        "<ALLLEDGERENTRIES.LIST>"
        f"<LEDGERNAME>{escape_xml_text(ledger)}</LEDGERNAME>"
        f"<ISDEEMEDPOSITIVE>{deemed_positive}</ISDEEMEDPOSITIVE>"
        f"<AMOUNT>{signed_amount:.2f}</AMOUNT>"
        "</ALLLEDGERENTRIES.LIST>"
    )


def build_simple_voucher_xml(
    voucher_type: str,
    voucher_date: str | date | datetime,
    debit_ledger: str,
    credit_ledger: str,
    amount: float,
    narration: str = "",
) -> str:
    """Build a balanced two-line Tally XML voucher."""
    amt = float(amount)
    if amt <= 0:
        raise ValueError(f"Voucher amount must be positive, got {amount!r}")
    if debit_ledger.strip().casefold() == credit_ledger.strip().casefold():
        raise ValueError("Debit ledger and credit ledger must be different.")

    vtype_attr = escape_xml_attr(voucher_type)
    vtype_text = escape_xml_text(voucher_type)
    tally_date = _format_tally_date(voucher_date)

    return (
        f'<VOUCHER VCHTYPE="{vtype_attr}" ACTION="Create">'
        f"<DATE>{tally_date}</DATE>"
        f"<VOUCHERTYPENAME>{vtype_text}</VOUCHERTYPENAME>"
        f"<NARRATION>{escape_xml_text(narration)}</NARRATION>"
        f"{_ledger_entry_xml(debit_ledger, amt, is_debit=True)}"
        f"{_ledger_entry_xml(credit_ledger, amt, is_debit=False)}"
        "</VOUCHER>"
    )


def build_ledger_xml(name: str, parent_group: str) -> str:
    """Build a minimal Tally XML ledger master creation body."""
    return (
        f'<LEDGER NAME="{escape_xml_attr(name)}" ACTION="Create">'
        f"<NAME>{escape_xml_text(name)}</NAME>"
        f"<PARENT>{escape_xml_text(parent_group)}</PARENT>"
        "</LEDGER>"
    )


class TallyClient:
    """HTTP XML client for communicating with TallyPrime."""

    def __init__(
        self,
        url: str = TALLY_URL,
        company: str = TALLY_COMPANY,
        timeout: int = TALLY_TIMEOUT,
    ) -> None:
        self.url = validate_tally_url(url)
        self.company = company
        self.timeout = timeout

    def check_connection(self) -> dict[str, Any]:
        """Verify whether TallyPrime's HTTP gateway responds on the configured URL."""
        try:
            resp = requests.get(
                self.url,
                timeout=min(self.timeout, 5),
                allow_redirects=False,
            )
            return {
                "reachable": resp.ok,
                "status_code": resp.status_code,
                "message": resp.text.strip(),
            }
        except requests.RequestException as exc:
            return {
                "reachable": False,
                "status_code": None,
                "message": str(exc),
            }

    def send_xml(self, xml_payload: str) -> str:
        """POST a UTF-8 XML payload to TallyPrime and return the raw XML response."""
        try:
            resp = requests.post(
                self.url,
                data=xml_payload.encode("utf-8"),
                headers={"Content-Type": "text/xml; charset=utf-8"},
                timeout=self.timeout,
                allow_redirects=False,
            )
            resp.raise_for_status()
            return resp.text
        except requests.RequestException as exc:
            raise TallyConnectionError(
                f"Failed to communicate with TallyPrime at {self.url}: {exc}"
            ) from exc

    def import_data(self, report_name: str, body_xml: str) -> TallyResponse:
        """Send an Import Data envelope and return a parsed TallyResponse."""
        envelope = build_import_envelope(report_name, body_xml, self.company)
        raw = self.send_xml(envelope)
        return parse_tally_response(raw)

    def export_data(
        self,
        export_id: str,
        export_type: str = "Collection",
        extra_vars: dict[str, str] | None = None,
        tdl_xml: str = "",
    ) -> str:
        """Send an Export Data envelope and return raw XML text."""
        envelope = build_export_envelope(
            export_id=export_id,
            company=self.company,
            export_type=export_type,
            extra_vars=extra_vars,
            tdl_xml=tdl_xml,
        )
        return self.send_xml(envelope)

    def create_ledger(self, name: str, parent_group: str) -> TallyResponse:
        """Create a ledger master in TallyPrime (Phase 1 helper)."""
        body = build_ledger_xml(name, parent_group)
        return self.import_data("All Masters", body)

    def post_simple_voucher(
        self,
        voucher_type: str,
        voucher_date: str | date | datetime,
        debit_ledger: str,
        credit_ledger: str,
        amount: float,
        narration: str = "",
    ) -> TallyResponse:
        """Build and post a simple balanced two-line voucher into TallyPrime."""
        body = build_simple_voucher_xml(
            voucher_type=voucher_type,
            voucher_date=voucher_date,
            debit_ledger=debit_ledger,
            credit_ledger=credit_ledger,
            amount=amount,
            narration=narration,
        )
        return self.import_data("Vouchers", body)
