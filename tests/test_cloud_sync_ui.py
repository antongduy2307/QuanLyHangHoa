from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication, QPushButton, QWidget

from core.config import Settings
from modules.cloud_sync.config import CloudSyncConfig
from modules.cloud_sync.service import SyncResult
from modules.cloud_sync.uploader import CloudSyncError, SnapshotInfo
from modules.cloud_sync.worker import CloudSyncRunner
from modules.settings.ui.page import CloudSyncPanel, GeneralSettingsTab
from shell import app_window as app_window_module
from shell.app_window import AppWindow


VN_TZ = timezone(timedelta(hours=7))


class _FakeService:
    def __init__(self, root: Path) -> None:
        self.backup_dir = root / "backups"
        self.data_dir = root
        self.config = CloudSyncConfig()
        self.saved: list[dict[str, object]] = []
        self.snapshots: list[SnapshotInfo] = []
        self.downloads: list[tuple[int, Path]] = []
        self.list_error: Exception | None = None

    def get_config(self) -> CloudSyncConfig:
        return self.config

    def save_settings(self, *, enabled: bool, connection_string: str | None = None) -> CloudSyncConfig:
        self.saved.append({"enabled": enabled, "connection_string": connection_string})
        self.config = CloudSyncConfig(
            enabled=enabled,
            connection_string=connection_string or self.config.connection_string,
        )
        return self.config

    def list_snapshots(self, limit: int = 20) -> list[SnapshotInfo]:
        if self.list_error is not None:
            raise self.list_error
        return self.snapshots[:limit]

    def download_snapshot(self, snapshot_id: int, dest_dir: Path) -> Path:
        self.downloads.append((snapshot_id, dest_dir))
        return dest_dir / f"cloud-backup-{snapshot_id}.zip"


class _FakeRunner(QObject):
    sync_started = pyqtSignal()
    sync_finished = pyqtSignal(object)
    sync_hung = pyqtSignal()
    snapshots_listed = pyqtSignal(object, object)
    snapshot_downloaded = pyqtSignal(object, object)

    def __init__(self, service: _FakeService) -> None:
        super().__init__()
        self.service = service
        self.requests: list[bool] = []
        self.request_kwargs: list[dict[str, bool]] = []
        self.waits: list[float] = []
        self.running = False
        self.finish_on_wait = True
        self.list_requests: list[int] = []
        self.download_requests: list[tuple[int, Path]] = []
        self.shutdown_calls = 0

    def is_running(self) -> bool:
        return self.running

    def is_hung(self) -> bool:
        return False

    def is_task_running(self) -> bool:
        return False

    def request_sync(self, *, force: bool = False, allow_unchanged: bool = False) -> bool:
        self.requests.append(force)
        self.request_kwargs.append({"force": force, "allow_unchanged": allow_unchanged})
        self.running = True
        return True

    def wait(self, timeout_seconds: float) -> bool:
        self.waits.append(timeout_seconds)
        if self.finish_on_wait:
            self.running = False
        return not self.running

    def request_snapshot_list(self, limit: int = 20) -> bool:
        self.list_requests.append(limit)
        return True

    def request_snapshot_download(self, snapshot_id: int, dest_dir: Path) -> bool:
        self.download_requests.append((snapshot_id, dest_dir))
        return True

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class _QtTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="cloud-sync-ui-"))

    def tearDown(self) -> None:
        QApplication.closeAllWindows()
        QApplication.processEvents()
        shutil.rmtree(self.root, ignore_errors=True)


class CloudSyncPanelTestCase(_QtTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.service = _FakeService(self.root)
        self.runner = _FakeRunner(self.service)
        self.panel = CloudSyncPanel()

    def test_controls_disabled_until_attached(self) -> None:
        self.assertFalse(self.panel.sync_now_button.isEnabled())
        self.panel.attach(self.runner)
        self.assertTrue(self.panel.sync_now_button.isEnabled())
        self.assertEqual(self.panel.status_label.text(), "Chưa nhập chuỗi kết nối.")

    def test_save_button_calls_service_and_clears_secret_field(self) -> None:
        self.panel.attach(self.runner)
        self.panel.connection_input.setText("postgresql://u:secret@h/db")
        self.panel.enabled_checkbox.setChecked(True)

        self.panel.save_button.click()

        self.assertEqual(self.service.saved, [{"enabled": True, "connection_string": "postgresql://u:secret@h/db"}])
        self.assertEqual(self.panel.connection_input.text(), "")
        self.assertIn("Đã lưu", self.panel.connection_input.placeholderText())
        self.assertIn("Đã lưu cài đặt đồng bộ.", self.panel.status_label.text())

    def test_save_shows_validation_error(self) -> None:
        self.panel.attach(self.runner)
        self.service.save_settings = lambda **_kwargs: (_ for _ in ()).throw(ValueError("Chuỗi kết nối không hợp lệ."))  # type: ignore[method-assign]
        with patch("shared.widgets.message_box.MessageBox.warning") as warning:
            self.panel.save_button.click()
        warning.assert_called_once()
        self.assertIn("không hợp lệ", warning.call_args.args[2])

    def test_sync_now_requests_forced_sync_and_status_follows_signals(self) -> None:
        self.service.config = CloudSyncConfig(
            enabled=True,
            connection_string="postgresql://u:p@h/db",
            last_success_at="2026-12-15T10:05:00+07:00",
        )
        self.panel.attach(self.runner)

        self.panel.sync_now_button.click()
        self.assertEqual(self.runner.request_kwargs, [{"force": True, "allow_unchanged": True}])

        self.runner.sync_started.emit()
        self.assertEqual(self.panel.status_label.text(), "Đang đồng bộ…")
        self.assertFalse(self.panel.sync_now_button.isEnabled())

        self.runner.sync_finished.emit(SyncResult(status="skipped", reason="unchanged", message="Dữ liệu chưa thay đổi."))
        self.assertTrue(self.panel.sync_now_button.isEnabled())
        self.assertEqual(
            self.panel.status_label.text(),
            "Lần cuối: 15/12/2026 10:05 — thành công\nDữ liệu chưa thay đổi.",
        )

    def test_download_runs_in_background_with_busy_button_and_opens_folder(self) -> None:
        self.service.config = CloudSyncConfig(enabled=True, connection_string="postgresql://u:p@h/db")
        snapshots = [
            SnapshotInfo(7, datetime(2026, 12, 15, 10, 0, tzinfo=VN_TZ), "0.8.11", "a" * 64, 1_048_576),
            SnapshotInfo(5, datetime(2026, 12, 14, 18, 0, tzinfo=VN_TZ), "0.8.11", "b" * 64, 900_000),
        ]
        self.panel.attach(self.runner)

        self.panel.download_button.click()
        self.assertEqual(self.runner.list_requests, [20])
        self.assertFalse(self.panel.download_button.isEnabled())

        def choose_second(_parent, _title, _label, items, _current, _editable):
            return items[1], True

        with patch("modules.settings.ui.page.QInputDialog.getItem", side_effect=choose_second) as get_item:
            self.runner.snapshots_listed.emit(snapshots, None)
        self.assertEqual(len(get_item.call_args.args[3]), 2)
        self.assertEqual(self.runner.download_requests, [(5, self.service.backup_dir)])
        self.assertFalse(self.panel.download_button.isEnabled())

        output = self.service.backup_dir / "cloud-backup-5.zip"
        with (
            patch("shared.widgets.message_box.MessageBox.info") as info,
            patch("modules.settings.ui.page.os.startfile", create=True) as startfile,
        ):
            self.runner.snapshot_downloaded.emit(output, None)
        info.assert_called_once()
        startfile.assert_called_once_with(self.service.backup_dir)
        self.assertTrue(self.panel.download_button.isEnabled())
        self.assertEqual(self.panel.download_button.text(), "Tải bản sao lưu về…")

    def test_download_errors_are_shown_not_raised(self) -> None:
        self.panel.attach(self.runner)
        with patch("shared.widgets.message_box.MessageBox.warning") as warning:
            self.runner.snapshots_listed.emit(None, "Không đồng bộ được: timeout")
            self.runner.snapshot_downloaded.emit(None, "Bản sao lưu tải về bị hỏng.")
        self.assertEqual(warning.call_count, 2)
        self.assertEqual(self.runner.download_requests, [])
        self.assertTrue(self.panel.download_button.isEnabled())

    def test_hung_sync_is_shown_and_sync_now_reenabled(self) -> None:
        self.panel.attach(self.runner)
        self.runner.sync_started.emit()
        self.runner.sync_hung.emit()
        self.assertTrue(self.panel.status_label.text().startswith("Đồng bộ đang treo…"))
        self.assertTrue(self.panel.sync_now_button.isEnabled())

    def test_general_settings_tab_contains_cloud_sync_section(self) -> None:
        settings_service = SimpleNamespace(
            get_preferences=lambda: SimpleNamespace(
                app_name="Test", log_dir="", export_dir="", backup_dir="", ui_scale_preset="large"
            )
        )
        tab = GeneralSettingsTab(settings_service, diagnostic_service=object())  # type: ignore[arg-type]
        button_texts = {button.text() for button in tab.findChildren(QPushButton)}
        self.assertTrue({"Sao lưu dữ liệu", "Lưu", "Đồng bộ ngay", "Tải bản sao lưu về…"}.issubset(button_texts))
        self.assertEqual(tab.cloud_sync_panel.title(), "Đồng bộ lên mạng")


class _BlockingService:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls: list[bool] = []
        self.list_result: object = []
        self.download_error: Exception | None = None

    def sync(self, force: bool = False, *, allow_unchanged: bool = False) -> SyncResult:
        self.calls.append(force)
        call_number = len(self.calls)
        self.release.wait(5)
        return SyncResult(status="uploaded", message="ok", snapshot_id=call_number)

    def list_snapshots(self, limit: int = 20) -> object:
        return self.list_result

    def download_snapshot(self, snapshot_id: int, dest_dir: Path) -> Path:
        if self.download_error is not None:
            raise self.download_error
        return dest_dir / f"cloud-backup-{snapshot_id}.zip"


def _process_events_until(condition, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class CloudSyncRunnerTestCase(_QtTestCase):
    def test_hung_sync_is_reported_and_next_request_starts_fresh_attempt(self) -> None:
        service = _BlockingService()
        runner = CloudSyncRunner(service, hung_after_seconds=0.05)  # type: ignore[arg-type]
        hung: list[bool] = []
        results: list[SyncResult] = []
        runner.sync_hung.connect(lambda: hung.append(True))
        runner.sync_finished.connect(results.append)

        self.assertTrue(runner.request_sync())
        self.assertTrue(_process_events_until(lambda: bool(hung)))
        self.assertTrue(runner.is_hung())
        self.assertFalse(runner.is_running())

        self.assertTrue(runner.request_sync(force=True))
        service.release.set()
        self.assertTrue(runner.wait(5))
        self.assertTrue(_process_events_until(lambda: bool(results)))
        time.sleep(0.05)
        QApplication.processEvents()

        self.assertEqual(service.calls, [False, True])
        # Only the fresh attempt reports back; the abandoned first run is ignored.
        self.assertEqual([result.snapshot_id for result in results], [2])

    def test_shutdown_drops_results_of_abandoned_threads(self) -> None:
        service = _BlockingService()
        runner = CloudSyncRunner(service)  # type: ignore[arg-type]
        results: list[SyncResult] = []
        runner.sync_finished.connect(results.append)

        self.assertTrue(runner.request_sync())
        runner.shutdown()
        service.release.set()
        self.assertTrue(runner.wait(5))
        time.sleep(0.05)
        QApplication.processEvents()

        self.assertEqual(results, [])
        self.assertFalse(runner.request_sync())

    def test_a_request_made_from_the_result_slot_is_not_refused_as_busy(self) -> None:
        # The worker thread can still be alive for a moment after it emits its
        # result. Picking a snapshot from the listed result and downloading it right
        # away must not be refused because of that.
        service = _BlockingService()
        runner = CloudSyncRunner(service)  # type: ignore[arg-type]
        lingering = threading.Event()
        still_alive = threading.Thread(target=lingering.wait, daemon=True)
        still_alive.start()
        runner._task_thread = still_alive
        accepted: list[bool] = []
        runner.snapshots_listed.connect(
            lambda _value, _error: accepted.append(runner.request_snapshot_download(3, self.root))
        )

        try:
            runner._handle_task_result("list", ["snapshot"], None)
        finally:
            lingering.set()

        self.assertEqual(accepted, [True])

    def test_list_and_download_run_in_background_and_report_errors(self) -> None:
        service = _BlockingService()
        service.list_result = ["snapshot"]
        service.download_error = CloudSyncError("Bản sao lưu tải về bị hỏng.")
        runner = CloudSyncRunner(service)  # type: ignore[arg-type]
        listed: list[tuple[object, object, bool]] = []
        downloaded: list[tuple[object, object]] = []
        runner.snapshots_listed.connect(
            lambda value, error: listed.append((value, error, threading.current_thread() is threading.main_thread()))
        )
        runner.snapshot_downloaded.connect(lambda value, error: downloaded.append((value, error)))

        self.assertTrue(runner.request_snapshot_list(20))
        self.assertTrue(_process_events_until(lambda: bool(listed)))
        self.assertEqual(listed, [(["snapshot"], None, True)])

        self.assertTrue(runner.request_snapshot_download(3, self.root))
        self.assertTrue(_process_events_until(lambda: bool(downloaded)))
        self.assertEqual(downloaded, [(None, "Bản sao lưu tải về bị hỏng.")])

    def test_runs_in_background_one_at_a_time_and_reports_on_ui_thread(self) -> None:
        service = _BlockingService()
        runner = CloudSyncRunner(service)  # type: ignore[arg-type]
        results: list[tuple[SyncResult, bool]] = []
        runner.sync_finished.connect(
            lambda result: results.append((result, threading.current_thread() is threading.main_thread()))
        )

        self.assertTrue(runner.request_sync(force=True))
        self.assertTrue(runner.is_running())
        self.assertFalse(runner.request_sync())
        self.assertFalse(runner.wait(0.05))

        service.release.set()
        self.assertTrue(runner.wait(5))
        QApplication.processEvents()

        self.assertEqual(service.calls, [True])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0].snapshot_id, 1)
        self.assertTrue(results[0][1])


class _FakeSettingsPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.attached: list[object] = []

    def attach_cloud_sync(self, runner: object) -> None:
        self.attached.append(runner)


class _SignalStub:
    def connect(self, _callback) -> None:
        return


class _FakeHistoryPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.history_changed = _SignalStub()

    def reload_all_views(self) -> None:
        return


class AppWindowCloudSyncTestCase(_QtTestCase):
    def _build_window(self) -> tuple[AppWindow, _FakeSettingsPage]:
        app_dir = self.root / "appdata"
        settings = Settings(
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
        settings_page = _FakeSettingsPage()
        modules = (
            SimpleNamespace(key="inventory", label="Hàng hóa", page_factory=QWidget),
            SimpleNamespace(key="settings", label="Cài đặt", page_factory=lambda: settings_page),
        )
        with patch("shell.app_window.HistoryPage", _FakeHistoryPage):
            window = AppWindow("Test", modules, settings)
        return window, settings_page

    def test_settings_page_gets_runner_and_timer_runs_every_15_minutes(self) -> None:
        window, settings_page = self._build_window()
        try:
            self.assertEqual(settings_page.attached, [window._cloud_sync_runner])
            self.assertTrue(window._cloud_sync_timer.isActive())
            self.assertEqual(window._cloud_sync_timer.interval(), 15 * 60 * 1000)

            fake_runner = _FakeRunner(_FakeService(self.root))
            window._cloud_sync_runner = fake_runner  # type: ignore[assignment]
            window._cloud_sync_timer.timeout.emit()
            self.assertEqual(fake_runner.requests, [False])
        finally:
            window._cloud_sync_runner = _FakeRunner(_FakeService(self.root))  # type: ignore[assignment]
            window.close()

    def test_close_runs_forced_sync_once_and_waits_at_most_10_seconds(self) -> None:
        window, _settings_page = self._build_window()
        fake_runner = _FakeRunner(_FakeService(self.root))
        window._cloud_sync_runner = fake_runner  # type: ignore[assignment]

        window.close()
        window.close()

        self.assertEqual(fake_runner.requests, [True])
        self.assertEqual(len(fake_runner.waits), 1)
        self.assertEqual(app_window_module.CLOUD_SYNC_CLOSE_WAIT_SECONDS, 10.0)
        self.assertTrue(9.0 < fake_runner.waits[0] <= 10.0)
        self.assertEqual(fake_runner.shutdown_calls, 1)
        self.assertFalse(window._cloud_sync_timer.isActive())

    def test_close_after_running_sync_ends_early_runs_one_more_forced_sync_in_budget(self) -> None:
        window, _settings_page = self._build_window()
        fake_runner = _FakeRunner(_FakeService(self.root))
        fake_runner.running = True
        window._cloud_sync_runner = fake_runner  # type: ignore[assignment]

        window.close()

        self.assertEqual(fake_runner.requests, [True])
        self.assertEqual(len(fake_runner.waits), 2)
        self.assertLessEqual(fake_runner.waits[1], fake_runner.waits[0])
        self.assertLessEqual(fake_runner.waits[0], 10.0)
        self.assertEqual(fake_runner.shutdown_calls, 1)

    def test_close_while_sync_still_running_after_budget_only_waits(self) -> None:
        window, _settings_page = self._build_window()
        fake_runner = _FakeRunner(_FakeService(self.root))
        fake_runner.running = True
        fake_runner.finish_on_wait = False
        window._cloud_sync_runner = fake_runner  # type: ignore[assignment]

        window.close()

        self.assertEqual(fake_runner.requests, [])
        self.assertEqual(len(fake_runner.waits), 1)
        self.assertEqual(fake_runner.shutdown_calls, 1)

    def test_close_with_real_runner_and_sync_disabled_finishes(self) -> None:
        window, _settings_page = self._build_window()
        window.close()
        self.assertFalse(window._cloud_sync_runner.is_running())


if __name__ == "__main__":
    unittest.main()
