from __future__ import annotations

import base64
import ctypes
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import sys

from core.config import Settings
from core.logging import get_logger


LOGGER = get_logger(__name__)
CONFIG_FILE_NAME = "cloud_sync.json"
_DPAPI_ENTROPY = b"QuanLyHangHoa.cloud_sync.v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


@dataclass(frozen=True, slots=True)
class CloudSyncConfig:
    enabled: bool = False
    # Plaintext only in memory; repr=False keeps it out of logs and tracebacks.
    connection_string: str | None = field(default=None, repr=False)
    last_uploaded_sha256: str | None = None
    last_success_at: str | None = None
    last_attempt_at: str | None = None
    last_error: str | None = None
    # The stored DPAPI blob. Kept even when it cannot be decrypted (another Windows
    # user, a copied profile) so saving other settings never destroys it.
    connection_string_protected: str | None = field(default=None, repr=False)


def get_config_path(settings: Settings) -> Path:
    # Lives next to the database it syncs: %LOCALAPPDATA%\QuanLyHangHoa\cloud_sync.json
    # in production, and inside the temp runtime when tests override APP_DB_PATH.
    return settings.db_path.parent / CONFIG_FILE_NAME


def load_config(path: Path) -> CloudSyncConfig:
    if not path.exists():
        return CloudSyncConfig()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        LOGGER.warning("Cloud sync config is unreadable, using defaults | path=%s", path)
        return CloudSyncConfig()
    if not isinstance(data, dict):
        return CloudSyncConfig()

    connection_string: str | None = None
    protected = _optional_str(data.get("connection_string_protected"))
    if protected:
        try:
            connection_string = unprotect_text(protected)
        except (OSError, ValueError):
            LOGGER.warning("Cloud sync connection string cannot be decrypted for this Windows user | path=%s", path)

    return CloudSyncConfig(
        enabled=bool(data.get("enabled", False)),
        connection_string=connection_string,
        last_uploaded_sha256=_optional_str(data.get("last_uploaded_sha256")),
        last_success_at=_optional_str(data.get("last_success_at")),
        last_attempt_at=_optional_str(data.get("last_attempt_at")),
        last_error=_optional_str(data.get("last_error")),
        connection_string_protected=protected,
    )


def save_config(path: Path, config: CloudSyncConfig) -> None:
    data = asdict(config)
    connection_string = data.pop("connection_string")
    if connection_string:
        data["connection_string_protected"] = protect_text(connection_string)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f"{path.name}.tmp")
    temp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temp_path, path)


def protect_text(value: str) -> str:
    """Encrypt with Windows DPAPI (current user scope) and return base64."""
    return base64.b64encode(_dpapi_protect(value.encode("utf-8"))).decode("ascii")


def unprotect_text(value: str) -> str:
    try:
        encrypted = base64.b64decode(value.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValueError("Chuỗi đã mã hóa không hợp lệ.") from exc
    return _dpapi_unprotect(encrypted).decode("utf-8")


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob_from_bytes(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buffer = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer


def _dpapi_libraries() -> tuple[object, object]:
    if sys.platform != "win32":
        raise OSError("DPAPI chỉ có trên Windows.")
    return ctypes.WinDLL("crypt32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)


def _dpapi_protect(data: bytes) -> bytes:
    crypt32, kernel32 = _dpapi_libraries()
    in_blob, _in_buffer = _blob_from_bytes(data)
    entropy_blob, _entropy_buffer = _blob_from_bytes(_DPAPI_ENTROPY)
    out_blob = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    crypt32, kernel32 = _dpapi_libraries()
    in_blob, _in_buffer = _blob_from_bytes(data)
    entropy_blob, _entropy_buffer = _blob_from_bytes(_DPAPI_ENTROPY)
    out_blob = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)
