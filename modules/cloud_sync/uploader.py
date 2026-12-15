from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
import re
from typing import Any

from modules.cloud_sync.snapshot import DatabaseSnapshot


SCHEMA_NAME = "desktop_sync"
CONNECT_TIMEOUT_SECONDS = 10
# Neon's pooler rejects the "options" startup parameter, so the timeout is set per
# transaction. Together with TCP keepalives it stops a dead link from hanging a sync.
STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = '60s'"
_KEEPALIVE_OPTIONS = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10}
_SSL_MODES_WITHOUT_ENCRYPTION = {"disable", "allow", "prefer"}
HOURLY_WINDOW = timedelta(hours=24)
DAILY_KEEP_DAYS = 30
_INSUFFICIENT_PRIVILEGE_SQLSTATE = "42501"
_SCHEMA_NAME_PATTERN = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class CloudSyncError(Exception):
    """Error whose message is safe to show to the user (Vietnamese, no secrets)."""


@dataclass(frozen=True, slots=True)
class SnapshotInfo:
    id: int
    created_at: datetime
    app_version: str
    content_sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class UploadResult:
    snapshot_id: int
    created_at: datetime
    deleted_count: int


def select_snapshots_to_delete(
    rows: Iterable[tuple[int, datetime]],
    now: datetime,
    *,
    tz: tzinfo | None = None,
) -> list[int]:
    """Return ids to delete under the retention policy.

    Keep, per local hour, the newest snapshot of the last 24 hours, plus the newest
    snapshot of each local day for the last 30 days (today included). Delete the rest.
    ``tz`` is the local timezone used for hour/day buckets (``None`` = system local).
    """
    hourly_cutoff = now - HOURLY_WINDOW
    first_daily_date = now.astimezone(tz).date() - timedelta(days=DAILY_KEEP_DAYS - 1)
    newest_per_hour: dict[tuple[date, int], tuple[datetime, int]] = {}
    newest_per_day: dict[date, tuple[datetime, int]] = {}
    all_ids: list[int] = []
    for snapshot_id, created_at in rows:
        all_ids.append(snapshot_id)
        candidate = (created_at, snapshot_id)
        local_created_at = created_at.astimezone(tz)
        if created_at > hourly_cutoff:
            hour_key = (local_created_at.date(), local_created_at.hour)
            if hour_key not in newest_per_hour or candidate > newest_per_hour[hour_key]:
                newest_per_hour[hour_key] = candidate
        day_key = local_created_at.date()
        if day_key >= first_daily_date:
            if day_key not in newest_per_day or candidate > newest_per_day[day_key]:
                newest_per_day[day_key] = candidate

    keep_ids = {snapshot_id for _created_at, snapshot_id in newest_per_hour.values()}
    keep_ids.update(snapshot_id for _created_at, snapshot_id in newest_per_day.values())
    return sorted(snapshot_id for snapshot_id in all_ids if snapshot_id not in keep_ids)


class SnapshotUploader:
    def __init__(
        self,
        connection_string: str,
        *,
        schema: str = SCHEMA_NAME,
        connect: Callable[..., Any] | None = None,
    ) -> None:
        if not _SCHEMA_NAME_PATTERN.match(schema):
            raise ValueError(f"Tên schema không hợp lệ: {schema}")
        self._connection_string = connection_string
        self._schema = schema
        self._table = f"{schema}.snapshots"
        self._connect_factory = connect

    def upload(self, snapshot: DatabaseSnapshot) -> UploadResult:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(STATEMENT_TIMEOUT_SQL)
                if not self._table_exists(cursor):
                    self._create_table(cursor)
                cursor.execute(
                    f"INSERT INTO {self._table} (app_version, content_sha256, size_bytes, content) "
                    "VALUES (%s, %s, %s, %b) RETURNING id, created_at",
                    (snapshot.app_version, snapshot.content_sha256, snapshot.size_bytes, snapshot.zip_bytes),
                )
                snapshot_id, created_at = cursor.fetchone()
                cursor.execute(f"SELECT id, created_at FROM {self._table}")
                delete_ids = select_snapshots_to_delete(cursor.fetchall(), created_at)
                if delete_ids:
                    cursor.execute(f"DELETE FROM {self._table} WHERE id = ANY(%s)", (delete_ids,))
        # Leaving the connection block commits the INSERT and the cleanup together.
        return UploadResult(snapshot_id=int(snapshot_id), created_at=created_at, deleted_count=len(delete_ids))

    def list_snapshots(self, limit: int = 20) -> list[SnapshotInfo]:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(STATEMENT_TIMEOUT_SQL)
                if not self._table_exists(cursor):
                    return []
                cursor.execute(
                    f"SELECT id, created_at, app_version, content_sha256, size_bytes FROM {self._table} "
                    "ORDER BY created_at DESC, id DESC LIMIT %s",
                    (limit,),
                )
                return [
                    SnapshotInfo(
                        id=int(row[0]),
                        created_at=row[1],
                        app_version=str(row[2]),
                        content_sha256=str(row[3]),
                        size_bytes=int(row[4]),
                    )
                    for row in cursor.fetchall()
                ]

    def download(self, snapshot_id: int) -> bytes:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(STATEMENT_TIMEOUT_SQL)
                if not self._table_exists(cursor):
                    raise CloudSyncError("Chưa có bản sao lưu nào trên máy chủ.")
                cursor.execute(f"SELECT content FROM {self._table} WHERE id = %s", (snapshot_id,))
                row = cursor.fetchone()
        if row is None:
            raise CloudSyncError(f"Không tìm thấy bản sao lưu #{snapshot_id} trên máy chủ.")
        return bytes(row[0])

    def _connect(self) -> Any:
        connect = self._connect_factory
        if connect is None:
            import psycopg

            connect = psycopg.connect
        return connect(self._connection_string, **_connect_options(self._connection_string))

    def _table_exists(self, cursor: Any) -> bool:
        cursor.execute("SELECT to_regclass(%s)", (self._table,))
        row = cursor.fetchone()
        return row is not None and row[0] is not None

    def _create_table(self, cursor: Any) -> None:
        # Only reached when the table is missing: the production role has DML rights only.
        try:
            cursor.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            cursor.execute(
                f"CREATE TABLE IF NOT EXISTS {self._table} ("
                "id bigserial PRIMARY KEY, "
                "created_at timestamptz NOT NULL DEFAULT now(), "
                "app_version text NOT NULL, "
                "content_sha256 text NOT NULL, "
                "size_bytes integer NOT NULL, "
                "content bytea NOT NULL)"
            )
            cursor.execute(
                f"CREATE INDEX IF NOT EXISTS snapshots_created_at_idx ON {self._table} (created_at DESC)"
            )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == _INSUFFICIENT_PRIVILEGE_SQLSTATE:
                raise CloudSyncError("Chưa có bảng đồng bộ trên máy chủ, liên hệ người cài đặt.") from None
            raise


def _connect_options(connection_string: str) -> dict[str, object]:
    """Extra libpq parameters; sslmode/channel_binding only fill in what the URL omits."""
    from psycopg.conninfo import conninfo_to_dict

    params = conninfo_to_dict(connection_string)
    options: dict[str, object] = {"connect_timeout": CONNECT_TIMEOUT_SECONDS, **_KEEPALIVE_OPTIONS}
    sslmode = str(params.get("sslmode") or "require")
    if "sslmode" not in params:
        options["sslmode"] = sslmode
    # Channel binding needs TLS; adding it to an explicitly unencrypted URL would fail.
    if "channel_binding" not in params and sslmode not in _SSL_MODES_WITHOUT_ENCRYPTION:
        options["channel_binding"] = "require"
    return options
