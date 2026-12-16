from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

from PyQt6.QtCore import QByteArray
from PyQt6.QtWidgets import QApplication
from PyQt6 import sip

from modules.update.service import UpdateCheckResult
from modules.update.ui.update_dialog import UpdateDialog
from shell.app_window import AppWindow
from shell.process_lifecycle import (
    ENDSESSION_CLOSEAPP,
    WM_ENDSESSION,
    SingleInstanceGuard,
    SystemCloseEventFilter,
    is_restart_manager_close_request,
)


ENDSESSION_LOGOFF = 0x80000000
WM_CLOSE = 0x0010


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


class RestartManagerRequestTestCase(unittest.TestCase):
    def test_close_app_end_session_is_a_close_request(self) -> None:
        self.assertTrue(is_restart_manager_close_request(WM_ENDSESSION, 1, ENDSESSION_CLOSEAPP))

    def test_logoff_and_cancelled_sessions_are_not_close_requests(self) -> None:
        self.assertFalse(is_restart_manager_close_request(WM_ENDSESSION, 1, ENDSESSION_LOGOFF))
        self.assertFalse(is_restart_manager_close_request(WM_ENDSESSION, 1, 0))
        self.assertFalse(is_restart_manager_close_request(WM_ENDSESSION, 0, ENDSESSION_CLOSEAPP))
        self.assertFalse(is_restart_manager_close_request(WM_CLOSE, 1, ENDSESSION_CLOSEAPP))


class SystemCloseEventFilterTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.calls = 0
        self.event_filter = SystemCloseEventFilter(self._on_close)

    def _on_close(self) -> None:
        self.calls += 1

    def _send(self, message: int, wparam: int, lparam: int, event_type: bytes = b"windows_generic_MSG") -> tuple[bool, int]:
        msg = wintypes.MSG()
        msg.message = message
        msg.wParam = wparam
        msg.lParam = lparam
        pointer = sip.voidptr(ctypes.addressof(msg))
        return self.event_filter.nativeEventFilter(QByteArray(event_type), pointer)

    def test_restart_manager_request_triggers_callback_once(self) -> None:
        # Windows sends the message to every top-level window.
        self.assertEqual(self._send(WM_ENDSESSION, 1, ENDSESSION_CLOSEAPP), (False, 0))
        self._send(WM_ENDSESSION, 1, ENDSESSION_CLOSEAPP)

        self.assertEqual(self.calls, 1)

    def test_other_messages_are_ignored(self) -> None:
        self._send(WM_ENDSESSION, 1, ENDSESSION_LOGOFF)
        self._send(WM_CLOSE, 0, 0)
        self._send(WM_ENDSESSION, 1, ENDSESSION_CLOSEAPP, event_type=b"xcb_generic_event_t")

        self.assertEqual(self.calls, 0)


@unittest.skipUnless(sys.platform == "win32", "single-instance guard uses a Windows mutex")
class SingleInstanceGuardTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = _app()
        self.name = f"QuanLyHangHoaTest-{uuid.uuid4().hex}"

    def test_second_launch_is_refused_and_activates_the_first(self) -> None:
        first = SingleInstanceGuard(self.name)
        activations: list[bool] = []
        first.activation_requested.connect(lambda: activations.append(True))
        self.assertTrue(first.acquire())

        second = SingleInstanceGuard(self.name)
        self.assertFalse(second.acquire())

        deadline = time.monotonic() + 3
        while not activations and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertEqual(activations, [True])

    def test_different_apps_do_not_block_each_other(self) -> None:
        self.assertTrue(SingleInstanceGuard(self.name).acquire())
        self.assertTrue(SingleInstanceGuard(f"{self.name}-other").acquire())

    def test_second_launch_reports_unreachable_running_instance(self) -> None:
        first = SingleInstanceGuard(self.name)
        self.assertTrue(first.acquire())
        first._server.close()  # running instance busy closing / not listening

        second = SingleInstanceGuard(self.name)

        self.assertFalse(second.acquire())
        self.assertFalse(second.activation_delivered)

    def test_mutex_owned_by_elevated_instance_counts_as_running(self) -> None:
        class DeniedKernel32:
            class _Fn:
                def __init__(self, result: int) -> None:
                    self.result = result
                    self.restype = None
                    self.argtypes = None

                def __call__(self, *_args: object) -> int:
                    return self.result

            CreateMutexW = _Fn(0)
            CloseHandle = _Fn(1)

        guard = SingleInstanceGuard(self.name)
        with (
            patch("shell.process_lifecycle.ctypes.WinDLL", return_value=DeniedKernel32()),
            patch("shell.process_lifecycle.ctypes.get_last_error", return_value=5),
            patch.object(SingleInstanceGuard, "_request_activation") as request_activation,
        ):
            acquired = guard.acquire()

        self.assertFalse(acquired)
        request_activation.assert_called_once()


class ExitDuringForcedDialogTestCase(unittest.TestCase):
    """The field bug: a forced update dialog kept the app alive when the installer asked it to close."""

    SCRIPT = textwrap.dedent(
        """
        import ctypes, sys
        from ctypes import wintypes
        sys.path.insert(0, {repo!r})
        from PyQt6 import sip
        from PyQt6.QtCore import QByteArray, QTimer
        from PyQt6.QtWidgets import QApplication, QMainWindow
        from modules.update.service import UpdateCheckResult
        from modules.update.ui.update_dialog import UpdateDialog
        from shell.process_lifecycle import ENDSESSION_CLOSEAPP, WM_ENDSESSION, SystemCloseEventFilter

        app = QApplication(sys.argv)
        window = QMainWindow()
        window.show()
        event_filter = SystemCloseEventFilter(lambda: app.exit(0))
        app.installNativeEventFilter(event_filter)

        def show_forced_dialog():
            result = UpdateCheckResult(has_update=True, current_version="0.8.9", latest_version="0.8.12",
                                       installer_url="https://example.com/x.exe", min_required_version="0.8.10",
                                       is_forced_update=True)
            UpdateDialog(result, window).exec()

        def restart_manager_close():
            msg = wintypes.MSG()
            msg.message, msg.wParam, msg.lParam = WM_ENDSESSION, 1, ENDSESSION_CLOSEAPP
            event_filter.nativeEventFilter(QByteArray(b"windows_generic_MSG"), sip.voidptr(ctypes.addressof(msg)))

        QTimer.singleShot(0, show_forced_dialog)
        QTimer.singleShot(300, restart_manager_close)
        sys.exit(app.exec())
        """
    )

    def test_close_request_exits_while_forced_dialog_is_open(self) -> None:
        repo = str(Path(__file__).resolve().parents[1])
        env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
        completed = subprocess.run(
            [sys.executable, "-c", self.SCRIPT.format(repo=repo)],
            env=env,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode(errors="replace")[-2000:])


class ShutdownForSystemRequestTestCase(unittest.TestCase):
    def test_exits_even_if_close_time_sync_fails(self) -> None:
        window = SimpleNamespace(_run_cloud_sync_before_exit=Mock(side_effect=RuntimeError("network")))
        fake_app = Mock()

        with patch("shell.app_window.QCoreApplication.instance", return_value=fake_app):
            with self.assertRaises(RuntimeError):
                AppWindow.shutdown_for_system_request(window)

        fake_app.exit.assert_called_once_with(0)


class ForcedUpdateDialogCloseTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = _app()

    def _dialog(self, *, forced: bool) -> UpdateDialog:
        result = UpdateCheckResult(
            has_update=True,
            current_version="0.8.9",
            latest_version="0.8.12",
            installer_url="https://example.com/QuanLyHangHoa-Setup-v0.8.12.exe",
            min_required_version="0.8.10" if forced else "0.8.0",
            is_forced_update=forced,
        )
        return UpdateDialog(result)

    def test_closing_forced_update_dialog_means_exit(self) -> None:
        dialog = self._dialog(forced=True)
        dialog.show()

        self.assertTrue(dialog.close())

        self.assertEqual(dialog.selected_action, "exit")
        self.assertFalse(dialog.isVisible())

    def test_escape_does_not_dismiss_forced_update_dialog(self) -> None:
        dialog = self._dialog(forced=True)
        dialog.show()

        dialog.reject()

        self.assertTrue(dialog.isVisible())
        dialog.close()

    def test_closing_optional_update_dialog_means_later(self) -> None:
        dialog = self._dialog(forced=False)
        dialog.show()

        dialog.close()

        self.assertEqual(dialog.selected_action, "later")


if __name__ == "__main__":
    unittest.main()
