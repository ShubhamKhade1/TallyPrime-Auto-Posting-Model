"""Guided 7-step workflow state and gating rules for TallyPrime Auto-Poster.

Flow:
    1. Connect -> 2. Choose type -> 3. Upload -> 4. Fix errors
    -> 5. Check ledgers -> 6. Approve -> 7. Result
"""

from __future__ import annotations

from dataclasses import dataclass

WIZARD_STEPS: tuple[str, ...] = (
    "Connect",
    "Choose type",
    "Upload",
    "Fix errors",
    "Check ledgers",
    "Approve",
    "Result",
)


@dataclass(frozen=True)
class StepGate:
    """Whether the user can advance past the current step, and why if blocked."""

    can_next: bool
    reason: str = ""


def evaluate_step_gate(
    step_index: int,
    *,
    tally_reachable: bool = False,
    company_open: bool = False,
    voucher_mode: str = "",
    has_upload: bool = False,
    row_count: int = 0,
    error_count: int = 0,
    ledgers_checked: bool = False,
    ledgers_ok: bool = False,
    ledger_issue_count: int = 0,
    approved: bool = False,
    posting_done: bool = False,
) -> StepGate:
    """Evaluate if 'Next' should be enabled on `step_index` (0-based)."""
    if step_index == 0:  # Connect
        if not tally_reachable:
            return StepGate(False, "Connect to TallyPrime on port 9000 first.")
        if not company_open:
            return StepGate(False, "Open the configured company in TallyPrime before continuing.")
        return StepGate(True)

    if step_index == 1:  # Choose type
        if not voucher_mode.strip():
            return StepGate(False, "Select a voucher type / import mode to continue.")
        return StepGate(True)

    if step_index == 2:  # Upload
        if not has_upload:
            return StepGate(False, "Upload a CSV, Excel, or PDF file to continue.")
        if row_count <= 0:
            return StepGate(False, "The uploaded file has no valid rows to process.")
        return StepGate(True)

    if step_index == 3:  # Fix errors
        if error_count > 0:
            return StepGate(
                False,
                f"Fix {error_count} error(s) in your data before moving to ledger checks.",
            )
        return StepGate(True)

    if step_index == 4:  # Check ledgers
        if not ledgers_checked:
            return StepGate(False, "Run the TallyPrime ledger check before continuing.")
        if not ledgers_ok:
            noun = "issue" if ledger_issue_count == 1 else "issues"
            count_text = f"{ledger_issue_count} ledger {noun}" if ledger_issue_count > 0 else "ledger conflicts"
            return StepGate(False, f"Resolve {count_text} in TallyPrime before approving.")
        return StepGate(True)

    if step_index == 5:  # Approve
        if not approved:
            return StepGate(False, "Tick the approval checkbox to confirm and post.")
        return StepGate(True)

    if step_index == 6:  # Result
        return StepGate(False, "All done — use 'Start Over' to process another batch.") if posting_done else StepGate(False, "Complete posting to view the final result.")

    return StepGate(False, "Unknown workflow step.")


def format_step_bar(current_step: int) -> str:
    """Return a compact markdown progress strip highlighting `current_step`."""
    parts: list[str] = []
    for idx, label in enumerate(WIZARD_STEPS):
        num = idx + 1
        if idx < current_step:
            parts.append(f"✅ {num}. {label}")
        elif idx == current_step:
            parts.append(f"**▶ {num}. {label}**")
        else:
            parts.append(f"{num}. {label}")
    return "  →  ".join(parts)
