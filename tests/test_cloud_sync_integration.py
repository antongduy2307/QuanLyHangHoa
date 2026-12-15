"""Real Postgres round trip. Runs only when CLOUD_SYNC_TEST_DATABASE_URL is set.

The URL needs a role that may create schemas: each test creates its own temporary
schema (never ``desktop_sync``) and drops it afterwards.
"""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from zipfile import ZipFile

from core.config import Settings
from modules.cloud_sync.service import CloudSyncService
from modules.cloud_sync.snapshot import create_snapshot
from modules.cloud_sync.uploader import SnapshotUploader


DATABASE_URL = os.environ.get("CLOUD_SYNC_TEST_DATABASE_URL", "").strip()


def _write_sqlite(path: Path, rows: int) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, name TEXT)")
        connection.executemany("INSERT INTO items (name) VALUES (?)", [(f"item-{index}",) for index in range(rows)])
        connection.commit()
    finally:
        connection.close()


@unittest.skipUnless(DATABASE_URL, "CLOUD_SYNC_TEST_DATABASE_URL is not set")
class CloudSyncIntegrationTestCase(unittest.TestCase):
    def setUp(self) -> None:
        import psycopg

        self.psycopg = psycopg
        self.schema = f"cloud_sync_test_{uuid.uuid4().hex[:12]}"
        self._tmp = tempfile.TemporaryDirectory(prefix="cloud-sync-it-")
        self.root = Path(self._tmp.name)
        self.app_db = self.root / "appdata" / "app.db"
        self.app_db.parent.mkdir(parents=True)
        _write_sqlite(self.app_db, rows=5)

    def tearDown(self) -> None:
        with self.psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=10) as connection:
            connection.execute(f"DROP SCHEMA IF EXISTS {self.schema} CASCADE")
        self._tmp.cleanup()

    def _uploader(self, connection_string: str = DATABASE_URL) -> SnapshotUploader:
        return SnapshotUploader(connection_string, schema=self.schema)

    def test_upload_creates_table_then_list_download_and_retention(self) -> None:
        uploader = self._uploader()
        snapshot = create_snapshot((("app.db", self.app_db),), work_dir=self.root / "work")

        first = uploader.upload(snapshot)
        listed = uploader.list_snapshots(20)
        self.assertEqual([item.id for item in listed], [first.snapshot_id])
        self.assertEqual(listed[0].content_sha256, snapshot.content_sha256)
        self.assertEqual(listed[0].size_bytes, snapshot.size_bytes)
        self.assertEqual(uploader.download(first.snapshot_id), snapshot.zip_bytes)

        # Seed history: one row older than 30 days, two rows in the same hour 5 days ago.
        with self.psycopg.connect(DATABASE_URL, connect_timeout=10) as connection:
            rows = connection.execute(
                f"INSERT INTO {self.schema}.snapshots (created_at, app_version, content_sha256, size_bytes, content) "
                "VALUES "
                "(now() - interval '40 days', 'old', 'x', 1, '\\x00'), "
                "(date_trunc('hour', now()) - interval '5 days' + interval '1 minute', 'old', 'x', 1, '\\x00'), "
                "(date_trunc('hour', now()) - interval '5 days' + interval '2 minutes', 'old', 'x', 1, '\\x00') "
                "RETURNING id"
            ).fetchall()
        too_old_id, older_same_hour_id, newer_same_hour_id = (row[0] for row in rows)

        _write_sqlite(self.app_db, rows=1)
        second = uploader.upload(create_snapshot((("app.db", self.app_db),), work_dir=self.root / "work"))

        remaining = {item.id for item in uploader.list_snapshots(50)}
        self.assertNotIn(too_old_id, remaining)
        self.assertNotIn(older_same_hour_id, remaining)
        self.assertIn(newer_same_hour_id, remaining)
        self.assertIn(second.snapshot_id, remaining)
        self.assertGreaterEqual(second.deleted_count, 2)

    def test_service_round_trip_skips_unchanged_and_downloads_restorable_zip(self) -> None:
        app_dir = self.app_db.parent
        settings = Settings(
            app_name="QuanLyHangHoaTest",
            app_data_dir=app_dir,
            db_path=self.app_db,
            log_dir=app_dir / "logs",
            export_dir=app_dir / "exports",
            backup_dir=app_dir / "backups",
            temp_dir=app_dir / "temp",
            log_level="INFO",
            update_manifest_url="https://example.com/version.json",
            update_check_timeout_ms=1000,
            update_download_timeout_ms=1000,
            update_download_retry_count=1,
            update_startup_delay_ms=60_000,
        )
        service = CloudSyncService(
            settings,
            sources=(("app.db", self.app_db), ("attendance.db", app_dir / "attendance.db")),
            uploader_factory=lambda connection_string: SnapshotUploader(connection_string, schema=self.schema),
        )
        service.save_settings(enabled=True, connection_string=DATABASE_URL)

        self.assertEqual(service.sync(force=True).status, "uploaded")
        self.assertEqual(service.sync(force=True).reason, "unchanged")
        _write_sqlite(self.app_db, rows=2)
        uploaded = service.sync(force=True)
        self.assertEqual(uploaded.status, "uploaded")

        listed = service.list_snapshots(20)
        self.assertEqual(listed[0].id, uploaded.snapshot_id)
        output = service.download_snapshot(uploaded.snapshot_id, settings.backup_dir)
        with ZipFile(output) as archive:
            restored = self.root / "restored.db"
            restored.write_bytes(archive.read("app.db"))
        connection = sqlite3.connect(restored)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM items").fetchone()[0], 7)
        finally:
            connection.close()

    def test_wrong_password_fails_without_leaking_it(self) -> None:
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        params = conninfo_to_dict(DATABASE_URL)
        if not params.get("password"):
            self.skipTest("URL has no password (server may use trust auth)")
        params["password"] = "Wrong-Pa55-" + uuid.uuid4().hex[:8]
        bad_url = make_conninfo(**params)
        with self.assertRaises(Exception) as context:
            self._uploader(bad_url).list_snapshots()
        from modules.cloud_sync.service import sanitize_error_message

        self.assertNotIn(params["password"], sanitize_error_message(str(context.exception), bad_url))


if __name__ == "__main__":
    unittest.main()
