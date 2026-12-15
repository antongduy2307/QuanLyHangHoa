from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import io
import itertools
import os
from pathlib import Path
import re
import threading
from zipfile import ZipFile

from core.config import Settings, get_settings
from core.logging import get_logger
from modules.cloud_sync.config import CloudSyncConfig, get_config_path, load_config, save_config
from modules.cloud_sync.snapshot import MANIFEST_NAME, create_snapshot
from modules.cloud_sync.uploader import CloudSyncError, SnapshotInfo, SnapshotUploader


LOGGER = get_logger(__name__)
SYNC_INTERVAL = timedelta(minutes=15)
# QTimer ticks may arrive slightly early; do not let that skip a whole period.
_SYNC_INTERVAL_TOLERANCE = timedelta(minutes=1)
_MAX_ERROR_LENGTH = 300
_URL_CREDENTIALS_PATTERN = re.compile(r"(postgres(?:ql)?://)[^@\s/]*@", re.IGNORECASE)
_PASSWORD_KEYWORD_PATTERN = re.compile(r"(password\s*=\s*)('(?:[^'\\]|\\.)*'|\S+)", re.IGNORECASE)
_URL_PASSWORD_PATTERN = re.compile(r"://[^:@/\s]*:([^@\s]+)@")


@dataclass(frozen=True, slots=True)
class SyncResult:
    status: str  # "uploaded" | "skipped" | "failed"
    message: str
    reason: str | None = None
    snapshot_id: int | None = None
    content_sha256: str | None = None
    size_bytes: int | None = None
    deleted_count: int = 0

    @property
    def uploaded(self) -> bool:
        return self.status == "uploaded"

    @property
    def failed(self) -> bool:
        return self.status == "failed"


def sanitize_error_message(message: str, connection_string: str | None) -> str:
    """Remove the connection string and its password from an error message."""
    text = message
    if connection_string:
        text = text.replace(connection_string, "***")
        for password in _extract_passwords(connection_string):
            text = text.replace(password, "***")
    text = _URL_CREDENTIALS_PATTERN.sub(r"\1***@", text)
    text = _PASSWORD_KEYWORD_PATTERN.sub(r"\1***", text)
    text = " ".join(text.split())
    if len(text) > _MAX_ERROR_LENGTH:
        text = f"{text[:_MAX_ERROR_LENGTH]}…"
    return text


def describe_status(config: CloudSyncConfig) -> str:
    if not config.connection_string:
        if config.connection_string_protected:
            return "Không đọc được chuỗi kết nối đã lưu (khác tài khoản Windows?). Hãy nhập lại."
        return "Chưa nhập chuỗi kết nối."
    suffix = "" if config.enabled else " (đồng bộ đang tắt)"
    attempt_at = _parse_time(config.last_attempt_at)
    if config.last_error and attempt_at is not None:
        return f"Lần cuối: {attempt_at:%d/%m/%Y %H:%M} — lỗi: {config.last_error}{suffix}"
    success_at = _parse_time(config.last_success_at)
    if success_at is not None:
        return f"Lần cuối: {success_at:%d/%m/%Y %H:%M} — thành công{suffix}"
    return f"Chưa đồng bộ lần nào{suffix}."


class CloudSyncService:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        config_path: Path | None = None,
        sources: Sequence[tuple[str, Path]] | None = None,
        uploader_factory: Callable[[str], SnapshotUploader] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._config_path = config_path or get_config_path(self._settings)
        self._sources = sources
        self._uploader_factory = uploader_factory or SnapshotUploader
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._config_lock = threading.Lock()
        # Each sync gets a run id; only the newest run may record status, so a run the
        # UI abandoned as hung cannot overwrite the result of a later attempt.
        self._run_ids = itertools.count(1)
        self._latest_run_id = 0

    @property
    def backup_dir(self) -> Path:
        return self._settings.backup_dir

    @property
    def data_dir(self) -> Path:
        return self._settings.db_path.parent

    def get_config(self) -> CloudSyncConfig:
        with self._config_lock:
            return load_config(self._config_path)

    def save_settings(self, *, enabled: bool, connection_string: str | None = None) -> CloudSyncConfig:
        """Save the toggle; a blank ``connection_string`` keeps the stored one."""
        new_connection_string = (connection_string or "").strip()
        if new_connection_string:
            _validate_connection_string(new_connection_string)
        with self._config_lock:
            config = load_config(self._config_path)
            config = replace(config, enabled=enabled)
            if new_connection_string and new_connection_string != config.connection_string:
                # A new target has none of our snapshots yet: upload on the next sync.
                config = replace(
                    config,
                    connection_string=new_connection_string,
                    last_uploaded_sha256=None,
                    last_success_at=None,
                    last_attempt_at=None,
                    last_error=None,
                )
            save_config(self._config_path, config)
        LOGGER.info(
            "Cloud sync settings saved | enabled=%s | connection_string_set=%s",
            config.enabled,
            bool(config.connection_string),
        )
        return config

    def sync(self, force: bool = False, *, allow_unchanged: bool = False) -> SyncResult:
        """Upload a snapshot if needed. Never raises.

        ``force`` ignores the 15-minute rule; ``allow_unchanged`` (manual button only)
        uploads even when the data hash equals the last uploaded one.
        """
        with self._config_lock:
            run_id = next(self._run_ids)
            self._latest_run_id = run_id
        connection_string: str | None = None
        try:
            config = self.get_config()
            connection_string = config.connection_string
            return self._sync(config, run_id, force=force, allow_unchanged=allow_unchanged)
        except Exception as exc:
            message = _user_error_message(exc, connection_string)
            LOGGER.warning("Cloud sync failed unexpectedly | error=%s", message)
            if connection_string:
                try:
                    self._record_status(connection_string, run_id, last_attempt_at=self._now_iso(), last_error=message)
                except Exception as record_exc:
                    LOGGER.warning("Cloud sync status not saved | error=%s", type(record_exc).__name__)
            return SyncResult(status="failed", reason="error", message=message)

    def list_snapshots(self, limit: int = 20) -> list[SnapshotInfo]:
        connection_string = self._require_connection_string()
        try:
            return self._uploader_factory(connection_string).list_snapshots(limit)
        except Exception as exc:
            message = _user_error_message(exc, connection_string)
            LOGGER.warning("Cloud sync list snapshots failed | error=%s", message)
            raise CloudSyncError(message) from None

    def download_snapshot(self, snapshot_id: int, dest_dir: Path) -> Path:
        connection_string = self._require_connection_string()
        try:
            data = self._uploader_factory(connection_string).download(snapshot_id)
        except Exception as exc:
            message = _user_error_message(exc, connection_string)
            LOGGER.warning("Cloud sync download failed | snapshot_id=%s | error=%s", snapshot_id, message)
            raise CloudSyncError(message) from None
        try:
            with ZipFile(io.BytesIO(data)) as archive:
                valid = MANIFEST_NAME in archive.namelist() and archive.testzip() is None
        except Exception:  # BadZipFile, zlib.error, EOFError, ... all mean a corrupt download
            valid = False
        if not valid:
            raise CloudSyncError("Bản sao lưu tải về bị hỏng.")
        dest_dir.mkdir(parents=True, exist_ok=True)
        output_path = dest_dir / f"cloud-backup-{snapshot_id}.zip"
        temp_path = output_path.with_name(f"{output_path.name}.part")
        temp_path.write_bytes(data)
        os.replace(temp_path, output_path)
        LOGGER.info("Cloud sync snapshot downloaded | snapshot_id=%s | path=%s", snapshot_id, output_path)
        return output_path

    def _sync(self, config: CloudSyncConfig, run_id: int, *, force: bool, allow_unchanged: bool) -> SyncResult:
        if not config.enabled:
            return SyncResult(status="skipped", reason="disabled", message="Chưa bật đồng bộ.")
        if not config.connection_string:
            return SyncResult(status="skipped", reason="not_configured", message="Chưa nhập chuỗi kết nối.")

        now = self._clock()
        last_success_at = _parse_time(config.last_success_at)
        if not force and last_success_at is not None:
            elapsed = now - last_success_at
            # A negative gap means the clock moved back; do not block syncing on it.
            if timedelta(0) <= elapsed < SYNC_INTERVAL - _SYNC_INTERVAL_TOLERANCE:
                return SyncResult(status="skipped", reason="too_soon", message="Vừa đồng bộ chưa đủ 15 phút.")

        snapshot = create_snapshot(self._snapshot_sources(), now=now)
        if "app.db" in snapshot.missing_files:
            message = "Không tìm thấy file dữ liệu app.db để đồng bộ."
            self._record_status(
                config.connection_string, run_id, last_attempt_at=now.isoformat(timespec="seconds"), last_error=message
            )
            return SyncResult(status="failed", reason="missing_db", message=message)
        if not allow_unchanged and snapshot.content_sha256 == config.last_uploaded_sha256:
            return SyncResult(
                status="skipped",
                reason="unchanged",
                message="Dữ liệu chưa thay đổi kể từ lần đồng bộ trước.",
                content_sha256=snapshot.content_sha256,
            )

        try:
            upload = self._uploader_factory(config.connection_string).upload(snapshot)
        except Exception as exc:
            message = _user_error_message(exc, config.connection_string)
            LOGGER.warning("Cloud sync upload failed | error=%s", message)
            self._record_status(
                config.connection_string, run_id, last_attempt_at=now.isoformat(timespec="seconds"), last_error=message
            )
            return SyncResult(status="failed", reason="error", message=message, content_sha256=snapshot.content_sha256)

        now_iso = now.isoformat(timespec="seconds")
        self._record_status(
            config.connection_string,
            run_id,
            last_uploaded_sha256=snapshot.content_sha256,
            last_success_at=now_iso,
            last_attempt_at=now_iso,
            last_error=None,
        )
        LOGGER.info(
            "Cloud sync uploaded | snapshot_id=%s | size_bytes=%s | deleted_old=%s",
            upload.snapshot_id,
            snapshot.size_bytes,
            upload.deleted_count,
        )
        return SyncResult(
            status="uploaded",
            message="Đã đồng bộ lên mạng.",
            snapshot_id=upload.snapshot_id,
            content_sha256=snapshot.content_sha256,
            size_bytes=snapshot.size_bytes,
            deleted_count=upload.deleted_count,
        )

    def _record_status(self, used_connection_string: str, run_id: int, **changes: object) -> None:
        with self._config_lock:
            if run_id != self._latest_run_id:
                LOGGER.info("Cloud sync result of an older run dropped | run_id=%s | latest=%s", run_id, self._latest_run_id)
                return
            config = load_config(self._config_path)
            if config.connection_string != used_connection_string:
                # The user switched target while this sync ran; its result no longer applies.
                return
            save_config(self._config_path, replace(config, **changes))

    def _require_connection_string(self) -> str:
        connection_string = self.get_config().connection_string
        if not connection_string:
            raise CloudSyncError("Chưa nhập chuỗi kết nối.")
        return connection_string

    def _snapshot_sources(self) -> Sequence[tuple[str, Path]]:
        if self._sources is not None:
            return self._sources
        from modules.attendance.db import get_attendance_db_path

        return (("app.db", self._settings.db_path), ("attendance.db", get_attendance_db_path()))

    def _now_iso(self) -> str:
        return self._clock().isoformat(timespec="seconds")


def _validate_connection_string(connection_string: str) -> None:
    from psycopg.conninfo import conninfo_to_dict

    try:
        params = conninfo_to_dict(connection_string)
    except Exception:
        raise ValueError("Chuỗi kết nối không hợp lệ.") from None
    if not params.get("host"):
        raise ValueError("Chuỗi kết nối thiếu địa chỉ máy chủ (host).")


def _user_error_message(exc: Exception, connection_string: str | None) -> str:
    if isinstance(exc, CloudSyncError):
        return sanitize_error_message(str(exc), connection_string)
    detail = sanitize_error_message(str(exc), connection_string) or type(exc).__name__
    return f"Không đồng bộ được: {detail}"


def _extract_passwords(connection_string: str) -> list[str]:
    """Both the decoded password and its raw (maybe URL-encoded) form, longest first."""
    candidates: set[str] = set()
    try:
        from psycopg.conninfo import conninfo_to_dict

        password = conninfo_to_dict(connection_string).get("password")
        if password:
            candidates.add(str(password))
    except Exception:
        pass
    match = _URL_PASSWORD_PATTERN.search(connection_string)
    if match:
        candidates.add(match.group(1))
    return sorted(candidates, key=len, reverse=True)


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.astimezone()
