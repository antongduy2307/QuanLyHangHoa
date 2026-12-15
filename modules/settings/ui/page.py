from __future__ import annotations

from collections.abc import Sequence
import os
from typing import TYPE_CHECKING, Any

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.version import APP_VERSION
from modules.settings.service import SettingsService, UI_SCALE_OPTIONS, get_ui_scale_label
from shared.widgets.ui_scale import apply_large_ui

if TYPE_CHECKING:
    from pathlib import Path

    from modules.cloud_sync.service import SyncResult


ISSUE_TYPE_LABELS = {
    "MISSING_EFFECTS_FOR_DONE_RECORD": "Thiếu cập nhật tồn kho",
    "STALE_EFFECTS_FOR_DRAFT_OR_ABSENT_RECORD": "Tồn kho còn hiệu lực cho bản ghi không còn chốt",
    "STALE_EFFECTS_FOR_MISSING_DAILY_RECORD": "Hiệu lực tồn kho không còn bản ghi chấm công",
    "QUANTITY_MISMATCH": "Lệch số lượng",
    "PRODUCT_MISMATCH": "Lệch mã hàng",
    "MISSING_PRODUCT_LINK": "Thiếu liên kết hàng hóa",
    "MISSING_MAIN_PRODUCT": "Không tìm thấy hàng hóa",
}


class AttendanceInventoryDiagnosticsPanel(QGroupBox):
    def __init__(self, diagnostic_service: Any | None = None) -> None:
        super().__init__("Kiểm tra tồn kho từ chấm công")
        if diagnostic_service is None:
            from modules.attendance.inventory_diagnostic_service import AttendanceInventoryDiagnosticService

            diagnostic_service = AttendanceInventoryDiagnosticService()
        self._diagnostic_service = diagnostic_service
        self._issues: list[Any] = []

        self.scan_button = QPushButton("Kiểm tra đồng bộ tồn kho chấm công")
        self.refresh_button = QPushButton("Làm mới")
        self.reconcile_button = QPushButton("Đồng bộ lại bản ghi này")
        self.reconcile_button.setEnabled(False)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)

        self.issues_table = QTableWidget(0, 7)
        self.issues_table.setHorizontalHeaderLabels(
            [
                "Ngày",
                "Nhân viên",
                "Loại lỗi",
                "Mức độ",
                "Mô tả",
                "Dữ liệu mong đợi",
                "Dữ liệu hiện tại",
            ]
        )
        self.issues_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.issues_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.issues_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.issues_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.issues_table.verticalHeader().setVisible(False)
        self.issues_table.itemSelectionChanged.connect(self._update_reconcile_button_state)

        actions = QHBoxLayout()
        actions.addWidget(self.scan_button)
        actions.addWidget(self.refresh_button)
        actions.addStretch(1)
        actions.addWidget(self.reconcile_button)

        layout = QVBoxLayout(self)
        layout.addLayout(actions)
        layout.addWidget(self.status_label)
        layout.addWidget(self.issues_table)

        self.scan_button.clicked.connect(self.scan_issues)
        self.refresh_button.clicked.connect(self.scan_issues)
        self.reconcile_button.clicked.connect(self._handle_reconcile_clicked)

    def scan_issues(self) -> None:
        try:
            issues = self._diagnostic_service.list_issues()
        except Exception as exc:  # pragma: no cover - exact DB errors vary by environment
            from shared.widgets.message_box import MessageBox

            MessageBox.error(self, "Không kiểm tra được tồn kho chấm công", str(exc))
            return
        self.set_issues(issues)

    def set_issues(self, issues: Sequence[Any]) -> None:
        self._issues = list(issues)
        self.issues_table.setRowCount(0)
        for row, issue in enumerate(self._issues):
            self.issues_table.insertRow(row)
            values = [
                "" if issue.work_date is None else str(issue.work_date),
                "" if issue.employee_id is None else str(issue.employee_id),
                self._issue_label(issue.issue_type),
                issue.severity,
                issue.message,
                issue.expected_lines_summary,
                issue.actual_effects_summary,
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, row)
                self.issues_table.setItem(row, column, item)
        if self._issues:
            self.status_label.setText(f"Phát hiện {len(self._issues)} vấn đề đồng bộ tồn kho từ chấm công.")
        else:
            self.status_label.setText("Không phát hiện lệch tồn kho từ chấm công.")
        self._update_reconcile_button_state()

    def selected_issue(self) -> Any | None:
        selected_rows = self.issues_table.selectionModel().selectedRows()
        if not selected_rows:
            return None
        row = selected_rows[0].row()
        if row < 0 or row >= len(self._issues):
            return None
        return self._issues[row]

    def _handle_reconcile_clicked(self) -> None:
        issue = self.selected_issue()
        if issue is None:
            from shared.widgets.message_box import MessageBox

            MessageBox.warning(self, "Chưa chọn vấn đề", "Vui lòng chọn một dòng cần đồng bộ lại.")
            return
        if not self._can_reconcile(issue):
            from shared.widgets.message_box import MessageBox

            MessageBox.warning(
                self,
                "Không thể đồng bộ tự động",
                "Không thể tự đồng bộ vì bản ghi chấm công nguồn không còn tồn tại.",
            )
            return
        confirmed = (
            QMessageBox.question(
                self,
                "Xác nhận đồng bộ",
                "Bạn có chắc muốn đồng bộ lại tồn kho cho bản ghi chấm công này không?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )
        if not confirmed:
            return
        try:
            self._diagnostic_service.reconcile_daily_record(issue.daily_record_id)
        except Exception as exc:  # pragma: no cover - exact DB errors vary by environment
            from shared.widgets.message_box import MessageBox

            MessageBox.error(self, "Không đồng bộ được tồn kho chấm công", str(exc))
            return
        from shared.widgets.message_box import MessageBox

        MessageBox.info(self, "Đã đồng bộ", "Đã đồng bộ lại tồn kho cho bản ghi chấm công.")
        self.scan_issues()

    def _update_reconcile_button_state(self) -> None:
        issue = self.selected_issue()
        self.reconcile_button.setEnabled(issue is not None and self._can_reconcile(issue))

    def _can_reconcile(self, issue: Any) -> bool:
        return (
            issue.daily_record_id is not None
            and int(issue.daily_record_id) > 0
            and self._issue_type_value(issue.issue_type) != "STALE_EFFECTS_FOR_MISSING_DAILY_RECORD"
        )

    def _issue_label(self, issue_type: Any) -> str:
        issue_value = self._issue_type_value(issue_type)
        return ISSUE_TYPE_LABELS.get(issue_value, issue_value)

    def _issue_type_value(self, issue_type: Any) -> str:
        return str(getattr(issue_type, "value", issue_type))


class CloudSyncPanel(QGroupBox):
    """Settings for pushing DB snapshots to the shop's Postgres. Inactive until ``attach``."""

    _DOWNLOAD_BUTTON_TEXT = "Tải bản sao lưu về…"

    def __init__(self) -> None:
        super().__init__("Đồng bộ lên mạng")
        self._runner: Any | None = None

        self.connection_input = QLineEdit()
        self.connection_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.connection_input.setPlaceholderText("postgresql://...")
        self.enabled_checkbox = QCheckBox("Bật đồng bộ")
        self.save_button = QPushButton("Lưu")
        self.sync_now_button = QPushButton("Đồng bộ ngay")
        self.download_button = QPushButton(self._DOWNLOAD_BUTTON_TEXT)
        self.status_label = QLabel("Chưa sẵn sàng.")
        self.status_label.setWordWrap(True)
        restore_hint = QLabel(
            "Bản tải về chỉ để cất giữ, ứng dụng không tự khôi phục đè dữ liệu đang dùng. "
            "Muốn khôi phục: tắt ứng dụng, giải nén file zip rồi chép app.db và attendance.db "
            "đè vào thư mục dữ liệu."
        )
        restore_hint.setWordWrap(True)

        form = QFormLayout()
        form.addRow("Chuỗi kết nối", self.connection_input)
        form.addRow("", self.enabled_checkbox)

        actions = QHBoxLayout()
        actions.addWidget(self.save_button)
        actions.addWidget(self.sync_now_button)
        actions.addWidget(self.download_button)
        actions.addStretch(1)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(actions)
        layout.addWidget(self.status_label)
        layout.addWidget(restore_hint)

        self.save_button.clicked.connect(self._handle_save_clicked)
        self.sync_now_button.clicked.connect(self._handle_sync_now_clicked)
        self.download_button.clicked.connect(self._handle_download_clicked)
        self._set_controls_enabled(False)

    def attach(self, runner: Any) -> None:
        self._runner = runner
        runner.sync_started.connect(self._handle_sync_started)
        runner.sync_finished.connect(self._handle_sync_finished)
        runner.sync_hung.connect(self._handle_sync_hung)
        runner.snapshots_listed.connect(self._handle_snapshots_listed)
        runner.snapshot_downloaded.connect(self._handle_snapshot_downloaded)
        config = runner.service.get_config()
        self.enabled_checkbox.setChecked(config.enabled)
        self._show_config(config)
        self._set_controls_enabled(True)
        if runner.is_hung():
            self._handle_sync_hung()
        elif runner.is_running():
            self._handle_sync_started()
        if runner.is_task_running():
            self._set_download_busy(True)

    def _set_controls_enabled(self, enabled: bool) -> None:
        for widget in (
            self.connection_input,
            self.enabled_checkbox,
            self.save_button,
            self.sync_now_button,
            self.download_button,
        ):
            widget.setEnabled(enabled)

    def _set_download_busy(self, busy: bool, text: str = "Đang tải…") -> None:
        self.download_button.setEnabled(not busy)
        self.download_button.setText(text if busy else self._DOWNLOAD_BUTTON_TEXT)

    def _show_config(self, config: Any, note: str | None = None) -> None:
        # Imported lazily like MessageBox below: core.logging imports this package at startup.
        from modules.cloud_sync.service import describe_status

        # Never echo the stored connection string back into the UI.
        self.connection_input.clear()
        self.connection_input.setPlaceholderText(
            "Đã lưu chuỗi kết nối (để trống nếu không đổi)" if config.connection_string else "postgresql://..."
        )
        status = describe_status(config)
        self.status_label.setText(f"{status}\n{note}" if note else status)

    def _handle_save_clicked(self) -> None:
        from shared.widgets.message_box import MessageBox

        if self._runner is None:
            return
        try:
            config = self._runner.service.save_settings(
                enabled=self.enabled_checkbox.isChecked(),
                connection_string=self.connection_input.text(),
            )
        except ValueError as exc:
            MessageBox.warning(self, "Đồng bộ lên mạng", str(exc))
            return
        except OSError as exc:
            MessageBox.error(self, "Đồng bộ lên mạng", f"Không lưu được cài đặt đồng bộ: {exc}")
            return
        self._show_config(config, "Đã lưu cài đặt đồng bộ.")

    def _handle_sync_now_clicked(self) -> None:
        if self._runner is None:
            return
        # Manual sync: ignore the 15-minute rule and upload even if the data is unchanged.
        if not self._runner.request_sync(force=True, allow_unchanged=True):
            self.status_label.setText("Đang đồng bộ…")

    def _handle_sync_started(self) -> None:
        self.sync_now_button.setEnabled(False)
        self.status_label.setText("Đang đồng bộ…")

    def _handle_sync_hung(self) -> None:
        # The runner lets the next timer tick or this button start a fresh attempt.
        self.sync_now_button.setEnabled(True)
        self.status_label.setText("Đồng bộ đang treo… Lần đồng bộ sau sẽ thử lại, hoặc bấm \"Đồng bộ ngay\".")

    def _handle_sync_finished(self, result: SyncResult) -> None:
        if self._runner is None:
            return
        self.sync_now_button.setEnabled(True)
        note = result.message if result.status == "skipped" else None
        self._show_config(self._runner.service.get_config(), note)

    def _handle_download_clicked(self) -> None:
        if self._runner is None:
            return
        if self._runner.request_snapshot_list(20):
            self._set_download_busy(True, "Đang tải danh sách…")

    def _handle_snapshots_listed(self, snapshots: Any, error: str | None) -> None:
        from shared.widgets.message_box import MessageBox

        self._set_download_busy(False)
        if self._runner is None:
            return
        if error:
            MessageBox.warning(self, "Tải bản sao lưu", error)
            return
        if not snapshots:
            MessageBox.info(self, "Tải bản sao lưu", "Chưa có bản sao lưu nào trên máy chủ.")
            return

        labels = [
            f"#{item.id} · {item.created_at.astimezone():%d/%m/%Y %H:%M} · "
            f"{item.size_bytes / 1_048_576:.1f} MB · bản {item.app_version}"
            for item in snapshots
        ]
        chosen_label, accepted = QInputDialog.getItem(
            self, "Tải bản sao lưu về", "Chọn bản sao lưu (mới nhất ở trên):", labels, 0, False
        )
        if not accepted or chosen_label not in labels:
            return
        chosen = snapshots[labels.index(chosen_label)]
        if self._runner.request_snapshot_download(chosen.id, self._runner.service.backup_dir):
            self._set_download_busy(True, "Đang tải bản sao lưu…")

    def _handle_snapshot_downloaded(self, output_path: Path | None, error: str | None) -> None:
        from shared.widgets.message_box import MessageBox

        self._set_download_busy(False)
        if error or output_path is None:
            MessageBox.warning(self, "Tải bản sao lưu", error or "Không tải được bản sao lưu.")
            return
        data_dir = self._runner.service.data_dir if self._runner is not None else ""
        MessageBox.info(
            self,
            "Tải bản sao lưu",
            f"Đã tải về:\n{output_path}\n\n"
            "Để khôi phục: tắt ứng dụng, giải nén file zip, rồi chép app.db và attendance.db "
            f"đè vào thư mục dữ liệu:\n{data_dir}",
        )
        if hasattr(os, "startfile"):
            try:
                os.startfile(output_path.parent)  # type: ignore[attr-defined]
            except OSError:
                pass


class GeneralSettingsTab(QWidget):
    ui_scale_changed = pyqtSignal(str)
    check_updates_requested = pyqtSignal()
    backup_requested = pyqtSignal()
    open_logs_requested = pyqtSignal()
    export_diagnostics_requested = pyqtSignal()

    def __init__(self, service: SettingsService, *, diagnostic_service: Any | None = None) -> None:
        super().__init__()
        self._service = service
        preferences = service.get_preferences()
        self._current_scale_label = QLabel(get_ui_scale_label(preferences.ui_scale_preset))
        self._update_status_label = QLabel("Chưa kiểm tra cập nhật.")
        self._update_status_label.setWordWrap(True)
        self._check_updates_button = QPushButton("Kiểm tra cập nhật")
        self._check_updates_button.clicked.connect(self.check_updates_requested.emit)
        self._backup_button = QPushButton("Sao lưu dữ liệu")
        self._backup_button.clicked.connect(self.backup_requested.emit)
        self._open_logs_button = QPushButton("Mở thư mục log")
        self._open_logs_button.clicked.connect(self.open_logs_requested.emit)
        self._export_diagnostics_button = QPushButton("Xuất chẩn đoán")
        self._export_diagnostics_button.clicked.connect(self.export_diagnostics_requested.emit)
        self.attendance_inventory_diagnostics_panel = AttendanceInventoryDiagnosticsPanel(diagnostic_service)
        self.cloud_sync_panel = CloudSyncPanel()

        self._scale_combo = QComboBox()
        for key, label, _factor in UI_SCALE_OPTIONS:
            self._scale_combo.addItem(label, key)
        current_index = self._scale_combo.findData(preferences.ui_scale_preset)
        if current_index >= 0:
            self._scale_combo.setCurrentIndex(current_index)
        self._scale_combo.currentIndexChanged.connect(self._handle_scale_changed)

        diagnostics_actions = QHBoxLayout()
        diagnostics_actions.addWidget(self._open_logs_button)
        diagnostics_actions.addWidget(self._export_diagnostics_button)

        layout = QFormLayout(self)
        layout.addRow("Tên ứng dụng", QLabel(preferences.app_name))
        layout.addRow("Phiên bản hiện tại", QLabel(APP_VERSION))
        layout.addRow("Thư mục log", QLabel(preferences.log_dir))
        layout.addRow("Thư mục export", QLabel(preferences.export_dir))
        layout.addRow("Thư mục backup", QLabel(preferences.backup_dir))
        layout.addRow("Cỡ giao diện", self._scale_combo)
        layout.addRow("Mặc định hiện tại", self._current_scale_label)
        layout.addRow("Cập nhật", self._check_updates_button)
        layout.addRow("Trạng thái cập nhật", self._update_status_label)
        layout.addRow("Sao lưu", self._backup_button)
        layout.addRow(self.cloud_sync_panel)
        layout.addRow("Chẩn đoán", diagnostics_actions)
        layout.addRow(self.attendance_inventory_diagnostics_panel)

    def _handle_scale_changed(self) -> None:
        preset = str(self._scale_combo.currentData())
        self._service.set_ui_scale_preset(preset)
        self._current_scale_label.setText(get_ui_scale_label(preset))
        self.ui_scale_changed.emit(preset)

    def set_update_busy(self, busy: bool, message: str | None = None) -> None:
        self._check_updates_button.setEnabled(not busy)
        if message:
            self._update_status_label.setText(message)

    def set_update_status(self, message: str) -> None:
        self._update_status_label.setText(message)

    def set_diagnostics_busy(self, busy: bool) -> None:
        self._open_logs_button.setEnabled(not busy)
        self._export_diagnostics_button.setEnabled(not busy)

    def set_backup_busy(self, busy: bool) -> None:
        self._backup_button.setEnabled(not busy)

    def apply_ui_scale_preset(self, preset: str) -> None:
        apply_large_ui(self, preset)
        current_index = self._scale_combo.findData(preset)
        if current_index >= 0 and current_index != self._scale_combo.currentIndex():
            self._scale_combo.blockSignals(True)
            self._scale_combo.setCurrentIndex(current_index)
            self._scale_combo.blockSignals(False)
        self._current_scale_label.setText(get_ui_scale_label(preset))


class SettingsPage(QWidget):
    ui_scale_changed = pyqtSignal(str)
    check_updates_requested = pyqtSignal()
    backup_requested = pyqtSignal()
    open_logs_requested = pyqtSignal()
    export_diagnostics_requested = pyqtSignal()
    attendance_config_changed = pyqtSignal()

    def __init__(self, service: SettingsService, *, diagnostic_service: Any | None = None) -> None:
        super().__init__()
        from modules.attendance.ui.settings_tab import AttendancePriceSettingsTab

        self.general_tab = GeneralSettingsTab(service, diagnostic_service=diagnostic_service)
        self.attendance_price_tab = AttendancePriceSettingsTab()
        self.tabs = QTabWidget()
        self.tabs.addTab(self.general_tab, "Cài đặt chung")
        self.tabs.addTab(self.attendance_price_tab, "Cài đặt giá chấm công")

        self.general_tab.ui_scale_changed.connect(self.ui_scale_changed.emit)
        self.general_tab.check_updates_requested.connect(self.check_updates_requested.emit)
        self.general_tab.backup_requested.connect(self.backup_requested.emit)
        self.general_tab.open_logs_requested.connect(self.open_logs_requested.emit)
        self.general_tab.export_diagnostics_requested.connect(self.export_diagnostics_requested.emit)
        self.attendance_price_tab.attendance_config_changed.connect(self.attendance_config_changed.emit)

        layout = QVBoxLayout(self)
        layout.addWidget(self.tabs)

    def set_update_busy(self, busy: bool, message: str | None = None) -> None:
        self.general_tab.set_update_busy(busy, message)

    def set_update_status(self, message: str) -> None:
        self.general_tab.set_update_status(message)

    def set_diagnostics_busy(self, busy: bool) -> None:
        self.general_tab.set_diagnostics_busy(busy)

    def set_backup_busy(self, busy: bool) -> None:
        self.general_tab.set_backup_busy(busy)

    def attach_cloud_sync(self, runner: Any) -> None:
        self.general_tab.cloud_sync_panel.attach(runner)

    def apply_ui_scale_preset(self, preset: str) -> None:
        self.general_tab.apply_ui_scale_preset(preset)
        apply_large_ui(self.attendance_price_tab, preset)

    def open_attendance_price_settings(self, first_incomplete_id: int | None = None) -> None:
        self.tabs.setCurrentWidget(self.attendance_price_tab)
        if hasattr(self.attendance_price_tab, "focus_first_incomplete_cut_work"):
            self.attendance_price_tab.focus_first_incomplete_cut_work(first_incomplete_id)
