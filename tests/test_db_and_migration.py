"""Unit and integration tests for unified SQLite/PostgreSQL DB, migration, and loggers."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path

import pytest

from config import AUDIT_DIR
from src.db import Database, migrate_legacy_audit_dir, schema_ddl
from src.error_handler import ErrorLogger, explain_error
from src.logger import AuditLogger
from src.tally_client import TallyResponse


class _FakeCursor:
    def __init__(self, log: list[tuple[str, tuple]], rows=None, description=None, rowcount=1):
        self.log = log
        self._rows = list(rows or [])
        self.description = description
        self.rowcount = rowcount

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.log.append((sql, params))

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self) -> None:
        pass


class _FakeConnection:
    def __init__(self, cursor_factory):
        self.cursor_factory = cursor_factory
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self):
        return self.cursor_factory()

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


class TestDatabaseSQLiteAndPostgres:
    def test_sqlite_enables_wal_and_foreign_keys_and_creates_schema(self, tmp_path):
        db_path = tmp_path / "app.db"
        with Database(db_path) as db:
            assert db.dialect == "sqlite"
            db.ensure_schema()

            journal = db.fetchone("PRAGMA journal_mode")
            fk = db.fetchone("PRAGMA foreign_keys")
            assert journal is not None and str(next(iter(journal.values()))).casefold() == "wal"
            assert fk is not None and int(next(iter(fk.values()))) == 1

            tables = {
                row["name"]
                for row in db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
            }
            assert {"users", "staged_vouchers", "posted", "audit", "errors"}.issubset(tables)

            # Idempotent re-run
            db.ensure_schema()

    def test_insert_returning_id_and_transaction_rollback(self, tmp_path):
        with Database(tmp_path / "tx.db") as db:
            db.ensure_schema()
            id1 = db.insert_returning_id(
                """
                INSERT INTO users (username, display_name, role, password_hash, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("alice", "Alice", "preparer", "hash1", 1, "2026-04-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"),
            )
            id2 = db.insert_returning_id(
                """
                INSERT INTO users (username, display_name, role, password_hash, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("bob", "Bob", "approver", "hash2", 1, "2026-04-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"),
            )
            assert id1 == 1
            assert id2 == 2

            with pytest.raises(RuntimeError, match="abort"):
                with db.transaction():
                    db.insert_returning_id(
                        """
                        INSERT INTO users (username, display_name, role, password_hash, is_active, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        ("charlie", "Charlie", "admin", "hash3", 1, "2026-04-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"),
                    )
                    raise RuntimeError("abort")

            rows = db.fetchall("SELECT username FROM users ORDER BY id")
            assert [r["username"] for r in rows] == ["alice", "bob"]

    def test_sqlite_dsn_url_resolution(self, tmp_path):
        db_file = tmp_path / "nested" / "dsn.db"
        with Database(f"sqlite:///{db_file.as_posix()}") as db:
            db.ensure_schema()
            assert db_file.exists()

    def test_postgres_ddl_uses_numeric_14_2_and_adapts_sql_and_normalizes_decimal(self):
        ddl = "\n".join(schema_ddl("postgresql"))
        assert "SERIAL PRIMARY KEY" in ddl
        assert "NUMERIC(14, 2)" in ddl
        assert "REAL" not in ddl

        executed: list[tuple[str, tuple]] = []
        fake_conn = _FakeConnection(
            lambda: _FakeCursor(
                executed,
                rows=[(42, Decimal("15000.50"), "what?literal")],
                description=[("id",), ("amount",), ("note",)],
            )
        )
        db = Database(
            "postgresql://user:pass@localhost:5432/tally",
            connection_factory=lambda: fake_conn,
        )
        assert db.dialect == "postgresql"

        row = db.fetchone("SELECT id, amount, note FROM audit WHERE note = 'keep?' AND ref_no = ?", ("R001",))
        assert row is not None
        assert row["id"] == 42
        assert isinstance(row["amount"], float)
        assert row["amount"] == pytest.approx(15000.50)
        assert executed[-1][0] == "SELECT id, amount, note FROM audit WHERE note = 'keep?' AND ref_no = %s"
        assert executed[-1][1] == ("R001",)

        new_id = db.insert_returning_id(
            "INSERT INTO posted (company, ref_no, posted_at) VALUES (?, ?, ?)",
            ("Test Co", "R001", "2026-04-01T00:00:00+00:00"),
        )
        assert new_id == 42
        assert executed[-1][0].endswith("RETURNING id")
        assert "%s" in executed[-1][0]
        assert fake_conn.commits == 2


class TestIsolationAndMigration:
    def test_custom_audit_dir_ignores_global_database_url(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql://bad-host:5432/should_not_connect")
        audit_logger = AuditLogger(audit_dir=tmp_path)
        error_logger = ErrorLogger(audit_dir=tmp_path)

        assert audit_logger.db.dialect == "sqlite"
        assert error_logger.db.dialect == "sqlite"
        assert (tmp_path / "tally_poster.db").exists()

        # Default AUDIT_DIR uses Database.from_config respecting DATABASE_URL
        db_from_default = Database.from_config(audit_dir=AUDIT_DIR)
        assert db_from_default.dialect == "postgresql"

    def test_legacy_migration_imports_and_is_idempotent_and_preserves_same_second_events(self, tmp_path):
        audit_dir = tmp_path / "audit"
        audit_dir.mkdir(parents=True)

        # Two identical same-second lines without event_uid should both migrate once
        line1 = json.dumps(
            {
                "timestamp": "2026-04-01T10:00:00+00:00",
                "company": "Acme Ltd",
                "ref_no": "INV-001",
                "voucher_type": "Sales",
                "status": "POSTED",
                "payload_sha256": "a" * 64,
                "created": 1,
                "line_errors": ["warn1"],
            }
        )
        line2 = json.dumps(
            {
                "timestamp": "2026-04-01T10:00:00+00:00",
                "company": "Acme Ltd",
                "ref_no": "INV-001",
                "voucher_type": "Sales",
                "status": "POSTED",
                "payload_sha256": "a" * 64,
                "created": 1,
                "line_errors": ["warn1"],
            }
        )
        (audit_dir / "audit.jsonl").write_text(f"{line1}\n{line2}\n", encoding="utf-8")
        (audit_dir / "posted.json").write_text(json.dumps(["INV-001", "LEGACY-ONLY"]), encoding="utf-8")
        err_line = json.dumps(
            {
                "timestamp": "2026-04-01T10:01:00+00:00",
                "source": "CLI",
                "company": "Acme Ltd",
                "ref_no": "INV-002",
                "category": "TALLY_OFFLINE",
                "title": "Could not connect",
                "message": "Offline",
                "suggested_fix": "Start Tally",
                "context": "",
                "raw_error": "Connection refused",
            }
        )
        (audit_dir / "errors.jsonl").write_text(f"{err_line}\n", encoding="utf-8")

        with Database(audit_dir / "tally_poster.db") as db:
            report1 = migrate_legacy_audit_dir(audit_dir, db)
            assert report1.audit_migrated == 2
            assert report1.posted_migrated == 2
            assert report1.errors_migrated == 1
            assert report1.skipped_existing == 0

            posted_rows = db.fetchall("SELECT company, ref_no, voucher_type, payload_sha256 FROM posted ORDER BY ref_no")
            assert len(posted_rows) == 2
            assert posted_rows[0]["ref_no"] == "INV-001"
            assert posted_rows[0]["company"] == "Acme Ltd"
            assert posted_rows[0]["voucher_type"] == "Sales"
            assert posted_rows[0]["payload_sha256"] == "a" * 64
            assert posted_rows[1]["ref_no"] == "LEGACY-ONLY"
            assert posted_rows[1]["company"] == ""

            # Second run must skip everything
            report2 = migrate_legacy_audit_dir(audit_dir, db)
            assert report2.audit_migrated == 0
            assert report2.posted_migrated == 0
            assert report2.errors_migrated == 0
            assert report2.skipped_existing == 5

    def test_auto_migrate_does_not_double_count_newly_recorded_events(self, tmp_path):
        logger1 = AuditLogger(audit_dir=tmp_path)
        resp = TallyResponse(
            raw_xml="<RESPONSE><CREATED>1</CREATED><LINEERROR>Minor note</LINEERROR></RESPONSE>",
            created=1,
            line_errors=["Minor note"],
        )
        recorded = logger1.record(
            ref_no="R-100",
            voucher_type="Payment",
            status="POSTED",
            company="Alpha Co",
            payload_xml="<VOUCHER/>",
            response=resp,
            actor_username="prep_user",
            actor_role="preparer",
            staged_voucher_id=7,
            amount=2500.75,
        )
        assert recorded["event_uid"]

        err_logger1 = ErrorLogger(audit_dir=tmp_path)
        err_logger1.record("Connection refused", source="TEST", ref_no="R-101", company="Alpha Co", actor_username="prep_user")

        # Re-instantiating with auto_migrate=True must NOT duplicate events
        logger2 = AuditLogger(audit_dir=tmp_path, auto_migrate=True)
        events = logger2.read_events()
        assert len(events) == 1
        assert events[0]["event_uid"] == recorded["event_uid"]
        assert events[0]["actor_username"] == "prep_user"
        assert events[0]["actor_role"] == "preparer"
        assert events[0]["staged_voucher_id"] == 7
        assert events[0]["amount"] == pytest.approx(2500.75)
        assert events[0]["line_errors"] == ["Minor note"]

        err_logger2 = ErrorLogger(audit_dir=tmp_path, auto_migrate=True)
        err_events = err_logger2.read_events()
        assert len(err_events) == 1
        assert err_events[0]["actor_username"] == "prep_user"

    def test_company_scoped_is_posted_and_posted_json_resync_and_filters(self, tmp_path):
        logger = AuditLogger(audit_dir=tmp_path)
        ok = TallyResponse(raw_xml="<CREATED>1</CREATED>", created=1)
        logger.record(ref_no="V-002", voucher_type="Sales", status="POSTED", company="Beta Co", response=ok, actor_username="u2")
        logger.record(ref_no="V-001", voucher_type="Purchase", status="POSTED", company="Alpha Co", response=ok, actor_username="u1")
        logger.record(ref_no="V-003", voucher_type="Payment", status="FAILED", company="Alpha Co", actor_username="u1")

        # Legacy-style company='' row
        logger.db.execute(
            "INSERT INTO posted (company, ref_no, posted_at) VALUES (?, ?, ?)",
            ("", "V-LEGACY", "2026-04-01T00:00:00+00:00"),
        )
        logger.record(ref_no="V-004", voucher_type="Journal", status="POSTED", company="Gamma Co", response=ok, actor_username="u2")

        assert logger.is_posted("V-001") is True
        assert logger.is_posted("V-001", company="Alpha Co") is True
        assert logger.is_posted("V-001", company="Beta Co") is False
        assert logger.is_posted("V-LEGACY", company="Beta Co") is True

        posted_json = json.loads((tmp_path / "posted.json").read_text(encoding="utf-8"))
        assert posted_json == ["V-001", "V-002", "V-004", "V-LEGACY"]

        assert len(logger.read_events(status="POSTED")) == 3
        assert len(logger.read_events(company="Alpha Co")) == 2
        assert len(logger.read_events(actor_username="u2")) == 2
        assert len(logger.read_events(limit=2)) == 2


class TestNewErrorRules:
    def test_matches_new_security_ocr_auth_and_hsn_rules_without_false_positives(self):
        assert explain_error("Untrusted TallyPrime URL 'http://8.8.8.8:9000'").category == "UNTRUSTED_TALLY_URL"
        assert explain_error("Local OCR engine (rapidocr/pytesseract) unavailable").category == "OCR_UNAVAILABLE"
        assert explain_error("Invalid username or password").category == "AUTH_ERROR"
        assert explain_error("AuthorizationError: user is not permitted to post").category == "PERMISSION_DENIED"
        assert explain_error("Row 2: missing HSN/SAC code").category == "INVALID_HSN"
        # Ensure short substrings like 'sac' or 'rate' inside ordinary words do NOT trigger INVALID_HSN
        assert explain_error("Failed to generate accurate transaction summary").category == "GENERAL"


class TestResilienceAndConcurrency:
    def test_corrupt_jsonl_lines_are_skipped_during_migration(self, tmp_path):
        audit_dir = tmp_path / "corrupt_audit"
        audit_dir.mkdir(parents=True)

        valid_audit = json.dumps(
            {
                "timestamp": "2026-04-01T10:00:00+00:00",
                "company": "Acme",
                "ref_no": "OK-1",
                "voucher_type": "Payment",
                "status": "POSTED",
            }
        )
        (audit_dir / "audit.jsonl").write_text(
            f"{{broken json\n[1, 2, 3]\n{valid_audit}\n",
            encoding="utf-8",
        )

        valid_err = json.dumps(
            {
                "timestamp": "2026-04-01T10:01:00+00:00",
                "source": "UI",
                "category": "GENERAL",
                "title": "Err",
                "message": "Msg",
                "suggested_fix": "Fix",
                "raw_error": "boom",
            }
        )
        (audit_dir / "errors.jsonl").write_text(
            f"not-json\n\"a-string\"\n{valid_err}\n",
            encoding="utf-8",
        )

        audit_logger = AuditLogger(audit_dir=audit_dir)
        err_logger = ErrorLogger(audit_dir=audit_dir)

        events = audit_logger.read_events()
        assert len(events) == 1
        assert events[0]["ref_no"] == "OK-1"

        err_events = err_logger.read_events()
        assert len(err_events) == 1
        assert err_events[0]["raw_error"] == "boom"

    def test_postgres_commits_on_read_rolls_back_on_error_and_closes_cursors(self):
        executed: list[tuple[str, tuple]] = []
        closed_cursors: list[bool] = []

        class _TrackingCursor(_FakeCursor):
            def __init__(self, fail=False):
                super().__init__(executed, rows=[(1,)], description=[("id",)], rowcount=1)
                self._fail = fail

            def execute(self, sql: str, params: tuple = ()) -> None:
                if self._fail:
                    raise RuntimeError("sql failure")
                super().execute(sql, params)

            def close(self) -> None:
                closed_cursors.append(True)

        fail_next = [False]
        fake_conn = _FakeConnection(lambda: _TrackingCursor(fail=fail_next[0]))
        db = Database("postgresql://user:pass@localhost:5432/tally", connection_factory=lambda: fake_conn)

        res = db.execute("UPDATE posted SET amount = ? WHERE ref_no = ?", (10.0, "R1"))
        assert res.rowcount == 1
        assert fake_conn.commits == 1

        db.fetchone("SELECT id FROM posted WHERE ref_no = ?", ("R1",))
        db.fetchall("SELECT id FROM posted")
        assert fake_conn.commits == 3

        fail_next[0] = True
        with pytest.raises(RuntimeError, match="sql failure"):
            db.fetchone("SELECT id FROM broken")
        with pytest.raises(RuntimeError, match="sql failure"):
            db.execute("DELETE FROM broken")
        assert fake_conn.rollbacks == 2
        assert len(closed_cursors) == 5

    def test_transaction_immediate_and_staged_posting_status_and_partial_unique_index(self, tmp_path):
        import sqlite3

        db_path = tmp_path / "staged.db"
        with Database(db_path) as db:
            db.ensure_schema()
            with db.transaction(immediate=True):
                assert db._get_conn().in_transaction is True
                sid = db.insert_returning_id(
                    """
                    INSERT INTO staged_vouchers (
                        batch_id, company, mode, ref_no, voucher_type, voucher_date,
                        amount, payload_json, status, staged_by, staged_at
                    )
                    VALUES ('b1', 'Co', 'CORE', 'REF-1', 'Payment', '2026-04-01', 100.0, '{}', 'STAGED', 'u1', '2026-04-01T00:00:00+00:00')
                    """
                )
                assert sid == 1

            # Partial unique index blocks duplicate active (STAGED/APPROVED) for same company & ref_no
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    """
                    INSERT INTO staged_vouchers (
                        batch_id, company, mode, ref_no, voucher_type, voucher_date,
                        amount, payload_json, status, staged_by, staged_at
                    )
                    VALUES ('b2', 'Co', 'CORE', 'ref-1', 'Payment', '2026-04-01', 100.0, '{}', 'APPROVED', 'u1', '2026-04-01T00:00:00+00:00')
                    """
                )

            # POSTING status is allowed by CHECK constraint and does not conflict with partial index
            db.execute("UPDATE staged_vouchers SET status = 'POSTING' WHERE id = ?", (sid,))
            row = db.fetchone("SELECT status FROM staged_vouchers WHERE id = ?", (sid,))
            assert row is not None and row["status"] == "POSTING"
