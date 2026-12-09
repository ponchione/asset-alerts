import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from asset_alerts.backups import (
    DailyBackup,
    backup_filename,
    list_auto_backups,
    parse_auto_backup_time,
    run_rotating_backup,
)
from asset_alerts.models import Asset, Quote
from asset_alerts.storage import Store

NOW = datetime(2026, 10, 3, 12, tzinfo=UTC)


class RotatingBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "alerts.sqlite3")
        self.store.record_and_evaluate(Quote(Asset.GOLD, Decimal("3100"), NOW), NOW, 900)
        self.backup_dir = self.root / "backups"

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_rotation_keeps_newest_and_never_deletes_manual_backups(self):
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        manual = self.backup_dir / "pre-upgrade-manual.sqlite3"
        manual.write_text("manual snapshot")
        created_paths = []
        for day in range(4):
            created, _pruned = run_rotating_backup(
                self.store, self.backup_dir, keep=2, now=NOW + timedelta(days=day)
            )
            created_paths.append(created)

        managed = [p for p, _t in list_auto_backups(self.backup_dir)]
        self.assertEqual(managed, created_paths[2:])
        self.assertFalse(created_paths[0].exists())
        self.assertFalse(created_paths[1].exists())
        self.assertTrue(manual.exists())
        self.assertEqual(manual.read_text(), "manual snapshot")
        with closing(sqlite3.connect(managed[-1])) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_filename_roundtrip_and_invalid_names_ignored(self):
        name = backup_filename(NOW)
        self.assertEqual(parse_auto_backup_time(Path(name)), NOW)
        self.assertIsNone(parse_auto_backup_time(Path("alerts-20261003.sqlite3")))
        self.assertIsNone(parse_auto_backup_time(Path("auto-alerts-notadate.sqlite3")))

    def test_daily_backup_runs_once_per_local_day_and_respects_disabled(self):
        settings = SimpleNamespace(
            backup_enabled=False,
            backup_dir=self.backup_dir,
            backup_keep=3,
            briefing_timezone="America/New_York",
        )
        self.assertIsNone(DailyBackup(self.store, settings, clock=lambda: NOW).run_if_due())
        self.assertEqual(list_auto_backups(self.backup_dir), [])

        settings.backup_enabled = True
        first = DailyBackup(self.store, settings, clock=lambda: NOW).run_if_due()
        self.assertIsNotNone(first)
        # Same local day (3 hours later) -> skipped
        self.assertIsNone(
            DailyBackup(self.store, settings, clock=lambda: NOW + timedelta(hours=3)).run_if_due()
        )
        # Next local day -> creates second backup
        second = DailyBackup(
            self.store, settings, clock=lambda: NOW + timedelta(days=1)
        ).run_if_due()
        self.assertIsNotNone(second)
        self.assertEqual(len(list_auto_backups(self.backup_dir)), 2)


if __name__ == "__main__":
    unittest.main()
