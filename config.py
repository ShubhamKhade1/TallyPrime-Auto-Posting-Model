"""Configuration for the TallyPrime Auto-Posting Model.

Defaults target a local TallyPrime test company on port 9000 and an embedded
SQLite database inside ``data/audit/tally_poster.db``. Override via environment
variables (TALLY_URL, TALLY_COMPANY, TALLY_TIMEOUT, DATABASE_URL, etc.).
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


def _parse_csv_env(name: str) -> tuple[str, ...]:
    raw = os.getenv(name, "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


DATABASE_URL: str = os.getenv("DATABASE_URL", "").strip()
DB_PATH: Path = Path(os.getenv("TALLY_DB_PATH", str(AUDIT_DIR / "tally_poster.db")))
ALLOW_LAN_TALLY: bool = os.getenv("ALLOW_LAN_TALLY", "true").strip().casefold() in {"1", "true", "yes"}
TALLY_TRUSTED_HOSTS: tuple[str, ...] = _parse_csv_env("TALLY_TRUSTED_HOSTS")
TALLY_TRUSTED_CIDRS: tuple[str, ...] = _parse_csv_env("TALLY_TRUSTED_CIDRS")
OCR_ENGINE: str = os.getenv("OCR_ENGINE", "auto").strip().casefold()
AUTH_BOOTSTRAP_ADMIN_USER: str = os.getenv("TALLY_ADMIN_USER", "").strip()
AUTH_BOOTSTRAP_ADMIN_PASSWORD: str = os.getenv("TALLY_ADMIN_PASSWORD", "")
MAX_UPLOAD_MB: int = int(os.getenv("MAX_UPLOAD_MB", "25"))
