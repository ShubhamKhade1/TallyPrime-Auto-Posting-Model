"""Unit tests for one-click backup and restore."""

from io import BytesIO
import zipfile

import pytest

from src.backup import create_backup_zip, restore_backup_zip


class TestBackupAndRestore:
    def test_round_trip_backup_and_restore(self, tmp_path):
        src_audit = tmp_path / "src_audit"
        src_rules = tmp_path / "src_rules"
        src_audit.mkdir()
        src_rules.mkdir()

        (src_rules / "ledger_rules.csv").write_text("keyword,voucher_type\njio,Payment\n", encoding="utf-8")
        (src_audit / "preferences.json").write_text('{"company_name": "Acme"}\n', encoding="utf-8")
        (src_audit / "bank_profiles.json").write_text('{"ICICI": {}}\n', encoding="utf-8")
        (src_audit / "posted.json").write_text('["T001"]\n', encoding="utf-8")
        (src_audit / "audit.jsonl").write_text('{"ref_no":"T001"}\n', encoding="utf-8")

        archive = create_backup_zip(audit_dir=src_audit, rules_dir=src_rules)
        assert len(archive) > 0

        dst_audit = tmp_path / "dst_audit"
        dst_rules = tmp_path / "dst_rules"
        restored = restore_backup_zip(archive, audit_dir=dst_audit, rules_dir=dst_rules)

        assert restored == [
            "audit/audit.jsonl",
            "audit/bank_profiles.json",
            "audit/posted.json",
            "audit/preferences.json",
            "rules/ledger_rules.csv",
        ]
        assert (dst_rules / "ledger_rules.csv").read_text(encoding="utf-8").startswith("keyword,")
        assert '"Acme"' in (dst_audit / "preferences.json").read_text(encoding="utf-8")

    def test_rejects_path_traversal_entry(self, tmp_path):
        buf = BytesIO()
        with zipfile.ZipFile(buf, mode="w") as zf:
            zf.writestr("../evil.txt", "bad")
        with pytest.raises(ValueError, match="Unsafe path"):
            restore_backup_zip(buf.getvalue(), audit_dir=tmp_path / "a", rules_dir=tmp_path / "r")
