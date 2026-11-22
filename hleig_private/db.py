"""SQLite persistence for local stats and achievement compatibility data."""

from __future__ import annotations

from contextlib import contextmanager

import math
import re
import sqlite3
import struct
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .xam_compat import (
    MAX_ROWS,
    MAX_VIEWS,
    RESULT_GAMERTAG_SIZE,
    VALUE_TYPE_DOUBLE,
    VALUE_TYPE_INTEGER,
)

TITLE_ID = "58410A7B"
LOCAL_XUID = "B13EBABEBABEBABE"
MEMORY_TAG = 0xFFFFFFFF

_XUID_RE = re.compile(r"^(?:0x)?([0-9A-Fa-f]{16})$")
_TITLE_RE = re.compile(r"^(?:0x)?([0-9A-Fa-f]{8})$")
_BOARD_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SOURCE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class StoreError(ValueError):
    """Raised when local persistence input is invalid."""


def utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def normalize_xuid(value: Any) -> str:
    if isinstance(value, bool):
        raise StoreError("XUID must be a hexadecimal string")
    if isinstance(value, int):
        if value <= 0 or value > 0xFFFFFFFFFFFFFFFF:
            raise StoreError("XUID must be in the range 1..2^64-1")
        return f"{value:016X}"
    if not isinstance(value, str):
        raise StoreError("XUID must be a 16-hex-digit string")
    match = _XUID_RE.fullmatch(value.strip())
    if match is None:
        raise StoreError("XUID must be exactly 16 hexadecimal digits")
    normalized = match.group(1).upper()
    if normalized == "0000000000000000":
        raise StoreError("XUID zero is not valid")
    return normalized


def normalize_title_id(value: Any, expected: str = TITLE_ID) -> str:
    if not isinstance(value, str):
        raise StoreError("title_id must be an 8-hex-digit string")
    match = _TITLE_RE.fullmatch(value.strip())
    if match is None:
        raise StoreError("title_id must be exactly 8 hexadecimal digits")
    normalized = match.group(1).upper()
    if normalized != expected.upper():
        raise StoreError(f"unsupported title_id {normalized}; expected {expected.upper()}")
    return normalized


def normalize_gamertag(value: Any, default: str = "Local Player") -> str:
    if value is None:
        value = default
    if not isinstance(value, str):
        raise StoreError("gamertag must be text")
    value = value.strip()
    if not value:
        raise StoreError("gamertag cannot be empty")
    if any(ord(char) < 0x20 for char in value):
        raise StoreError("gamertag cannot contain control characters")
    try:
        utf8_bytes = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StoreError("gamertag cannot be encoded as UTF-8") from exc
    if len(utf8_bytes) >= RESULT_GAMERTAG_SIZE:
        raise StoreError(
            f"gamertag exceeds the {RESULT_GAMERTAG_SIZE - 1}-byte UTF-8 slot "
            "reserved before the terminating NUL"
        )
    return value


def normalize_board_key(value: Any, view_id: int) -> str:
    if value is None:
        return f"view:{view_id}"
    if not isinstance(value, str):
        raise StoreError("board_key must be text")
    value = value.strip()
    if _BOARD_RE.fullmatch(value) is None:
        raise StoreError("board_key must use 1..128 characters from [A-Za-z0-9_.:-]")
    return value


def normalize_source(value: Any) -> str:
    if value is None:
        return "local"
    if not isinstance(value, str):
        raise StoreError("source must be text")
    value = value.strip()
    if _SOURCE_RE.fullmatch(value) is None:
        raise StoreError("source must use 1..64 characters from [A-Za-z0-9_.:-]")
    return value


def normalize_value_type(value: Any) -> int:
    if value is None:
        return VALUE_TYPE_DOUBLE
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"int", "integer", "u32"}:
            return VALUE_TYPE_INTEGER
        if lowered in {"double", "float", "duration"}:
            return VALUE_TYPE_DOUBLE
    if value in (VALUE_TYPE_INTEGER, VALUE_TYPE_DOUBLE):
        return int(value)
    raise StoreError("value type must be 1/integer or 3/double")


def normalize_value(
    value_type: int,
    value: Any = None,
    value_bits: Any = None,
) -> dict[str, Any]:
    if value_type == VALUE_TYPE_INTEGER:
        if value_bits is not None:
            if isinstance(value_bits, bool):
                raise StoreError("integer value_bits must be hexadecimal text")
            if isinstance(value_bits, int):
                raw_integer = value_bits
            elif isinstance(value_bits, str):
                try:
                    raw_integer = int(value_bits.removeprefix("0x"), 16)
                except ValueError as exc:
                    raise StoreError("integer value_bits must be hexadecimal") from exc
            else:
                raise StoreError("integer value_bits must be hexadecimal text")
            if raw_integer < 0 or raw_integer > 0xFFFFFFFF:
                raise StoreError("integer value_bits must fit in u32")
        else:
            if isinstance(value, bool) or not isinstance(value, int):
                raise StoreError("integer value must be a JSON integer")
            if value < -0x80000000 or value > 0xFFFFFFFF:
                raise StoreError("integer value must fit in signed INT32 or raw u32 bits")
            raw_integer = value & 0xFFFFFFFF
        integer = struct.unpack(">i", raw_integer.to_bytes(4, "big"))[0]
        return {
            "value_type": VALUE_TYPE_INTEGER,
            "value": integer,
            "value_real": float(integer),
            "value_bits": f"{raw_integer:016X}",
        }

    if value_type != VALUE_TYPE_DOUBLE:
        raise StoreError("unsupported value type")

    if value_bits is not None:
        if isinstance(value_bits, bool):
            raise StoreError("double value_bits must be 16 hexadecimal digits")
        if isinstance(value_bits, int):
            bits = value_bits
        elif isinstance(value_bits, str):
            raw = value_bits.removeprefix("0x").strip()
            if len(raw) > 16:
                raise StoreError("double value_bits exceeds 64 bits")
            try:
                bits = int(raw, 16)
            except ValueError as exc:
                raise StoreError("double value_bits must be hexadecimal") from exc
        else:
            raise StoreError("double value_bits must be hexadecimal text")
        if bits < 0 or bits > 0xFFFFFFFFFFFFFFFF:
            raise StoreError("double value_bits must fit in u64")
        numeric = struct.unpack(">d", bits.to_bytes(8, "big"))[0]
    else:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise StoreError("double value must be a JSON number")
        numeric = float(value)
        bits = struct.unpack(">Q", struct.pack(">d", numeric))[0]

    if not math.isfinite(numeric):
        raise StoreError("double value must be finite")
    return {
        "value_type": VALUE_TYPE_DOUBLE,
        "value": numeric,
        "value_real": numeric,
        "value_bits": f"{bits:016X}",
    }


def integer_from_bits(value_bits: str) -> int:
    raw = int(value_bits.removeprefix("0x"), 16)
    if raw < 0 or raw > 0xFFFFFFFF:
        raise StoreError("integer value_bits must fit in u32")
    return struct.unpack(">i", raw.to_bytes(4, "big"))[0]


def validate_stats_pivot(by_rank: bool, pivot: int) -> None:
    if isinstance(pivot, bool) or not isinstance(pivot, int) or pivot < 0:
        raise StoreError("pivot must be a non-negative integer")
    if by_rank:
        if pivot > 0xFFFFFFFF:
            raise StoreError("rank pivot must fit in u32")
    elif pivot > 0xFFFFFFFFFFFFFFFF:
        raise StoreError("XUID pivot must fit in u64")


def slice_ranked_rows(
    rows: list[dict[str, Any]],
    by_rank: bool,
    pivot: int,
) -> list[dict[str, Any]]:
    """Apply the enumerator's rank-or-XUID pivot before row limiting."""

    validate_stats_pivot(by_rank, pivot)
    if by_rank:
        return rows[(pivot or 1) - 1 :]
    if pivot == 0:
        return rows

    pivot_xuid = f"{pivot:016X}"
    for index, row in enumerate(rows):
        if row["xuid"] == pivot_xuid:
            return rows[index:]
    return []


class LeaderboardStore:
    """SQLite-backed local stats provider.

    For a given title/view/column/XUID row, only a better value replaces the
    existing one. "Better" is lower numeric value, matching the observed Best
    Time ascending sort. Equal values keep the earlier timestamp.
    """

    persistence_backend = "sqlite"
    _read_table = "stat_values"

    def __init__(
        self,
        path: str | Path,
        title_id: str = TITLE_ID,
        local_xuid: str = LOCAL_XUID,
    ) -> None:
        self.path = Path(path)
        self.title_id = normalize_title_id(title_id)
        self.local_xuid = normalize_xuid(local_xuid)
        self._init_lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _stats_session(self, transaction: str):
        connection = self._connect()
        try:
            connection.execute(f"BEGIN {transaction}")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        with self._init_lock:
            connection = self._connect()
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS stat_values (
                        title_id TEXT NOT NULL,
                        view_id INTEGER NOT NULL,
                        board_key TEXT NOT NULL,
                        column_id INTEGER NOT NULL,
                        xuid TEXT NOT NULL,
                        gamertag TEXT NOT NULL,
                        value_type INTEGER NOT NULL CHECK (value_type IN (1, 3)),
                        value_real REAL NOT NULL,
                        value_bits TEXT NOT NULL,
                        submitted_utc TEXT NOT NULL,
                        source TEXT NOT NULL,
                        PRIMARY KEY (title_id, view_id, column_id, xuid)
                    );

                    CREATE INDEX IF NOT EXISTS stat_values_rank_idx
                    ON stat_values (title_id, view_id, column_id, value_real, submitted_utc, xuid);

                    CREATE TABLE IF NOT EXISTS achievement_unlocks (
                        title_id TEXT NOT NULL,
                        xuid TEXT NOT NULL,
                        achievement_id INTEGER NOT NULL,
                        name TEXT NOT NULL,
                        unlocked_utc TEXT NOT NULL,
                        source TEXT NOT NULL,
                        PRIMARY KEY (title_id, xuid, achievement_id)
                    );
                    """
                )
                connection.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', '1')"
                )
                connection.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('title_id', ?)",
                    (self.title_id,),
                )
                connection.commit()
            finally:
                connection.close()

    def write_views(
        self,
        xuid: Any,
        gamertag: Any,
        views: list[dict[str, Any]],
        source: Any = "local",
    ) -> dict[str, Any]:
        normalized_xuid = normalize_xuid(xuid)
        normalized_gamertag = normalize_gamertag(gamertag)
        normalized_source = normalize_source(source)
        if not views or len(views) > MAX_VIEWS:
            raise StoreError(f"views must contain 1..{MAX_VIEWS} entries")

        submitted_utc = utc_now()
        accepted_columns = 0
        improved_columns = 0
        with self._stats_session("IMMEDIATE") as connection:
            for view in views:
                view_id = view.get("view_id")
                if isinstance(view_id, bool) or not isinstance(view_id, int):
                    raise StoreError("view_id must be an integer")
                if view_id <= 0 or view_id > 0xFFFFFFFF:
                    raise StoreError("view_id must be in the range 1..2^32-1")
                board_key = normalize_board_key(view.get("board_key"), view_id)
                values = view.get("values")
                if not isinstance(values, list) or not values:
                    raise StoreError("each view must contain at least one value")
                if len(values) > 64:
                    raise StoreError("a view cannot contain more than 64 values")

                for item in values:
                    column_id = item.get("column_id")
                    if isinstance(column_id, bool) or not isinstance(column_id, int):
                        raise StoreError("column_id must be an integer")
                    if column_id <= 0 or column_id > 0xFFFF:
                        raise StoreError("column_id must be in the range 1..65535")
                    value_type = normalize_value_type(item.get("value_type"))
                    normalized_value = normalize_value(
                        value_type,
                        value=item.get("value"),
                        value_bits=item.get("value_bits"),
                    )
                    existing = connection.execute(
                        """
                        SELECT value_type, value_real, value_bits
                        FROM stat_values
                        WHERE title_id = ? AND view_id = ? AND column_id = ? AND xuid = ?
                        """,
                        (self.title_id, view_id, column_id, normalized_xuid),
                    ).fetchone()
                    if existing is not None and existing["value_type"] != value_type:
                        raise StoreError(
                            "a view/column cannot change numeric type for the same XUID"
                        )
                    accepted_columns += 1
                    if existing is not None:
                        existing_numeric = (
                            float(integer_from_bits(existing["value_bits"]))
                            if existing["value_type"] == VALUE_TYPE_INTEGER
                            else float(existing["value_real"])
                        )
                        if existing_numeric <= float(normalized_value["value_real"]):
                            continue
                    connection.execute(
                        """
                        INSERT INTO stat_values(
                            title_id, view_id, board_key, column_id, xuid, gamertag,
                            value_type, value_real, value_bits, submitted_utc, source
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(title_id, view_id, column_id, xuid) DO UPDATE SET
                            board_key = excluded.board_key,
                            gamertag = excluded.gamertag,
                            value_type = excluded.value_type,
                            value_real = excluded.value_real,
                            value_bits = excluded.value_bits,
                            submitted_utc = excluded.submitted_utc,
                            source = excluded.source
                        """,
                        (
                            self.title_id,
                            view_id,
                            board_key,
                            column_id,
                            normalized_xuid,
                            normalized_gamertag,
                            value_type,
                            normalized_value["value_real"],
                            normalized_value["value_bits"],
                            submitted_utc,
                            normalized_source,
                        ),
                    )
                    improved_columns += 1

        return {
            "status": "accepted",
            "title_id": self.title_id,
            "xuid": normalized_xuid,
            "gamertag": normalized_gamertag,
            "accepted_columns": accepted_columns,
            "improved_columns": improved_columns,
            "submitted_utc": submitted_utc,
        }

    def read_stats(
        self,
        specs: list[dict[str, Any]],
        xuids: list[Any] | None = None,
        by_rank: bool = False,
        pivot: int = 0,
        max_rows: int = MAX_ROWS,
    ) -> dict[str, Any]:
        if not specs or len(specs) > 10:
            raise StoreError("specs must contain 1..10 entries")
        if isinstance(max_rows, bool) or not isinstance(max_rows, int):
            raise StoreError("max_rows must be an integer")
        if max_rows <= 0 or max_rows > MAX_ROWS:
            raise StoreError(f"max_rows must be in the range 1..{MAX_ROWS}")
        if not isinstance(by_rank, bool):
            raise StoreError("by_rank must be a boolean")
        validate_stats_pivot(by_rank, pivot)

        normalized_xuids = {normalize_xuid(xuid) for xuid in (xuids or [])}
        response_views: list[dict[str, Any]] = []
        with self._stats_session("DEFERRED") as connection:
            for spec in specs:
                view_id = spec.get("view_id")
                columns = spec.get("columns")
                if isinstance(view_id, bool) or not isinstance(view_id, int):
                    raise StoreError("spec view_id must be an integer")
                if view_id <= 0 or view_id > 0xFFFFFFFF:
                    raise StoreError("spec view_id must be in the range 1..2^32-1")
                if not isinstance(columns, list) or not columns:
                    raise StoreError("each spec must request at least one column")
                if len(columns) > 64:
                    raise StoreError("each spec cannot request more than 64 columns")
                normalized_columns: list[int] = []
                for column in columns:
                    if isinstance(column, bool) or not isinstance(column, int):
                        raise StoreError("spec columns must be integers")
                    if column <= 0 or column > 0xFFFF:
                        raise StoreError("spec column must be in the range 1..65535")
                    normalized_columns.append(column)
                if len(set(normalized_columns)) != len(normalized_columns):
                    raise StoreError("spec columns cannot contain duplicates")
                sort_column_id = spec.get(
                    "sort_column_id",
                    normalized_columns[0],
                )
                if isinstance(sort_column_id, bool) or not isinstance(
                    sort_column_id,
                    int,
                ):
                    raise StoreError("spec sort_column_id must be an integer")
                if sort_column_id not in normalized_columns:
                    raise StoreError(
                        "spec sort_column_id must be one of its requested columns"
                    )
                order = spec.get("order", "asc")
                if order not in ("asc", "desc"):
                    raise StoreError("spec order must be 'asc' or 'desc'")

                placeholders = ",".join("?" for _ in normalized_columns)
                rows = connection.execute(
                    f"""
                    SELECT board_key, column_id, xuid, gamertag, value_type, value_real,
                           value_bits, submitted_utc
                    FROM {self._read_table}
                    WHERE title_id = ? AND view_id = ? AND column_id IN ({placeholders})
                    ORDER BY xuid ASC, submitted_utc ASC, column_id ASC
                    """,
                    (self.title_id, view_id, *normalized_columns),
                ).fetchall()

                grouped: dict[str, dict[str, Any]] = {}
                for row in rows:
                    item = grouped.setdefault(
                        row["xuid"],
                        {
                            "xuid": row["xuid"],
                            "gamertag": row["gamertag"],
                            "board_key": row["board_key"],
                            "submitted_utc": row["submitted_utc"],
                            "values": {},
                            "value_times": {},
                        },
                    )
                    item["values"][row["column_id"]] = {
                        "column_id": row["column_id"],
                        "value_type": row["value_type"],
                        "value": (
                            integer_from_bits(row["value_bits"])
                            if row["value_type"] == VALUE_TYPE_INTEGER
                            else float(row["value_real"])
                        ),
                        "value_bits": row["value_bits"],
                    }
                    item["value_times"][row["column_id"]] = row["submitted_utc"]

                primary_column = sort_column_id
                snapshot_rows = [
                    item for item in grouped.values() if primary_column in item["values"]
                ]
                snapshot_rows.sort(
                    key=lambda item: (
                        float(item["values"][primary_column]["value"])
                        * (-1.0 if order == "desc" else 1.0),
                        item["value_times"][primary_column],
                        int(item["xuid"], 16),
                    )
                )
                for rank, item in enumerate(snapshot_rows, start=1):
                    item["rank"] = rank
                    item["submitted_utc"] = item["value_times"][primary_column]
                    item.pop("value_times", None)
                    item["values"] = [
                        item["values"][column]
                        for column in normalized_columns
                        if column in item["values"]
                    ]

                total_rows = len(snapshot_rows)
                snapshot_rows = slice_ranked_rows(snapshot_rows, by_rank, pivot)
                if normalized_xuids:
                    snapshot_rows = [
                        item for item in snapshot_rows if item["xuid"] in normalized_xuids
                    ]
                snapshot_rows = snapshot_rows[:max_rows]
                response_views.append(
                    {
                        "view_id": view_id,
                        "columns": normalized_columns,
                        "sort_column_id": sort_column_id,
                        "order": order,
                        "total_rows": total_rows,
                        "rows": snapshot_rows,
                    }
                )

        return {
            "title_id": self.title_id,
            "by_rank": by_rank,
            "pivot": pivot,
            "max_rows": max_rows,
            "views": response_views,
        }

    def unlock_achievement(
        self,
        xuid: Any,
        achievement_id: Any,
        name: Any = None,
        source: Any = "local",
    ) -> dict[str, Any]:
        normalized_xuid = normalize_xuid(xuid)
        if isinstance(achievement_id, bool) or not isinstance(achievement_id, int):
            raise StoreError("achievement_id must be an integer")
        if achievement_id <= 0 or achievement_id > 0xFFFFFFFF:
            raise StoreError("achievement_id must be in the range 1..2^32-1")
        if name is None:
            normalized_name = f"Achievement {achievement_id:08X}"
        else:
            if not isinstance(name, str) or not name.strip():
                raise StoreError("achievement name must be non-empty text")
            normalized_name = name.strip()[:128]
        normalized_source = normalize_source(source)
        unlocked_utc = utc_now()

        connection = self._connect()
        try:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO achievement_unlocks(
                    title_id, xuid, achievement_id, name, unlocked_utc, source
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    self.title_id,
                    normalized_xuid,
                    achievement_id,
                    normalized_name,
                    unlocked_utc,
                    normalized_source,
                ),
            )
            connection.commit()
            row = connection.execute(
                """
                SELECT achievement_id, name, unlocked_utc, source
                FROM achievement_unlocks
                WHERE title_id = ? AND xuid = ? AND achievement_id = ?
                """,
                (self.title_id, normalized_xuid, achievement_id),
            ).fetchone()
        finally:
            connection.close()

        return {
            "status": "unlocked",
            "already_unlocked": cursor.rowcount == 0,
            "title_id": self.title_id,
            "xuid": normalized_xuid,
            "achievement_id": row["achievement_id"],
            "name": row["name"],
            "unlocked_utc": row["unlocked_utc"],
            "source": row["source"],
        }

    def list_achievements(self, xuid: Any) -> dict[str, Any]:
        normalized_xuid = normalize_xuid(xuid)
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT achievement_id, name, unlocked_utc, source
                FROM achievement_unlocks
                WHERE title_id = ? AND xuid = ?
                ORDER BY achievement_id
                """,
                (self.title_id, normalized_xuid),
            ).fetchall()
        finally:
            connection.close()
        return {
            "title_id": self.title_id,
            "xuid": normalized_xuid,
            "achievements": [dict(row) for row in rows],
        }

    def summary(self) -> dict[str, Any]:
        connection = self._connect()
        try:
            stat_count = connection.execute(
                "SELECT COUNT(*) FROM stat_values WHERE title_id = ?", (self.title_id,)
            ).fetchone()[0]
            achievement_count = connection.execute(
                "SELECT COUNT(*) FROM achievement_unlocks WHERE title_id = ?",
                (self.title_id,),
            ).fetchone()[0]
        finally:
            connection.close()
        return {
            "title_id": self.title_id,
            "stat_value_rows": stat_count,
            "achievement_unlocks": achievement_count,
        }
