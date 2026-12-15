from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

from core.version import APP_VERSION


MANIFEST_NAME = "manifest.json"
MANIFEST_FORMAT = 1
_SQLITE_BUSY_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True, slots=True)
class SnapshotFile:
    name: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class DatabaseSnapshot:
    zip_bytes: bytes
    content_sha256: str
    files: tuple[SnapshotFile, ...]
    missing_files: tuple[str, ...]
    created_at: str
    app_version: str

    @property
    def size_bytes(self) -> int:
        return len(self.zip_bytes)


def create_snapshot(
    sources: Sequence[tuple[str, Path]],
    *,
    work_dir: Path | None = None,
    app_version: str = APP_VERSION,
    now: datetime | None = None,
) -> DatabaseSnapshot:
    """Copy each SQLite file with the online backup API and zip the copies.

    ``content_sha256`` covers the copied database bytes only (never the zip, whose
    timestamps change every run), so unchanged data gives an unchanged hash.
    Missing source files are skipped and listed in the manifest.
    """
    created_at = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    if work_dir is not None:
        work_dir.mkdir(parents=True, exist_ok=True)

    files: list[SnapshotFile] = []
    missing_files: list[str] = []
    buffer = io.BytesIO()
    with tempfile.TemporaryDirectory(prefix="cloud-sync-", dir=work_dir) as temp_dir:
        with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
            for name, source_path in sources:
                if not source_path.exists():
                    missing_files.append(name)
                    continue
                copy_path = Path(temp_dir) / name
                _backup_sqlite_file(source_path, copy_path)
                data = copy_path.read_bytes()
                files.append(SnapshotFile(name=name, sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data)))
                archive.writestr(name, data)

            content_sha256 = compute_content_sha256(files)
            manifest = {
                "format": MANIFEST_FORMAT,
                "app_version": app_version,
                "created_at": created_at,
                "content_sha256": content_sha256,
                "files": [
                    {"name": item.name, "sha256": item.sha256, "size_bytes": item.size_bytes}
                    for item in files
                ],
                "missing_files": missing_files,
            }
            archive.writestr(MANIFEST_NAME, json.dumps(manifest, indent=2, ensure_ascii=False))

    return DatabaseSnapshot(
        zip_bytes=buffer.getvalue(),
        content_sha256=content_sha256,
        files=tuple(files),
        missing_files=tuple(missing_files),
        created_at=created_at,
        app_version=app_version,
    )


def compute_content_sha256(files: Sequence[SnapshotFile]) -> str:
    digest = hashlib.sha256()
    for item in files:
        digest.update(f"{item.name}:{item.sha256}\n".encode("utf-8"))
    return digest.hexdigest()


def _backup_sqlite_file(source_path: Path, target_path: Path) -> None:
    # sqlite3 backup takes a consistent copy even while the app holds the file open.
    source = sqlite3.connect(str(source_path), timeout=_SQLITE_BUSY_TIMEOUT_SECONDS)
    try:
        target = sqlite3.connect(str(target_path))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
