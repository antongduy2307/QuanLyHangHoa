from __future__ import annotations

import threading

from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

from core.logging import get_logger
from modules.cloud_sync.service import CloudSyncService, SyncResult


LOGGER = get_logger(__name__)


class CloudSyncRunner(QObject):
    """Runs ``CloudSyncService.sync`` off the UI thread, one sync at a time.

    A daemon ``threading.Thread`` is used instead of ``QThread`` on purpose: on app
    close we wait at most a few seconds and then quit anyway. A still-running daemon
    thread simply dies with the process (Postgres rolls the open transaction back),
    whereas destroying a running ``QThread`` aborts the process.
    """

    sync_started = pyqtSignal()
    sync_finished = pyqtSignal(object)
    _result_ready = pyqtSignal(object)

    def __init__(self, service: CloudSyncService, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._service = service
        self._thread: threading.Thread | None = None
        self._result_ready.connect(self._handle_result_ready)

    @property
    def service(self) -> CloudSyncService:
        return self._service

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def request_sync(self, *, force: bool = False) -> bool:
        """Start a background sync. Returns False when one is already running."""
        if self.is_running():
            return False
        self._thread = threading.Thread(target=self._run, args=(force,), name="cloud-sync", daemon=True)
        self.sync_started.emit()
        self._thread.start()
        return True

    def wait(self, timeout_seconds: float) -> bool:
        """Block up to ``timeout_seconds``; True when no sync is running afterwards."""
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout_seconds)
        return not thread.is_alive()

    def _run(self, force: bool) -> None:
        try:
            result = self._service.sync(force=force)
        except Exception as exc:  # sync() never raises; this only guards the thread.
            LOGGER.warning("Cloud sync thread crashed | error=%s", type(exc).__name__)
            result = SyncResult(status="failed", reason="error", message="Không đồng bộ được: lỗi không xác định.")
        try:
            self._result_ready.emit(result)
        except RuntimeError:
            # The runner was destroyed while the app was closing.
            pass

    @pyqtSlot(object)
    def _handle_result_ready(self, result: SyncResult) -> None:
        self.sync_finished.emit(result)
