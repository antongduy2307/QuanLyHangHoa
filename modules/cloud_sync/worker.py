from __future__ import annotations

from collections.abc import Callable
import itertools
from pathlib import Path
import threading
import time

from PyQt6.QtCore import QObject, QTimer, pyqtSignal, pyqtSlot

from core.logging import get_logger
from modules.cloud_sync.service import CloudSyncService, SyncResult
from modules.cloud_sync.uploader import CloudSyncError


LOGGER = get_logger(__name__)
HUNG_AFTER_SECONDS = 300.0


class CloudSyncRunner(QObject):
    """Runs cloud sync work off the UI thread.

    One sync at a time; a sync still running after ``hung_after_seconds`` counts as
    hung: ``sync_hung`` is emitted and the next request starts a fresh attempt. The
    abandoned thread's late result is ignored here (run token) and in the service
    (run id). Listing and downloading snapshots run on their own thread, one at a time.

    Daemon ``threading.Thread`` is used instead of ``QThread`` on purpose: on app close
    we wait a few seconds and then quit anyway. A still-running daemon thread dies with
    the process (Postgres rolls the open transaction back), whereas destroying a
    running ``QThread`` aborts the process.
    """

    sync_started = pyqtSignal()
    sync_finished = pyqtSignal(object)
    sync_hung = pyqtSignal()
    # (list[SnapshotInfo] | None, error message | None)
    snapshots_listed = pyqtSignal(object, object)
    # (Path | None, error message | None)
    snapshot_downloaded = pyqtSignal(object, object)
    _sync_result_ready = pyqtSignal(int, object)
    _task_result_ready = pyqtSignal(str, object, object)

    def __init__(
        self,
        service: CloudSyncService,
        parent: QObject | None = None,
        *,
        hung_after_seconds: float = HUNG_AFTER_SECONDS,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._hung_after_seconds = hung_after_seconds
        self._tokens = itertools.count(1)
        self._sync_token = 0
        self._sync_thread: threading.Thread | None = None
        self._sync_started_at = 0.0
        self._task_thread: threading.Thread | None = None
        self._closing = False
        self._hung_timer = QTimer(self)
        self._hung_timer.setSingleShot(True)
        self._hung_timer.timeout.connect(self._handle_hung_timeout)
        self._sync_result_ready.connect(self._handle_sync_result)
        self._task_result_ready.connect(self._handle_task_result)

    @property
    def service(self) -> CloudSyncService:
        return self._service

    def is_running(self) -> bool:
        """True while a sync runs and has not yet been declared hung."""
        return self._sync_alive() and not self.is_hung()

    def is_hung(self) -> bool:
        return self._sync_alive() and time.monotonic() - self._sync_started_at >= self._hung_after_seconds

    def is_task_running(self) -> bool:
        return self._task_thread is not None and self._task_thread.is_alive()

    def request_sync(self, *, force: bool = False, allow_unchanged: bool = False) -> bool:
        """Start a background sync. Returns False while a healthy sync is running."""
        if self._closing or self.is_running():
            return False
        if self.is_hung():
            LOGGER.warning("Cloud sync thread hung for over %ss; starting a fresh attempt", self._hung_after_seconds)
        token = next(self._tokens)
        self._sync_token = token
        self._sync_started_at = time.monotonic()
        self._sync_thread = threading.Thread(
            target=self._run_sync,
            args=(token, force, allow_unchanged),
            name="cloud-sync",
            daemon=True,
        )
        self.sync_started.emit()
        self._hung_timer.start(int(self._hung_after_seconds * 1000))
        self._sync_thread.start()
        return True

    def wait(self, timeout_seconds: float) -> bool:
        """Block up to ``timeout_seconds``; True when the current sync is no longer running."""
        thread = self._sync_thread
        if thread is None:
            return True
        thread.join(max(0.0, timeout_seconds))
        return not thread.is_alive()

    def request_snapshot_list(self, limit: int = 20) -> bool:
        return self._start_task("list", lambda: self._service.list_snapshots(limit))

    def request_snapshot_download(self, snapshot_id: int, dest_dir: Path) -> bool:
        return self._start_task("download", lambda: self._service.download_snapshot(snapshot_id, dest_dir))

    def shutdown(self) -> None:
        """Stop delivering results: threads still running after close are abandoned."""
        self._closing = True
        self._hung_timer.stop()
        for signal in (self._sync_result_ready, self._task_result_ready):
            try:
                signal.disconnect()
            except TypeError:
                pass

    def _sync_alive(self) -> bool:
        return self._sync_thread is not None and self._sync_thread.is_alive()

    def _start_task(self, kind: str, work: Callable[[], object]) -> bool:
        if self._closing or self.is_task_running():
            return False
        self._task_thread = threading.Thread(
            target=self._run_task, args=(kind, work), name=f"cloud-sync-{kind}", daemon=True
        )
        self._task_thread.start()
        return True

    def _run_sync(self, token: int, force: bool, allow_unchanged: bool) -> None:
        try:
            result = self._service.sync(force=force, allow_unchanged=allow_unchanged)
        except Exception as exc:  # sync() never raises; this only guards the thread.
            LOGGER.warning("Cloud sync thread crashed | error=%s", type(exc).__name__)
            result = SyncResult(status="failed", reason="error", message="Không đồng bộ được: lỗi không xác định.")
        self._emit_safely(self._sync_result_ready, token, result)

    def _run_task(self, kind: str, work: Callable[[], object]) -> None:
        value: object = None
        error: str | None = None
        try:
            value = work()
        except CloudSyncError as exc:
            error = str(exc)
        except OSError as exc:
            error = f"Không lưu được file tải về: {exc.strerror or type(exc).__name__}"
        except Exception as exc:
            LOGGER.warning("Cloud sync %s task crashed | error=%s", kind, type(exc).__name__)
            error = "Không tải được: lỗi không xác định."
        self._emit_safely(self._task_result_ready, kind, value, error)

    def _emit_safely(self, signal: object, *args: object) -> None:
        if self._closing:
            return
        try:
            signal.emit(*args)  # type: ignore[attr-defined]
        except RuntimeError:
            # The runner's Qt object is already gone (app closing).
            pass

    @pyqtSlot(int, object)
    def _handle_sync_result(self, token: int, result: SyncResult) -> None:
        if self._closing:
            return
        if token != self._sync_token:
            LOGGER.info("Late cloud sync result ignored | token=%s | current=%s", token, self._sync_token)
            return
        self._hung_timer.stop()
        self.sync_finished.emit(result)

    @pyqtSlot(str, object, object)
    def _handle_task_result(self, kind: str, value: object, error: object) -> None:
        # The worker thread emits this result as its last act, but it may still be
        # alive for a moment while this slot runs on the UI thread. Mark the task done
        # here, before telling listeners, so a request made in response (pick a
        # snapshot, then download it) is not refused as "still busy".
        self._task_thread = None
        if self._closing:
            return
        if kind == "list":
            self.snapshots_listed.emit(value, error)
        else:
            self.snapshot_downloaded.emit(value, error)

    def _handle_hung_timeout(self) -> None:
        if self._sync_alive():
            LOGGER.warning("Cloud sync still running after %ss; marked as hung", self._hung_after_seconds)
            self.sync_hung.emit()
