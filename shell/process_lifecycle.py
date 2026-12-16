"""Process-level lifecycle: single running instance, and closing when Windows asks.

Why this exists: the installer (Inno Setup) closes a running app through the Windows
Restart Manager, which sends WM_QUERYENDSESSION / WM_ENDSESSION with ENDSESSION_CLOSEAPP
and then waits for the process to exit. Qt treats WM_ENDSESSION like a logoff (the OS
would kill the process anyway) and does not exit on its own, so the installer stalled on
"Preparing to Install" while any app window was open. A second app window was easy to
get because nothing prevented opening the app twice.
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import sys

from PyQt6.QtCore import QAbstractNativeEventFilter, QObject, pyqtSignal
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

from core.logging import get_logger


LOGGER = get_logger(__name__)

WM_ENDSESSION = 0x0016
ENDSESSION_CLOSEAPP = 0x00000001
_ERROR_ACCESS_DENIED = 5
_ERROR_ALREADY_EXISTS = 183
_ASFW_ANY = -1
_ACTIVATE_MESSAGE = b"activate"
_CONNECT_TIMEOUT_MS = 1000


def is_restart_manager_close_request(message: int, wparam: int, lparam: int) -> bool:
    """WM_ENDSESSION sent by Restart Manager to close this app (not a logoff/shutdown)."""
    return message == WM_ENDSESSION and wparam != 0 and bool(lparam & ENDSESSION_CLOSEAPP)


class SystemCloseEventFilter(QAbstractNativeEventFilter):
    """Calls `on_close_requested` once when Windows Restart Manager asks the app to close."""

    def __init__(self, on_close_requested: Callable[[], None]) -> None:
        super().__init__()
        self._on_close_requested = on_close_requested
        self._triggered = False

    def nativeEventFilter(self, event_type: object, message: object) -> tuple[bool, int]:
        if self._triggered or bytes(event_type) != b"windows_generic_MSG":
            return False, 0
        msg = wintypes.MSG.from_address(int(message))
        if is_restart_manager_close_request(msg.message, msg.wParam, msg.lParam):
            # Sent once per top-level window; act on the first one only.
            self._triggered = True
            LOGGER.info("Windows Restart Manager asked the app to close (installer/update); exiting")
            try:
                self._on_close_requested()
            except Exception:  # noqa: BLE001 - must not escape into Qt's native event dispatch
                LOGGER.exception("Close-on-request handler failed")
        # Let Qt handle the message too (it answers the session-end protocol).
        return False, 0


class SingleInstanceGuard(QObject):
    """Keeps one running instance per Windows session.

    A named mutex decides atomically which process is first. The first process also
    listens on a local socket; a later process sends it an activation request so the
    already-open window comes to the front, then the later process exits.
    """

    activation_requested = pyqtSignal()

    def __init__(self, name: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        safe_name = "".join(char if char.isalnum() else "_" for char in name)
        self._mutex_name = f"Local\\{safe_name}.SingleInstance"
        # The mutex is per Windows session (Local\); the pipe name is machine-wide, so
        # scope it to the session too (same user logged in on console and over RDP).
        self._server_name = f"{safe_name}.SingleInstance.{_current_session_id()}"
        self._mutex_handle: int | None = None
        self._server: QLocalServer | None = None
        self.activation_delivered = False

    def acquire(self) -> bool:
        """True if this process is the first instance. False: another instance is running;
        `activation_delivered` tells whether it was reached and asked to show itself."""
        if sys.platform != "win32":
            return True
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.CreateMutexW(None, False, self._mutex_name)
        last_error = ctypes.get_last_error()
        if not handle:
            if last_error == _ERROR_ACCESS_DENIED:
                # The mutex exists but belongs to an elevated instance (run as administrator):
                # still another instance of this app.
                self._request_activation()
                return False
            LOGGER.warning("Single-instance mutex unavailable; allowing start | error=%s", last_error)
            return True
        if last_error == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            self._request_activation()
            return False
        # Keep the handle for the lifetime of the process; Windows releases it on exit.
        self._mutex_handle = handle
        self._start_server()
        return True

    def _start_server(self) -> None:
        server = QLocalServer(self)
        if not server.listen(self._server_name):
            LOGGER.warning("Single-instance activation server not started | error=%s", server.errorString())
            return
        server.newConnection.connect(self._handle_new_connection)
        self._server = server

    def _handle_new_connection(self) -> None:
        if self._server is None:
            return
        activated = False
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                continue
            # Only another launch of this app connects here, so the connection itself is the
            # activation request; its payload may not have arrived before it disconnects.
            activated = True
            socket.disconnected.connect(socket.deleteLater)
            socket.disconnectFromServer()
        if activated:
            LOGGER.info("Another launch was blocked; bringing the running window to the front")
            self.activation_requested.emit()

    def _request_activation(self) -> None:
        # Let the running instance take the foreground (Windows blocks it otherwise).
        try:
            ctypes.WinDLL("user32").AllowSetForegroundWindow(_ASFW_ANY)
        except OSError:
            pass
        socket = QLocalSocket()
        socket.connectToServer(self._server_name)
        if not socket.waitForConnected(_CONNECT_TIMEOUT_MS):
            LOGGER.info("App already running but not answering (starting up or closing)")
            return
        socket.write(_ACTIVATE_MESSAGE)
        socket.flush()
        socket.waitForBytesWritten(_CONNECT_TIMEOUT_MS)
        socket.disconnectFromServer()
        self.activation_delivered = True


def _current_session_id() -> int:
    if sys.platform != "win32":
        return 0
    try:
        kernel32 = ctypes.WinDLL("kernel32")
        session_id = wintypes.DWORD(0)
        if kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(session_id)):
            return int(session_id.value)
    except OSError:
        pass
    return 0
