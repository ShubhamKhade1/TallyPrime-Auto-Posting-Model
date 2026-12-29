"""Phase 1 smoke test for TallyPrime HTTP XML Gateway connectivity.

Usage:
    python smoke_test.py --check          # Test if localhost:9000 is reachable (default)
    python smoke_test.py --dry-run        # Preview XML envelopes without posting
    python smoke_test.py --post           # Post one test voucher to the test company
    python smoke_test.py --post --create-ledger  # Create 'Office Rent' ledger first, then post

Safety:
    Run ONLY against a separate test company in TallyPrime.
"""

from __future__ import annotations

import argparse
import sys

from config import TALLY_COMPANY, TALLY_URL
from src.tally_client import (
    TallyClient,
    TallyConnectionError,
    build_import_envelope,
    build_ledger_xml,
    build_simple_voucher_xml,
)

SAMPLE_VOUCHER = {
    "voucher_type": "Payment",
    "voucher_date": "2026-04-01",
    "debit_ledger": "Office Rent",
    "debit_group": "Indirect Expenses",
    "credit_ledger": "Cash",
    "amount": 15000.00,
    "narration": "Phase 1 smoke test: Rent for April",
}


def print_setup_help(url: str) -> None:
    print(
        "\nTallyPrime is not reachable at "
        f"{url}.\n"
        "Checklist:\n"
        "  1. Open TallyPrime and open your separate TEST company (never live books).\n"
        "  2. Go to F1 (Help) > Settings > Connectivity.\n"
        "  3. Set 'TallyPrime acts as' to Server (or Both) on Port 9000.\n"
        "  4. Verify http://localhost:9000 shows Tally's running message in a browser.\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 1 TallyPrime smoke test")
    parser.add_argument("--url", default=TALLY_URL, help=f"Tally gateway URL (default: {TALLY_URL})")
    parser.add_argument(
        "--company",
        default=TALLY_COMPANY,
        help=f"Tally test company name (default: {TALLY_COMPANY})",
    )
    parser.add_argument("--check", action="store_true", help="Only check HTTP connectivity")
    parser.add_argument("--dry-run", action="store_true", help="Print sample XML envelopes without sending")
    parser.add_argument("--create-ledger", action="store_true", help="Create 'Office Rent' ledger before posting")
    parser.add_argument("--post", action="store_true", help="Post one test Payment voucher")
    args = parser.parse_args()

    client = TallyClient(url=args.url, company=args.company)

    if args.dry_run:
        ledger_xml = build_ledger_xml(SAMPLE_VOUCHER["debit_ledger"], SAMPLE_VOUCHER["debit_group"])
        voucher_xml = build_simple_voucher_xml(
            voucher_type=SAMPLE_VOUCHER["voucher_type"],
            voucher_date=SAMPLE_VOUCHER["voucher_date"],
            debit_ledger=SAMPLE_VOUCHER["debit_ledger"],
            credit_ledger=SAMPLE_VOUCHER["credit_ledger"],
            amount=SAMPLE_VOUCHER["amount"],
            narration=SAMPLE_VOUCHER["narration"],
        )
        print("=== DRY RUN: Ledger Creation Envelope ===")
        print(build_import_envelope("All Masters", ledger_xml, args.company))
        print("\n=== DRY RUN: Voucher Creation Envelope ===")
        print(build_import_envelope("Vouchers", voucher_xml, args.company))
        return 0

    status = client.check_connection()
    if not status["reachable"]:
        print(f"[FAIL] Cannot reach {args.url}: {status['message']}")
        print_setup_help(args.url)
        return 1

    print(f"[OK] TallyPrime reachable at {args.url} (HTTP {status['status_code']})")
    if status["message"]:
        print(f"     Response: {status['message']}")

    if not args.post:
        return 0

    try:
        if args.create_ledger:
            print(
                f"\nCreating ledger '{SAMPLE_VOUCHER['debit_ledger']}' "
                f"under '{SAMPLE_VOUCHER['debit_group']}' in '{args.company}'..."
            )
            ledger_res = client.create_ledger(
                SAMPLE_VOUCHER["debit_ledger"],
                SAMPLE_VOUCHER["debit_group"],
            )
            print(f"     Result: {ledger_res.summary()}")
            if not ledger_res.ok:
                print(f"[FAIL] Ledger creation failed:\n{ledger_res.raw_xml}")
                return 2

        print(f"\nPosting test voucher to '{args.company}'...")
        voucher_res = client.post_simple_voucher(
            voucher_type=SAMPLE_VOUCHER["voucher_type"],
            voucher_date=SAMPLE_VOUCHER["voucher_date"],
            debit_ledger=SAMPLE_VOUCHER["debit_ledger"],
            credit_ledger=SAMPLE_VOUCHER["credit_ledger"],
            amount=SAMPLE_VOUCHER["amount"],
            narration=SAMPLE_VOUCHER["narration"],
        )
        print(f"     Result: {voucher_res.summary()}")
        if voucher_res.posted:
            print("[OK] Test voucher posted! Check Day Book in TallyPrime.")
            return 0

        print(f"[FAIL] Voucher was not created:\n{voucher_res.raw_xml}")
        return 3
    except TallyConnectionError as exc:
        print(f"[FAIL] {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
