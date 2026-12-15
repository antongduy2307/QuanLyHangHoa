from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import logging
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from core.config import Settings
from modules.cloud_sync.config import (
    CloudSyncConfig,
    get_config_path,
    load_config,
    protect_text,
    save_config,
    unprotect_text,
)
from modules.cloud_sync.service import CloudSyncService, describe_status, sanitize_error_message
from modules.cloud_sync.snapshot import MANIFEST_NAME, create_snapshot
from modules.cloud_sync.uploader import (
    CloudSyncError,
    SnapshotInfo,
    SnapshotUploader,
    UploadResult,
    select_snapshots_to_delete,
)


SECRET = "S3cr3t-Pa55word"
CONNECTION_STRING = f"postgresql://shop_owner:{SECRET}@ep-cool-shop-123.ap-southeast-1.aws.neon.tech/shop?sslmode=require"
VN_TZ = timezone(timedelta(hours=7))


def _make_settings(root: Path) -> Settings:
    app_dir = root / "appdata"
    return Settings(
        app_name="QuanLyHangHoaTest",
        app_data_dir=app_dir,
        db_path=app_dir / "app.db",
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


def _write_sqlite(path: Path, rows: int = 3) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, name TEXT)")
        connection.executemany("INSERT INTO items (name) VALUES (?)", [(f"item-{index}",) for index in range(rows)])
        connection.commit()
    finally:
        connection.close()


class _TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cloud-sync-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class SnapshotTestCase(_TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app_db = self.root / "app.db"
        self.attendance_db = self.root / "attendance.db"
        _write_sqlite(self.app_db)
        _write_sqlite(self.attendance_db, rows=1)
        self.sources = (("app.db", self.app_db), ("attendance.db", self.attendance_db))

    def test_zip_contains_both_databases_and_manifest(self) -> None:
        snapshot = create_snapshot(self.sources, app_version="9.9.9")

        with ZipFile(io.BytesIO(snapshot.zip_bytes)) as archive:
            self.assertEqual(set(archive.namelist()), {"app.db", "attendance.db", MANIFEST_NAME})
            manifest = json.loads(archive.read(MANIFEST_NAME).decode("utf-8"))
            app_copy = self.root / "extracted-app.db"
            app_copy.write_bytes(archive.read("app.db"))

        self.assertEqual(manifest["app_version"], "9.9.9")
        self.assertEqual(manifest["content_sha256"], snapshot.content_sha256)
        self.assertEqual([item["name"] for item in manifest["files"]], ["app.db", "attendance.db"])
        for item in manifest["files"]:
            self.assertEqual(len(item["sha256"]), 64)
            self.assertGreater(item["size_bytes"], 0)
        self.assertEqual(manifest["missing_files"], [])
        self.assertTrue(manifest["created_at"])
        connection = sqlite3.connect(app_copy)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM items").fetchone()[0], 3)
        finally:
            connection.close()

    def test_hash_is_stable_when_data_unchanged_and_changes_after_write(self) -> None:
        first = create_snapshot(self.sources, now=datetime(2026, 12, 15, 8, 0, tzinfo=VN_TZ))
        second = create_snapshot(self.sources, now=datetime(2026, 12, 15, 9, 0, tzinfo=VN_TZ))
        self.assertEqual(first.content_sha256, second.content_sha256)

        _write_sqlite(self.app_db, rows=1)
        third = create_snapshot(self.sources)
        self.assertNotEqual(first.content_sha256, third.content_sha256)

    def test_snapshot_is_consistent_while_another_connection_holds_the_database(self) -> None:
        writer = sqlite3.connect(self.app_db)
        try:
            writer.execute("INSERT INTO items (name) VALUES ('uncommitted')")
            snapshot = create_snapshot(self.sources)
        finally:
            writer.rollback()
            writer.close()
        with ZipFile(io.BytesIO(snapshot.zip_bytes)) as archive:
            copy_path = self.root / "copy.db"
            copy_path.write_bytes(archive.read("app.db"))
        connection = sqlite3.connect(copy_path)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM items").fetchone()[0], 3)
        finally:
            connection.close()

    def test_copies_from_read_only_source_into_memory_only(self) -> None:
        real_connect = sqlite3.connect
        targets: list[tuple[str, bool]] = []

        def recording_connect(database, *args, **kwargs):
            targets.append((str(database), bool(kwargs.get("uri"))))
            return real_connect(database, *args, **kwargs)

        before = sorted(path.name for path in self.root.iterdir())
        with patch("modules.cloud_sync.snapshot.sqlite3.connect", side_effect=recording_connect):
            snapshot = create_snapshot(self.sources)

        self.assertEqual(len(snapshot.files), 2)
        for database, uri in targets:
            if database != ":memory:":
                self.assertTrue(uri)
                self.assertTrue(database.startswith("file:///"))
                self.assertTrue(database.endswith("?mode=ro"))
        self.assertEqual([database for database, _uri in targets].count(":memory:"), 2)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), before)

    def test_missing_attendance_db_is_listed_not_fatal(self) -> None:
        self.attendance_db.unlink()
        snapshot = create_snapshot(self.sources)
        self.assertEqual(snapshot.missing_files, ("attendance.db",))
        with ZipFile(io.BytesIO(snapshot.zip_bytes)) as archive:
            self.assertEqual(set(archive.namelist()), {"app.db", MANIFEST_NAME})


class ConfigTestCase(_TempDirTestCase):
    def test_dpapi_round_trip(self) -> None:
        encrypted = protect_text(CONNECTION_STRING)
        self.assertNotIn(SECRET, encrypted)
        self.assertEqual(unprotect_text(encrypted), CONNECTION_STRING)

    def test_saved_file_never_contains_plain_connection_string(self) -> None:
        path = self.root / "cloud_sync.json"
        save_config(path, CloudSyncConfig(enabled=True, connection_string=CONNECTION_STRING, last_uploaded_sha256="abc"))

        raw = path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, raw)
        self.assertNotIn("neon.tech", raw)
        loaded = load_config(path)
        self.assertTrue(loaded.enabled)
        self.assertEqual(loaded.connection_string, CONNECTION_STRING)
        self.assertEqual(loaded.last_uploaded_sha256, "abc")

    def test_undecryptable_connection_string_loads_as_missing(self) -> None:
        path = self.root / "cloud_sync.json"
        path.write_text(json.dumps({"enabled": True, "connection_string_protected": "bm90LWRwYXBp"}), encoding="utf-8")
        loaded = load_config(path)
        self.assertTrue(loaded.enabled)
        self.assertIsNone(loaded.connection_string)

    def test_repr_never_shows_connection_string(self) -> None:
        config = CloudSyncConfig(enabled=True, connection_string=CONNECTION_STRING, connection_string_protected="blob")
        self.assertNotIn(SECRET, repr(config))
        self.assertNotIn("blob", repr(config))

    def test_undecryptable_blob_survives_saving_other_settings(self) -> None:
        settings = _make_settings(self.root)
        path = get_config_path(settings)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"enabled": True, "connection_string_protected": "bm90LWRwYXBp"}), encoding="utf-8")

        CloudSyncService(settings).save_settings(enabled=False, connection_string="")

        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["connection_string_protected"], "bm90LWRwYXBp")
        self.assertIn("Không đọc được chuỗi kết nối", describe_status(load_config(path)))

    def test_config_path_sits_next_to_database(self) -> None:
        settings = _make_settings(self.root)
        self.assertEqual(get_config_path(settings), settings.db_path.parent / "cloud_sync.json")


class RetentionTestCase(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 10, 30, tzinfo=VN_TZ)

    def _delete(self, rows: list[tuple[int, datetime]]) -> list[int]:
        return select_snapshots_to_delete(rows, self.NOW, tz=VN_TZ)

    def test_retention_cases(self) -> None:
        now = self.NOW
        cases = [
            ("single newest row is kept", [(1, now)], []),
            (
                "many per hour keep only the newest of each hour",
                [
                    (1, now.replace(minute=0)),
                    (2, now.replace(minute=15)),
                    (3, now.replace(minute=30)),
                    (4, now.replace(hour=9, minute=5)),
                    (5, now.replace(hour=9, minute=50)),
                ],
                [1, 2, 4],
            ),
            (
                "older than 24h keeps one per day",
                [
                    (10, now - timedelta(days=2, hours=5)),
                    (11, now - timedelta(days=2, hours=3)),
                    (12, now - timedelta(days=2, hours=1)),
                    (13, now),
                ],
                [10, 11],
            ),
            (
                "hourly window crosses midnight",
                [
                    (20, datetime(2026, 12, 14, 23, 10, tzinfo=VN_TZ)),
                    (21, datetime(2026, 12, 14, 23, 40, tzinfo=VN_TZ)),
                    (22, datetime(2026, 12, 15, 0, 20, tzinfo=VN_TZ)),
                    (23, now),
                ],
                [20],
            ),
            (
                "older than 30 days is deleted",
                [
                    (30, now - timedelta(days=45)),
                    (31, now - timedelta(days=30, hours=11)),
                    (32, now - timedelta(days=29)),
                    (33, now),
                ],
                [30, 31],
            ),
            (
                "same timestamp keeps the higher id",
                [(40, now), (41, now)],
                [40],
            ),
        ]
        for name, rows, expected in cases:
            with self.subTest(name):
                self.assertEqual(self._delete(rows), expected)

    def test_day_buckets_use_local_time_not_utc(self) -> None:
        # 2026-12-12 23:30 and 2026-12-13 00:30 in Vietnam are the same UTC day (12th).
        late = datetime(2026, 12, 12, 23, 30, tzinfo=VN_TZ).astimezone(timezone.utc)
        early_next_day = datetime(2026, 12, 13, 0, 30, tzinfo=VN_TZ).astimezone(timezone.utc)
        rows = [(1, late), (2, early_next_day), (3, self.NOW)]
        self.assertEqual(select_snapshots_to_delete(rows, self.NOW, tz=VN_TZ), [])
        self.assertEqual(select_snapshots_to_delete(rows, self.NOW, tz=timezone.utc), [1])

    def test_full_month_of_quarter_hour_snapshots_is_bounded(self) -> None:
        rows = []
        moment = self.NOW - timedelta(days=40)
        snapshot_id = 0
        while moment <= self.NOW:
            snapshot_id += 1
            rows.append((snapshot_id, moment))
            moment += timedelta(minutes=15)
        kept = len(rows) - len(self._delete(rows))
        self.assertLessEqual(kept, 24 + 30)
        self.assertGreaterEqual(kept, 24 + 29)
        self.assertNotIn(snapshot_id, self._delete(rows))


class _FakeServer:
    def __init__(self, *, table_exists: bool = True, ddl_error: Exception | None = None) -> None:
        self.table_exists = table_exists
        self.ddl_error = ddl_error
        self.rows: list[dict[str, object]] = []
        self.statements: list[tuple[str, object]] = []
        self.connect_calls: list[tuple[str, dict[str, object]]] = []
        self.commits = 0
        self.rollbacks = 0
        self.now = datetime(2026, 12, 15, 10, 30, tzinfo=VN_TZ)

    def connect(self, conninfo: str, **kwargs: object) -> "_FakeConnection":
        self.connect_calls.append((conninfo, kwargs))
        return _FakeConnection(self)


class _FakeConnection:
    def __init__(self, server: _FakeServer) -> None:
        self.server = server

    def __enter__(self) -> "_FakeConnection":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is None:
            self.server.commits += 1
        else:
            self.server.rollbacks += 1

    def cursor(self) -> "_FakeCursor":
        return _FakeCursor(self.server)


class _FakeCursor:
    def __init__(self, server: _FakeServer) -> None:
        self.server = server
        self._result: list[tuple[object, ...]] = []

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: object = None) -> None:
        server = self.server
        server.statements.append((sql, params))
        if sql.startswith("SET LOCAL statement_timeout"):
            self._result = []
        elif sql.startswith("SELECT to_regclass"):
            self._result = [(params[0] if server.table_exists else None,)]
        elif sql.startswith("CREATE"):
            if server.ddl_error is not None:
                raise server.ddl_error
            if sql.startswith("CREATE TABLE"):
                server.table_exists = True
        elif sql.startswith("INSERT"):
            app_version, sha, size, content = params
            new_id = len(server.rows) + 100
            server.rows.append(
                {"id": new_id, "created_at": server.now, "app_version": app_version, "sha": sha, "size": size, "content": content}
            )
            self._result = [(new_id, server.now)]
        elif sql.startswith("SELECT id, created_at FROM"):
            self._result = [(row["id"], row["created_at"]) for row in server.rows]
        elif sql.startswith("SELECT id, created_at, app_version"):
            ordered = sorted(server.rows, key=lambda row: (row["created_at"], row["id"]), reverse=True)
            self._result = [(r["id"], r["created_at"], r["app_version"], r["sha"], r["size"]) for r in ordered[: params[0]]]
        elif sql.startswith("SELECT content"):
            self._result = [(row["content"],) for row in server.rows if row["id"] == params[0]]
        elif sql.startswith("DELETE"):
            ids = set(params[0])
            server.rows = [row for row in server.rows if row["id"] not in ids]
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchone(self) -> tuple[object, ...] | None:
        return self._result[0] if self._result else None

    def fetchall(self) -> list[tuple[object, ...]]:
        return list(self._result)


class _PrivilegeError(Exception):
    sqlstate = "42501"


class UploaderTestCase(_TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        app_db = self.root / "app.db"
        _write_sqlite(app_db)
        self.snapshot = create_snapshot((("app.db", app_db),), app_version="0.8.11")

    def test_existing_table_insert_then_retention_in_one_transaction_without_ddl(self) -> None:
        server = _FakeServer(table_exists=True)
        old = server.now - timedelta(days=40)
        server.rows.append({"id": 1, "created_at": old, "app_version": "0.8.10", "sha": "x", "size": 1, "content": b"old"})
        uploader = SnapshotUploader(CONNECTION_STRING, connect=server.connect)

        result = uploader.upload(self.snapshot)

        sql_kinds = [sql.split(" ")[0] for sql, _params in server.statements]
        self.assertEqual(sql_kinds, ["SET", "SELECT", "INSERT", "SELECT", "DELETE"])
        self.assertEqual(server.statements[0][0], "SET LOCAL statement_timeout = '60s'")
        self.assertFalse(any(sql.startswith("CREATE") for sql, _params in server.statements))
        insert_sql, insert_params = server.statements[2]
        self.assertIn("INSERT INTO desktop_sync.snapshots", insert_sql)
        self.assertEqual(insert_params, ("0.8.11", self.snapshot.content_sha256, self.snapshot.size_bytes, self.snapshot.zip_bytes))
        self.assertEqual(server.statements[4][1], ([1],))
        self.assertEqual(server.commits, 1)
        self.assertIsInstance(result, UploadResult)
        self.assertEqual(result.deleted_count, 1)
        self.assertEqual([row["id"] for row in server.rows], [result.snapshot_id])

    def test_missing_table_is_created_with_plan_columns(self) -> None:
        server = _FakeServer(table_exists=False)
        SnapshotUploader(CONNECTION_STRING, schema="cloud_sync_tmp", connect=server.connect).upload(self.snapshot)

        ddl = [sql for sql, _params in server.statements if sql.startswith("CREATE")]
        self.assertEqual(ddl[0], "CREATE SCHEMA IF NOT EXISTS cloud_sync_tmp")
        self.assertIn("CREATE TABLE IF NOT EXISTS cloud_sync_tmp.snapshots", ddl[1])
        for column in (
            "id bigserial PRIMARY KEY",
            "created_at timestamptz NOT NULL DEFAULT now()",
            "app_version text NOT NULL",
            "content_sha256 text NOT NULL",
            "size_bytes integer NOT NULL",
            "content bytea NOT NULL",
        ):
            self.assertIn(column, ddl[1])
        self.assertEqual(server.statements[1][1], ("cloud_sync_tmp.snapshots",))

    def test_missing_table_without_create_privilege_gives_clear_message(self) -> None:
        server = _FakeServer(table_exists=False, ddl_error=_PrivilegeError("permission denied for database shop"))
        uploader = SnapshotUploader(CONNECTION_STRING, connect=server.connect)

        with self.assertRaises(CloudSyncError) as context:
            uploader.upload(self.snapshot)
        self.assertEqual(str(context.exception), "Chưa có bảng đồng bộ trên máy chủ, liên hệ người cài đặt.")
        self.assertEqual(server.rollbacks, 1)
        self.assertEqual(server.rows, [])

    def test_connect_options_fill_in_only_what_the_url_omits(self) -> None:
        base = {"connect_timeout": 10, "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10}
        plain_url = "postgresql://u:p@db.example.com/shop"
        cases = [
            (plain_url, {**base, "sslmode": "require", "channel_binding": "require"}),
            (f"{plain_url}?sslmode=verify-full", {**base, "channel_binding": "require"}),
            (f"{plain_url}?sslmode=require&channel_binding=disable", base),
            (f"{plain_url}?sslmode=disable", base),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                server = _FakeServer()
                SnapshotUploader(url, connect=server.connect).list_snapshots()
                self.assertEqual(server.connect_calls[0][1], expected)

    def test_every_transaction_starts_with_statement_timeout(self) -> None:
        server = _FakeServer()
        uploader = SnapshotUploader(CONNECTION_STRING, connect=server.connect)
        result = uploader.upload(self.snapshot)
        statements_per_call = [len(server.statements)]
        uploader.list_snapshots()
        statements_per_call.append(len(server.statements))
        uploader.download(result.snapshot_id)
        starts = [0, *statements_per_call]
        for index in starts:
            self.assertEqual(server.statements[index][0], "SET LOCAL statement_timeout = '60s'")

    def test_list_and_download(self) -> None:
        server = _FakeServer()
        uploader = SnapshotUploader(CONNECTION_STRING, connect=server.connect)
        result = uploader.upload(self.snapshot)

        snapshots = uploader.list_snapshots(20)
        self.assertEqual(len(snapshots), 1)
        self.assertIsInstance(snapshots[0], SnapshotInfo)
        self.assertEqual(snapshots[0].content_sha256, self.snapshot.content_sha256)
        self.assertEqual(uploader.download(result.snapshot_id), self.snapshot.zip_bytes)
        with self.assertRaises(CloudSyncError):
            uploader.download(9999)

    def test_list_returns_empty_when_table_missing(self) -> None:
        server = _FakeServer(table_exists=False)
        self.assertEqual(SnapshotUploader(CONNECTION_STRING, connect=server.connect).list_snapshots(), [])
        self.assertFalse(any(sql.startswith("CREATE") for sql, _params in server.statements))

    def test_invalid_schema_name_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            SnapshotUploader(CONNECTION_STRING, schema="x; DROP TABLE y")


class _FakeUploader:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.uploads: list[object] = []
        self.connection_strings: list[str] = []

    def factory(self, connection_string: str) -> "_FakeUploader":
        self.connection_strings.append(connection_string)
        return self

    def upload(self, snapshot: object) -> UploadResult:
        if self.error is not None:
            raise self.error
        self.uploads.append(snapshot)
        return UploadResult(snapshot_id=len(self.uploads), created_at=datetime.now(VN_TZ), deleted_count=0)

    def list_snapshots(self, limit: int = 20) -> list[SnapshotInfo]:
        if self.error is not None:
            raise self.error
        return []

    def download(self, snapshot_id: int) -> bytes:
        if self.error is not None:
            raise self.error
        return self.uploads[snapshot_id - 1].zip_bytes  # type: ignore[attr-defined]


class ServiceTestCase(_TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.settings = _make_settings(self.root)
        self.app_db = self.settings.db_path
        _write_sqlite(self.app_db)
        self.now = datetime(2026, 12, 15, 10, 0, tzinfo=VN_TZ)
        self.uploader = _FakeUploader()
        self.service = self._service(self.uploader)

    def _service(self, uploader: _FakeUploader) -> CloudSyncService:
        return CloudSyncService(
            self.settings,
            sources=(("app.db", self.app_db), ("attendance.db", self.settings.app_data_dir / "attendance.db")),
            uploader_factory=uploader.factory,
            clock=lambda: self.now,
        )

    def _enable(self) -> None:
        self.service.save_settings(enabled=True, connection_string=CONNECTION_STRING)

    def test_skips_when_disabled_or_not_configured(self) -> None:
        result = self.service.sync(force=True)
        self.assertEqual((result.status, result.reason), ("skipped", "disabled"))

        self.service.save_settings(enabled=True, connection_string="")
        result = self.service.sync(force=True)
        self.assertEqual((result.status, result.reason), ("skipped", "not_configured"))
        self.assertEqual(self.uploader.uploads, [])

    def test_first_sync_uploads_and_records_hash(self) -> None:
        self._enable()
        result = self.service.sync()

        self.assertEqual(result.status, "uploaded")
        self.assertEqual(len(self.uploader.uploads), 1)
        self.assertEqual(self.uploader.connection_strings, [CONNECTION_STRING])
        config = self.service.get_config()
        self.assertEqual(config.last_uploaded_sha256, result.content_sha256)
        self.assertEqual(config.last_success_at, self.now.isoformat(timespec="seconds"))
        self.assertIsNone(config.last_error)
        self.assertEqual(describe_status(config), "Lần cuối: 15/12/2026 10:00 — thành công")

    def test_skips_unchanged_hash_even_when_forced(self) -> None:
        self._enable()
        self.service.sync()
        self.now += timedelta(hours=1)

        result = self.service.sync(force=True)
        self.assertEqual((result.status, result.reason), ("skipped", "unchanged"))
        self.assertEqual(len(self.uploader.uploads), 1)

    def test_manual_sync_uploads_even_when_unchanged(self) -> None:
        self._enable()
        self.service.sync()

        result = self.service.sync(force=True, allow_unchanged=True)
        self.assertEqual(result.status, "uploaded")
        self.assertEqual(len(self.uploader.uploads), 2)

    def test_late_result_of_an_older_run_does_not_overwrite_newer_status(self) -> None:
        self._enable()
        release_first = threading.Event()
        first_uploading = threading.Event()
        uploader = self.uploader
        original_upload = uploader.upload
        calls = {"count": 0}

        def upload(snapshot):
            calls["count"] += 1
            if calls["count"] == 1:
                first_uploading.set()
                release_first.wait(5)
            return original_upload(snapshot)

        uploader.upload = upload  # type: ignore[method-assign]
        first_result: list[object] = []
        old_run = threading.Thread(target=lambda: first_result.append(self.service.sync(force=True)))
        old_run.start()
        self.assertTrue(first_uploading.wait(5))

        _write_sqlite(self.app_db, rows=1)
        newer = self.service.sync(force=True)
        self.assertEqual(newer.status, "uploaded")
        release_first.set()
        old_run.join(5)

        self.assertEqual(first_result[0].status, "uploaded")  # type: ignore[attr-defined]
        self.assertEqual(self.service.get_config().last_uploaded_sha256, newer.content_sha256)

    def test_corrupt_download_always_raises_cloud_sync_error(self) -> None:
        good = io.BytesIO()
        with ZipFile(good, "w", ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", "{}")
            archive.writestr("app.db", bytes(range(256)) * 4000)
        corrupt_stream = bytearray(good.getvalue())
        offset = corrupt_stream.find(b"app.db") + len(b"app.db") + 50
        for index in range(offset, offset + 40):
            corrupt_stream[index] ^= 0xFF
        no_manifest = io.BytesIO()
        with ZipFile(no_manifest, "w") as archive:
            archive.writestr("app.db", b"x")
        cases = {
            "garbage": b"not a zip",
            "truncated": good.getvalue()[:200],
            "no manifest": no_manifest.getvalue(),
            "corrupt deflate stream": bytes(corrupt_stream),
        }
        self._enable()
        for name, payload in cases.items():
            with self.subTest(name):
                self.uploader.download = lambda _snapshot_id, data=payload: data  # type: ignore[method-assign]
                with self.assertRaises(CloudSyncError):
                    self.service.download_snapshot(1, self.settings.backup_dir)
        self.assertFalse(self.settings.backup_dir.exists())

    def test_skips_within_15_minutes_unless_forced(self) -> None:
        self._enable()
        self.service.sync()
        _write_sqlite(self.app_db, rows=1)

        self.now += timedelta(minutes=5)
        result = self.service.sync()
        self.assertEqual((result.status, result.reason), ("skipped", "too_soon"))
        self.assertEqual(len(self.uploader.uploads), 1)

        result = self.service.sync(force=True)
        self.assertEqual(result.status, "uploaded")
        self.assertEqual(len(self.uploader.uploads), 2)

    def test_runs_again_after_15_minutes_when_data_changed(self) -> None:
        self._enable()
        self.service.sync()
        _write_sqlite(self.app_db, rows=1)

        self.now += timedelta(minutes=15)
        self.assertEqual(self.service.sync().status, "uploaded")

    def test_network_error_is_caught_and_password_never_stored_or_logged(self) -> None:
        error = RuntimeError(
            f'connection to server failed for "{CONNECTION_STRING}": FATAL password authentication failed '
            f"(password={SECRET})"
        )
        uploader = _FakeUploader(error=error)
        service = self._service(uploader)
        service.save_settings(enabled=True, connection_string=CONNECTION_STRING)

        with self.assertLogs("modules.cloud_sync.service", level=logging.WARNING) as logs:
            result = service.sync()

        self.assertEqual(result.status, "failed")
        self.assertIn("password authentication failed", result.message)
        config = service.get_config()
        raw_config = get_config_path(self.settings).read_text(encoding="utf-8")
        for text in (result.message, config.last_error or "", raw_config, "\n".join(logs.output)):
            self.assertNotIn(SECRET, text)
            self.assertNotIn(CONNECTION_STRING, text)
        self.assertIsNone(config.last_uploaded_sha256)
        self.assertTrue(describe_status(config).startswith("Lần cuối: 15/12/2026 10:00 — lỗi: "))

    def test_real_psycopg_connection_failure_is_caught_without_password(self) -> None:
        url = f"postgresql://shop_owner:{SECRET}@127.0.0.1:1/shop"
        service = CloudSyncService(
            self.settings,
            sources=(("app.db", self.app_db),),
            clock=lambda: self.now,
        )
        service.save_settings(enabled=True, connection_string=url)

        result = service.sync()

        self.assertEqual(result.status, "failed")
        self.assertTrue(result.message.startswith("Không đồng bộ được: "))
        self.assertNotIn(SECRET, result.message)
        self.assertNotIn(SECRET, service.get_config().last_error or "")

    def test_changing_connection_string_resets_upload_state(self) -> None:
        self._enable()
        self.service.sync()

        config = self.service.save_settings(enabled=True, connection_string="postgresql://other:pw@other.example.com/db")
        self.assertIsNone(config.last_uploaded_sha256)
        self.assertIsNone(config.last_success_at)
        self.assertEqual(self.service.sync().status, "uploaded")

    def test_blank_connection_string_keeps_stored_value(self) -> None:
        self._enable()
        config = self.service.save_settings(enabled=False, connection_string="  ")
        self.assertFalse(config.enabled)
        self.assertEqual(config.connection_string, CONNECTION_STRING)

    def test_invalid_connection_string_is_rejected_on_save(self) -> None:
        with self.assertRaises(ValueError):
            self.service.save_settings(enabled=True, connection_string="not a connection string")
        self.assertFalse(get_config_path(self.settings).exists())

    def test_missing_app_db_fails_without_upload(self) -> None:
        self._enable()
        self.app_db.unlink()
        result = self.service.sync()
        self.assertEqual((result.status, result.reason), ("failed", "missing_db"))
        self.assertEqual(self.uploader.uploads, [])

    def test_download_writes_valid_zip_into_destination(self) -> None:
        self._enable()
        self.service.sync()

        output = self.service.download_snapshot(1, self.settings.backup_dir)
        self.assertEqual(output.parent, self.settings.backup_dir)
        with ZipFile(output) as archive:
            self.assertIn("app.db", archive.namelist())

    def test_list_snapshots_error_is_sanitized(self) -> None:
        service = self._service(_FakeUploader(error=RuntimeError(f"boom {CONNECTION_STRING}")))
        service.save_settings(enabled=True, connection_string=CONNECTION_STRING)
        with self.assertRaises(CloudSyncError) as context:
            service.list_snapshots()
        self.assertNotIn(SECRET, str(context.exception))
        self.assertIsNone(context.exception.__cause__)


class SanitizeTestCase(unittest.TestCase):
    def test_masks_url_keyword_and_encoded_passwords(self) -> None:
        encoded = "postgresql://u:p%40ss%2Fword@h.example.com/db"
        cases = [
            (f"failed: {CONNECTION_STRING}", CONNECTION_STRING),
            (f"user=a password={SECRET} host=h", None),
            ("could not connect postgresql://x:hunter2@h/db", None),
            (f"auth for p@ss/word failed in {encoded}", encoded),
        ]
        for message, connection_string in cases:
            with self.subTest(message=message):
                cleaned = sanitize_error_message(message, connection_string)
                for secret in (SECRET, "hunter2", "p@ss/word", "p%40ss%2Fword"):
                    self.assertNotIn(secret, cleaned)


if __name__ == "__main__":
    unittest.main()
