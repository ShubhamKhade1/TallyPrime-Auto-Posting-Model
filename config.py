"""Configuration for the TallyPrime Auto-Posting Model.

Defaults target a local TallyPrime test company on port 9000.
Override via environment variables (TALLY_URL, TALLY_COMPANY, TALLY_TIMEOUT).
"""

from pathlib import Path
import os

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
SAMPLES_DIR = DATA_DIR / "samples"
RULES_DIR = DATA_DIR / "rules"
AUDIT_DIR = DATA_DIR / "audit"

TALLY_URL: str = os.getenv("TALLY_URL", "http://localhost:9000").rstrip("/")
TALLY_COMPANY: str = os.getenv("TALLY_COMPANY", "Test Company")
TALLY_TIMEOUT: int = int(os.getenv("TALLY_TIMEOUT", "30"))
