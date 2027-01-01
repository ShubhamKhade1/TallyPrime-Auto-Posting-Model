"""Unified SQLite / PostgreSQL persistence layer and legacy audit migration.

Supports SQLite (default, WAL mode + foreign keys) via Python's stdlib ``sqlite3``
and PostgreSQL via ``psycopg`` / ``psycopg2`` when ``DATABASE_URL`` begins with
``postgresql://`` or ``postgres://`` (plus an injectable ``connection_factory``
for offline dialect testing).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any

from config import AUDIT_DIR, DATABASE_URL, DB_PATH


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    return value


def _rows_to_dicts(cursor: Any, rows: Sequence[Any]) -> list[dict[str, Any]]:
    if not rows:
        return []
    first = rows[0]
    if isinstance(first, Mapping):
        return [{str(k): _normalize_value(v) for k, v in dict(row).items()} for row in rows]
    if isinstance(first, sqlite3.Row):
        return [{k: _normalize_value(row[k]) for k in row.keys()} for row in rows]
    col_names = [desc[0] for desc in (cursor.description or ())]
    return [
        {col: _normalize_value(val) for col, val in zip(col_names, row)}
        for row in rows
    ]


def _resolve_sqlite_path(dsn_or_path: str | Path | None) -> str | Path:
    if dsn_or_path is None:
        return DB_PATH
    if isinstance(dsn_or_path, Path):
        return dsn_or_path
    text = str(dsn_or_path).strip()
    if text == ":memory:" or text == "sqlite:///:memory:":
        return ":memory:"
    if text.startswith("sqlite:///"):
        raw_path = text[len("sqlite:///") :]
        # Handle sqlite:///C:/path/file.db on Windows
        if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
            raw_path = raw_path[1:]
        return Path(raw_path)
    return Path(text)


def _adapt_sql_placeholders(sql: str, dialect: str) -> str:
    """Convert ``?`` placeholders outside single-quoted literals to ``%s`` for PostgreSQL."""
    if dialect == "sqlite":
        return sql
    out: list[str] = []
    in_single_quote = False
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single_quote and i + 1 < length and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single_quote = not in_single_quote
        elif ch == "?" and not in_single_quote:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def schema_ddl(dialect: str = "sqlite") -> list[str]:
    """Return idempotent DDL statements for the 5-table unified schema."""
    normalized = dialect.strip().casefold()
    if normalized not in {"sqlite", "postgresql"}:
        raise ValueError(f"Unsupported database dialect: {dialect!r}")

    pk_col = "INTEGER PRIMARY KEY AUTOINCREMENT" if normalized == "sqlite" else "SERIAL PRIMARY KEY"
    money_not_null = "REAL NOT NULL" if normalized == "sqlite" else "NUMERIC(14, 2) NOT NULL"
    money_default = (
        "REAL NOT NULL DEFAULT 0.0"
        if normalized == "sqlite"
        else "NUMERIC(14, 2) NOT NULL DEFAULT 0.00"
    )

    return [
        f"""
        CREATE TABLE IF NOT EXISTS users (
            id {pk_col},
            username TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL CHECK (role IN ('preparer', 'approver', 'admin')),
            password_hash TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """.strip(),
        f"""
        CREATE TABLE IF NOT EXISTS staged_vouchers (
            id {pk_col},
            batch_id TEXT NOT NULL,
            company TEXT NOT NULL,
            mode TEXT NOT NULL,
            ref_no TEXT NOT NULL,
            voucher_type TEXT NOT NULL,
            voucher_date TEXT NOT NULL,
            amount {money_not_null},
            payload_json TEXT NOT NULL,
            payload_xml TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL CHECK (status IN ('STAGED', 'APPROVED', 'POSTING', 'REJECTED', 'POSTED', 'FAILED')),
            staged_by TEXT NOT NULL,
            staged_at TEXT NOT NULL,
            reviewed_by TEXT NOT NULL DEFAULT '',
            reviewed_at TEXT NOT NULL DEFAULT '',
            review_note TEXT NOT NULL DEFAULT '',
            posted_at TEXT NOT NULL DEFAULT ''
        )
        """.strip(),
        "CREATE INDEX IF NOT EXISTS idx_staged_vouchers_status_company ON staged_vouchers (status, company)",
        "CREATE INDEX IF NOT EXISTS idx_staged_vouchers_ref_company ON staged_vouchers (ref_no, company)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_staged_active_unique ON staged_vouchers(company, LOWER(ref_no)) WHERE status IN ('STAGED', 'APPROVED')",
        f"""
        CREATE TABLE IF NOT EXISTS posted (
            id {pk_col},
            company TEXT NOT NULL DEFAULT '',
            ref_no TEXT NOT NULL,
            voucher_type TEXT NOT NULL DEFAULT '',
            amount {money_default},
            payload_sha256 TEXT NOT NULL DEFAULT '',
            posted_by TEXT NOT NULL DEFAULT '',
            posted_at TEXT NOT NULL,
            UNIQUE(company, ref_no)
        )
        """.strip(),
        f"""
        CREATE TABLE IF NOT EXISTS audit (
            id {pk_col},
            event_uid TEXT UNIQUE,
            timestamp TEXT NOT NULL,
            company TEXT NOT NULL DEFAULT '',
            ref_no TEXT NOT NULL DEFAULT '',
            voucher_type TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            actor_username TEXT NOT NULL DEFAULT '',
            actor_role TEXT NOT NULL DEFAULT '',
            staged_voucher_id INTEGER NULL,
            amount {money_default},
            payload_sha256 TEXT NOT NULL DEFAULT '',
            created INTEGER NOT NULL DEFAULT 0,
            altered INTEGER NOT NULL DEFAULT 0,
            deleted INTEGER NOT NULL DEFAULT 0,
            errors INTEGER NOT NULL DEFAULT 0,
            exceptions INTEGER NOT NULL DEFAULT 0,
            line_errors_json TEXT NOT NULL DEFAULT '[]',
            raw_response TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT ''
        )
        """.strip(),
        f"""
        CREATE TABLE IF NOT EXISTS errors (
            id {pk_col},
            error_uid TEXT UNIQUE,
            timestamp TEXT NOT NULL,
            source TEXT NOT NULL,
            company TEXT NOT NULL DEFAULT '',
            ref_no TEXT NOT NULL DEFAULT '',
            actor_username TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            suggested_fix TEXT NOT NULL,
            context TEXT NOT NULL DEFAULT '',
            raw_error TEXT NOT NULL DEFAULT ''
        )
        """.strip(),
    ]


@dataclass(frozen=True)
class ExecuteResult:
    """Lightweight cursor summary returned by ``Database.execute`` after closing the DB cursor."""

    rowcount: int = 0

    def close(self) -> None:
        """No-op for compatibility with cursor-like callers."""
        return None


class Database:
    """Thread-safe database abstraction over SQLite (default) and PostgreSQL."""

    def __init__(
        self,
        dsn_or_path: str | Path | None = None,
        *,
        connection_factory: Callable[[], Any] | None = None,
        dialect: str | None = None,
    ) -> None:
        self._connection_factory = connection_factory
        self._lock = threading.RLock()
        self._conn: Any = None
        self._tx_depth = 0

        if dialect is not None:
            norm_dialect = dialect.strip().casefold()
            if norm_dialect not in {"sqlite", "postgresql"}:
                raise ValueError(f"Unsupported database dialect: {dialect!r}")
            self._dialect = norm_dialect
        elif isinstance(dsn_or_path, str) and dsn_or_path.strip().casefold().startswith(
            ("postgresql://", "postgres://")
        ):
            self._dialect = "postgresql"
        else:
            self._dialect = "sqlite"

        if self._dialect == "postgresql":
            self._dsn = str(dsn_or_path or "").strip()
            self._sqlite_path: str | Path | None = None
        else:
            self._dsn = ""
            self._sqlite_path = _resolve_sqlite_path(dsn_or_path)

    @property
    def dialect(self) -> str:
        return self._dialect

    @classmethod
    def from_config(
        cls,
        *,
        audit_dir: Path | None = None,
        database_url: str | None = None,
    ) -> Database:
        """Build a Database from explicit overrides, isolated audit_dir, or global config.

        When ``database_url`` is ``None`` and ``audit_dir`` differs from the default
        ``AUDIT_DIR``, always isolate to ``Path(audit_dir) / "tally_poster.db"``
        (ignoring global ``DATABASE_URL``) so tests remain isolated.
        """
        if database_url is not None:
            cleaned = database_url.strip()
            if cleaned:
                return cls(cleaned)
            if audit_dir is not None:
                return cls(Path(audit_dir) / "tally_poster.db")
            return cls(DB_PATH)

        if audit_dir is not None and Path(audit_dir).resolve() != Path(AUDIT_DIR).resolve():
            return cls(Path(audit_dir) / "tally_poster.db")

        env_url = os.getenv("DATABASE_URL", DATABASE_URL).strip()
        if env_url:
            return cls(env_url)

        env_db_path = os.getenv("TALLY_DB_PATH", "").strip()
        if env_db_path:
            return cls(Path(env_db_path))

        if audit_dir is not None:
            return cls(Path(audit_dir) / "tally_poster.db")

        return cls(DB_PATH)

    def _open_connection(self) -> Any:
        if self._connection_factory is not None:
            return self._connection_factory()

        if self._dialect == "postgresql":
            if not self._dsn:
                raise ValueError("PostgreSQL DATABASE_URL must not be empty.")
            try:
                import psycopg  # type: ignore[import-not-found]

                return psycopg.connect(self._dsn)
            except ImportError:
                try:
                    import psycopg2  # type: ignore[import-not-found]

                    return psycopg2.connect(self._dsn)
                except ImportError as exc:
                    raise RuntimeError(
                        "PostgreSQL backend requires 'psycopg' or 'psycopg2' to be installed."
                    ) from exc

        assert self._sqlite_path is not None
        if self._sqlite_path != ":memory:":
            Path(self._sqlite_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self._sqlite_path),
            check_same_thread=False,
            timeout=30.0,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _get_conn(self) -> Any:
        if self._conn is None:
            self._conn = self._open_connection()
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None
                    self._tx_depth = 0

    def __enter__(self) -> Database:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _adapt_sql(self, sql: str) -> str:
        return _adapt_sql_placeholders(sql, self._dialect)

    def get_schema_statements(self) -> list[str]:
        return schema_ddl(self._dialect)

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[None]:
        with self._lock:
            conn = self._get_conn()
            is_outer = self._tx_depth == 0
            if is_outer and immediate and self._dialect == "sqlite":
                if not getattr(conn, "in_transaction", False):
                    cur = conn.cursor()
                    try:
                        cur.execute("BEGIN IMMEDIATE")
                    finally:
                        cur.close()
            self._tx_depth += 1
            try:
                yield
            except Exception:
                self._tx_depth -= 1
                if self._tx_depth == 0:
                    conn.rollback()
                raise
            else:
                self._tx_depth -= 1
                if self._tx_depth == 0:
                    conn.commit()

    def ensure_schema(self) -> None:
        with self.transaction():
            conn = self._get_conn()
            for stmt in self.get_schema_statements():
                cur = conn.cursor()
                try:
                    cur.execute(self._adapt_sql(stmt))
                finally:
                    cur.close()

    def execute(self, sql: str, params: Sequence[Any] | tuple[Any, ...] = ()) -> ExecuteResult:
        with self._lock:
            conn = self._get_conn()
            cur = conn.cursor()
            try:
                cur.execute(self._adapt_sql(sql), tuple(params))
                rowcount = int(getattr(cur, "rowcount", 0) or 0)
                if self._tx_depth == 0:
                    conn.commit()
                return ExecuteResult(rowcount=rowcount)
            except Exception:
                if self._tx_depth == 0:
                    conn.rollback()
                raise
            finally:
                cur.close()

    def insert_returning_id(self, sql: str, params: Sequence[Any] | tuple[Any, ...] = ()) -> int:
        stripped = sql.rstrip()
        if stripped.endswith(";"):
            stripped = stripped[:-1].rstrip()
        if "returning" not in stripped.casefold():
            stripped = f"{stripped} RETURNING id"

        with self._lock:
            conn = self._get_conn()
            cur = conn.cursor()
            try:
                cur.execute(self._adapt_sql(stripped), tuple(params))
                row = cur.fetchone()
                if row is None:
                    raise RuntimeError("INSERT ... RETURNING id did not return a row.")
                if isinstance(row, Mapping):
                    new_id = int(row["id"])
                elif isinstance(row, sqlite3.Row):
                    new_id = int(row[0])
                else:
                    new_id = int(row[0])
                if self._tx_depth == 0:
                    conn.commit()
                return new_id
            except Exception:
                if self._tx_depth == 0:
                    conn.rollback()
                raise
            finally:
                cur.close()

    def fetchall(
        self, sql: str, params: Sequence[Any] | tuple[Any, ...] = ()
    ) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._get_conn()
            cur = conn.cursor()
            try:
                cur.execute(self._adapt_sql(sql), tuple(params))
                rows = cur.fetchall()
                result = _rows_to_dicts(cur, rows)
                if self._tx_depth == 0:
                    conn.commit()
                return result
            except Exception:
                if self._tx_depth == 0:
                    conn.rollback()
                raise
            finally:
                cur.close()

    def fetchone(
        self, sql: str, params: Sequence[Any] | tuple[Any, ...] = ()
    ) -> dict[str, Any] | None:
        with self._lock:
            conn = self._get_conn()
            cur = conn.cursor()
            try:
                cur.execute(self._adapt_sql(sql), tuple(params))
                row = cur.fetchone()
                result = _rows_to_dicts(cur, [row])[0] if row is not None else None
                if self._tx_depth == 0:
                    conn.commit()
                return result
            except Exception:
                if self._tx_depth == 0:
                    conn.rollback()
                raise
            finally:
                cur.close()


@dataclass(frozen=True)
class MigrationReport:
    """Summary of records imported from legacy JSON/JSONL audit files."""

    posted_migrated: int = 0
    audit_migrated: int = 0
    errors_migrated: int = 0
    skipped_existing: int = 0


def migrate_legacy_audit_dir(audit_dir: Path | str, db: Database) -> MigrationReport:
    """Idempotently import ``audit.jsonl``, ``posted.json``, and ``errors.jsonl`` into ``db``."""
    base_dir = Path(audit_dir)
    db.ensure_schema()

    audit_migrated = 0
    posted_migrated = 0
    errors_migrated = 0
    skipped_existing = 0

    posted_meta_by_ref: dict[str, dict[str, Any]] = {}

    audit_path = base_dir / "audit.jsonl"
    posted_path = base_dir / "posted.json"
    errors_path = base_dir / "errors.jsonl"

    with db.transaction():
        # 1. Import audit.jsonl first so we can enrich posted.json rows with company/type/hash
        if audit_path.exists():
            raw_lines = audit_path.read_text(encoding="utf-8").splitlines()
            for line_no, raw_line in enumerate(raw_lines, start=1):
                if not raw_line.strip():
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                stored_uid = str(entry.get("event_uid") or "").strip()
                event_uid = stored_uid or hashlib.sha256(
                    f"{line_no}:{raw_line}".encode("utf-8")
                ).hexdigest()

                ref_no = str(entry.get("ref_no", "")).strip()
                company = str(entry.get("company", ""))
                voucher_type = str(entry.get("voucher_type", ""))
                status = str(entry.get("status", ""))
                timestamp = str(entry.get("timestamp", "")) or _utc_now_iso()
                actor_username = str(entry.get("actor_username", ""))
                actor_role = str(entry.get("actor_role", ""))
                staged_voucher_id = entry.get("staged_voucher_id")
                amount = float(entry.get("amount", 0.0) or 0.0)
                payload_hash = str(entry.get("payload_sha256", ""))
                created = int(entry.get("created", 0) or 0)
                altered = int(entry.get("altered", 0) or 0)
                deleted = int(entry.get("deleted", 0) or 0)
                errors = int(entry.get("errors", 0) or 0)
                exceptions = int(entry.get("exceptions", 0) or 0)
                line_errors_val = entry.get("line_errors", [])
                if isinstance(line_errors_val, str):
                    line_errors_json = line_errors_val
                else:
                    line_errors_json = json.dumps(list(line_errors_val or []), ensure_ascii=False)
                raw_response = str(entry.get("raw_response", ""))
                note = str(entry.get("note", ""))

                if status == "POSTED" and ref_no:
                    posted_meta_by_ref[ref_no] = {
                        "company": company,
                        "voucher_type": voucher_type,
                        "amount": amount,
                        "payload_sha256": payload_hash,
                        "posted_by": actor_username,
                        "posted_at": timestamp,
                    }

                cur = db.execute(
                    """
                    INSERT INTO audit (
                        event_uid, timestamp, company, ref_no, voucher_type, status,
                        actor_username, actor_role, staged_voucher_id, amount,
                        payload_sha256, created, altered, deleted, errors, exceptions,
                        line_errors_json, raw_response, note
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(event_uid) DO NOTHING
                    """,
                    (
                        event_uid,
                        timestamp,
                        company,
                        ref_no,
                        voucher_type,
                        status,
                        actor_username,
                        actor_role,
                        staged_voucher_id,
                        amount,
                        payload_hash,
                        created,
                        altered,
                        deleted,
                        errors,
                        exceptions,
                        line_errors_json,
                        raw_response,
                        note,
                    ),
                )
                try:
                    if getattr(cur, "rowcount", 0) > 0:
                        audit_migrated += 1
                    else:
                        skipped_existing += 1
                finally:
                    cur.close()

        # 2. Import posted.json into posted
        if posted_path.exists():
            raw_posted = posted_path.read_text(encoding="utf-8").strip()
            if raw_posted:
                data = json.loads(raw_posted)
                if not isinstance(data, list):
                    raise ValueError(f"Expected JSON list in {posted_path}")
                for item in data:
                    ref_clean = str(item).strip()
                    if not ref_clean:
                        continue
                    meta = posted_meta_by_ref.get(ref_clean)
                    if meta is None:
                        db_meta = db.fetchone(
                            """
                            SELECT company, voucher_type, amount, payload_sha256,
                                   actor_username AS posted_by, timestamp AS posted_at
                            FROM audit
                            WHERE ref_no = ? AND status = 'POSTED'
                            ORDER BY id DESC
                            LIMIT 1
                            """,
                            (ref_clean,),
                        )
                        meta = db_meta or {}

                    cur = db.execute(
                        """
                        INSERT INTO posted (
                            company, ref_no, voucher_type, amount,
                            payload_sha256, posted_by, posted_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(company, ref_no) DO NOTHING
                        """,
                        (
                            str(meta.get("company", "")),
                            ref_clean,
                            str(meta.get("voucher_type", "")),
                            float(meta.get("amount", 0.0) or 0.0),
                            str(meta.get("payload_sha256", "")),
                            str(meta.get("posted_by", "")),
                            str(meta.get("posted_at", "")) or _utc_now_iso(),
                        ),
                    )
                    try:
                        if getattr(cur, "rowcount", 0) > 0:
                            posted_migrated += 1
                        else:
                            skipped_existing += 1
                    finally:
                        cur.close()

        # 3. Import errors.jsonl into errors
        if errors_path.exists():
            raw_err_lines = errors_path.read_text(encoding="utf-8").splitlines()
            for line_no, raw_line in enumerate(raw_err_lines, start=1):
                if not raw_line.strip():
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                stored_uid = str(entry.get("error_uid") or "").strip()
                error_uid = stored_uid or hashlib.sha256(
                    f"{line_no}:{raw_line}".encode("utf-8")
                ).hexdigest()

                cur = db.execute(
                    """
                    INSERT INTO errors (
                        error_uid, timestamp, source, company, ref_no,
                        actor_username, category, title, message,
                        suggested_fix, context, raw_error
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(error_uid) DO NOTHING
                    """,
                    (
                        error_uid,
                        str(entry.get("timestamp", "")) or _utc_now_iso(),
                        str(entry.get("source", "UI")),
                        str(entry.get("company", "")),
                        str(entry.get("ref_no", "")),
                        str(entry.get("actor_username", "")),
                        str(entry.get("category", "GENERAL")),
                        str(entry.get("title", "")),
                        str(entry.get("message", "")),
                        str(entry.get("suggested_fix", "")),
                        str(entry.get("context", "")),
                        str(entry.get("raw_error", "")),
                    ),
                )
                try:
                    if getattr(cur, "rowcount", 0) > 0:
                        errors_migrated += 1
                    else:
                        skipped_existing += 1
                finally:
                    cur.close()

    return MigrationReport(
        posted_migrated=posted_migrated,
        audit_migrated=audit_migrated,
        errors_migrated=errors_migrated,
        skipped_existing=skipped_existing,
    )
