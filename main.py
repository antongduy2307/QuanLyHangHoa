from __future__ import annotations

import os
import sys

from PyQt6.QtWidgets import QApplication, QMessageBox

from core.config import DEFAULT_APP_NAME
from shell.bootstrap import bootstrap_application
from shell.process_lifecycle import SingleInstanceGuard, SystemCloseEventFilter


def main() -> int:
    app = QApplication(sys.argv)
    # Checked before get_settings(): settings may migrate the runtime folder on first run.
    instance_guard = SingleInstanceGuard(os.getenv("APP_NAME", DEFAULT_APP_NAME))
    if not instance_guard.acquire():
        if not instance_guard.activation_delivered:
            QMessageBox.information(
                None,
                "QuanLyHangHoa",
                "Ứng dụng đang mở hoặc đang đóng.\nVui lòng đợi vài giây rồi mở lại.",
            )
        return 0
    context = bootstrap_application(app)
    instance_guard.activation_requested.connect(context.window.bring_to_front)
    # Without this the installer cannot close the app during an update.
    system_close_filter = SystemCloseEventFilter(context.window.shutdown_for_system_request)
    app.installNativeEventFilter(system_close_filter)
    context.window.show()
    exit_code = app.exec()
    app.removeNativeEventFilter(system_close_filter)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
