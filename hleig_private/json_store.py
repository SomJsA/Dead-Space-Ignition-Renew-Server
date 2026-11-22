"""In-memory leaderboard storage with atomic JSON persistence."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from .db import (
    LOCAL_XUID,
    TITLE_ID,
    StoreError,
    integer_from_bits,
    normalize_board_key,
    normalize_gamertag,
    normalize_source,
    normalize_title_id,
    normalize_value,
    normalize_value_type,
    normalize_xuid,
    slice_ranked_rows,
    utc_now,
    validate_stats_pivot,
)
from .xam_compat import MAX_ROWS, MAX_VIEWS, VALUE_TYPE_INTEGER

SCHEMA_VERSION = 1
MAX_STORE_BYTES = 16 * 1024 * 1024


class JsonLeaderboardStore:
    """Store stats in memory and persist a complete snapshot atomically.

    The public surface intentionally matches the subset of ``LeaderboardStore``
    used by ``PrivateStatsApplication``. Every mutation is protected by an
    ``RLock`` and is committed with same-directory temporary-file replacement.
    """

    persistence_backend = "json"

    def __init__(
        self,
        path: str | Path,
        title_id: str = TITLE_ID,
        local_xuid: str = LOCAL_XUID,
    ) -> None:
        self.path = Path(path)
        self.title_id = normalize_title_id(title_id)
        self.local_xuid = normalize_xuid(local_xuid)
        self._lock = threading.RLock()
        self._stat_values: dict[tuple[int, int, str], dict[str, Any]] = {}
        self._achievements: dict[tuple[str, int], dict[str, Any]] = {}
        self._created_utc = utc_now()

        if self.path.exists():
            self._load()
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._commit(
                {},
                {},
                updated_utc=self._created_utc,
                created_utc=self._created_utc,
            )

    @staticmethod
    def _u32(value: Any, label: str, minimum: int = 1) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise StoreError(f"{label} must be an integer")
        if value < minimum or value > 0xFFFFFFFF:
            raise StoreError(f"{label} must be in the range {minimum}..2^32-1")
        return value

    def _load(self) -> None:
        if self.path.stat().st_size > MAX_STORE_BYTES:
            raise StoreError(f"JSON store exceeds {MAX_STORE_BYTES} bytes")
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StoreError(f"cannot load JSON store {self.path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise StoreError("JSON store root must be an object")
        if payload.get("schema_version") != SCHEMA_VERSION:
            raise StoreError(f"unsupported JSON store schema {payload.get('schema_version')!r}")
        if normalize_title_id(payload.get("title_id")) != self.title_id:
            raise StoreError("JSON store title_id does not match the configured title")
        if normalize_xuid(payload.get("local_xuid")) != self.local_xuid:
            raise StoreError("JSON store local_xuid does not match the configured identity")

        created_utc = payload.get("created_utc")
        if not isinstance(created_utc, str) or not created_utc:
            raise StoreError("JSON store created_utc must be non-empty text")

        raw_stats = payload.get("stat_values")
        if not isinstance(raw_stats, list):
            raise StoreError("JSON store stat_values must be an array")
        stats: dict[tuple[int, int, str], dict[str, Any]] = {}
        for index, raw in enumerate(raw_stats):
            if not isinstance(raw, dict):
                raise StoreError(f"stat_values[{index}] must be an object")
            view_id = self._u32(raw.get("view_id"), f"stat_values[{index}].view_id")
            column_id = self._u32(raw.get("column_id"), f"stat_values[{index}].column_id")
            xuid = normalize_xuid(raw.get("xuid"))
            value_type = normalize_value_type(raw.get("value_type"))
            normalized_value = normalize_value(
                value_type,
                value=raw.get("value"),
                value_bits=raw.get("value_bits"),
            )
            item = {
                "view_id": view_id,
                "board_key": normalize_board_key(raw.get("board_key"), view_id),
                "column_id": column_id,
                "xuid": xuid,
                "gamertag": normalize_gamertag(raw.get("gamertag")),
                "value_type": value_type,
                "value": normalized_value["value"],
                "value_real": normalized_value["value_real"],
                "value_bits": normalized_value["value_bits"],
                "submitted_utc": self._timestamp(
                    raw.get("submitted_utc"),
                    f"stat_values[{index}].submitted_utc",
                ),
                "source": normalize_source(raw.get("source")),
            }
            key = (view_id, column_id, xuid)
            if key in stats:
                raise StoreError(f"duplicate stat key at stat_values[{index}]")
            stats[key] = item

        raw_achievements = payload.get("achievement_unlocks")
        if not isinstance(raw_achievements, list):
            raise StoreError("JSON store achievement_unlocks must be an array")
        achievements: dict[tuple[str, int], dict[str, Any]] = {}
        for index, raw in enumerate(raw_achievements):
            if not isinstance(raw, dict):
                raise StoreError(f"achievement_unlocks[{index}] must be an object")
            xuid = normalize_xuid(raw.get("xuid"))
            achievement_id = self._u32(
                raw.get("achievement_id"),
                f"achievement_unlocks[{index}].achievement_id",
            )
            name = raw.get("name")
            if not isinstance(name, str) or not name.strip():
                raise StoreError(f"achievement_unlocks[{index}].name must be non-empty text")
            item = {
                "xuid": xuid,
                "achievement_id": achievement_id,
                "name": name.strip()[:128],
                "unlocked_utc": self._timestamp(
                    raw.get("unlocked_utc"),
                    f"achievement_unlocks[{index}].unlocked_utc",
                ),
                "source": normalize_source(raw.get("source")),
            }
            key = (xuid, achievement_id)
            if key in achievements:
                raise StoreError(f"duplicate achievement key at achievement_unlocks[{index}]")
            achievements[key] = item

        self._stat_values = stats
        self._achievements = achievements
        self._created_utc = created_utc

    @staticmethod
    def _timestamp(value: Any, label: str) -> str:
        if not isinstance(value, str) or not value:
            raise StoreError(f"{label} must be non-empty text")
        return value

    def _payload(
        self,
        stats: dict[tuple[int, int, str], dict[str, Any]],
        achievements: dict[tuple[str, int], dict[str, Any]],
        *,
        created_utc: str,
        updated_utc: str,
    ) -> dict[str, Any]:
        stat_values = [
            dict(item)
            for _, item in sorted(
                stats.items(),
                key=lambda pair: (pair[0][0], pair[0][1], int(pair[0][2], 16)),
            )
        ]
        achievement_unlocks = [
            dict(item)
            for _, item in sorted(
                achievements.items(),
                key=lambda pair: (int(pair[0][0], 16), pair[0][1]),
            )
        ]
        return {
            "schema_version": SCHEMA_VERSION,
            "title_id": self.title_id,
            "local_xuid": self.local_xuid,
            "created_utc": created_utc,
            "updated_utc": updated_utc,
            "stat_values": stat_values,
            "achievement_unlocks": achievement_unlocks,
        }

    def _write_atomic(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        encoded = (
            json.dumps(
                payload,
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        if len(encoded) > MAX_STORE_BYTES:
            raise StoreError(
                f"JSON store snapshot is {len(encoded)} bytes; "
                f"load limit is {MAX_STORE_BYTES}"
            )
        try:
            with temporary.open("wb") as output:
                output.write(encoded)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
            if os.name != "nt":
                directory_fd = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    def _commit(
        self,
        stats: dict[tuple[int, int, str], dict[str, Any]],
        achievements: dict[tuple[str, int], dict[str, Any]],
        *,
        updated_utc: str,
        created_utc: str | None = None,
    ) -> None:
        created = self._created_utc if created_utc is None else created_utc
        payload = self._payload(
            stats,
            achievements,
            created_utc=created,
            updated_utc=updated_utc,
        )
        self._write_atomic(payload)
        self._stat_values = stats
        self._achievements = achievements
        self._created_utc = created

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
        with self._lock:
            stats = dict(self._stat_values)
            for view in views:
                view_id = self._u32(view.get("view_id"), "view_id")
                board_key = normalize_board_key(view.get("board_key"), view_id)
                values = view.get("values")
                if not isinstance(values, list) or not values:
                    raise StoreError("each view must contain at least one value")
                if len(values) > 64:
                    raise StoreError("a view cannot contain more than 64 values")

                for item in values:
                    if not isinstance(item, dict):
                        raise StoreError("view values must be objects")
                    column_id = self._u32(item.get("column_id"), "column_id")
                    value_type = normalize_value_type(item.get("value_type"))
                    normalized_value = normalize_value(
                        value_type,
                        value=item.get("value"),
                        value_bits=item.get("value_bits"),
                    )
                    key = (view_id, column_id, normalized_xuid)
                    existing = stats.get(key)
                    if existing is not None and existing["value_type"] != value_type:
                        raise StoreError(
                            "a view/column cannot change numeric type for the same XUID"
                        )
                    accepted_columns += 1
                    if existing is not None and float(existing["value_real"]) <= float(
                        normalized_value["value_real"]
                    ):
                        continue
                    stats[key] = {
                        "view_id": view_id,
                        "board_key": board_key,
                        "column_id": column_id,
                        "xuid": normalized_xuid,
                        "gamertag": normalized_gamertag,
                        "value_type": value_type,
                        "value": normalized_value["value"],
                        "value_real": normalized_value["value_real"],
                        "value_bits": normalized_value["value_bits"],
                        "submitted_utc": submitted_utc,
                        "source": normalized_source,
                    }
                    improved_columns += 1

            if improved_columns:
                self._commit(
                    stats,
                    dict(self._achievements),
                    updated_utc=submitted_utc,
                )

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
        normalized_xuids = {normalize_xuid(value) for value in (xuids or [])}

        with self._lock:
            snapshot = [dict(item) for item in self._stat_values.values()]

        response_views: list[dict[str, Any]] = []
        for spec in specs:
            if not isinstance(spec, dict):
                raise StoreError("stats specs must be objects")
            view_id = self._u32(spec.get("view_id"), "spec view_id")
            columns = spec.get("columns")
            if not isinstance(columns, list) or not columns:
                raise StoreError("each spec must request at least one column")
            if len(columns) > 64:
                raise StoreError("each spec cannot request more than 64 columns")
            normalized_columns = [self._u32(value, "spec column") for value in columns]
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

            grouped: dict[str, dict[str, Any]] = {}
            requested = set(normalized_columns)
            for item in snapshot:
                if item["view_id"] != view_id or item["column_id"] not in requested:
                    continue
                row = grouped.setdefault(
                    item["xuid"],
                    {
                        "xuid": item["xuid"],
                        "gamertag": item["gamertag"],
                        "board_key": item["board_key"],
                        "submitted_utc": item["submitted_utc"],
                        "values": {},
                        "value_times": {},
                    },
                )
                row["values"][item["column_id"]] = {
                    "column_id": item["column_id"],
                    "value_type": item["value_type"],
                    "value": (
                        integer_from_bits(item["value_bits"])
                        if item["value_type"] == VALUE_TYPE_INTEGER
                        else float(item["value_real"])
                    ),
                    "value_bits": item["value_bits"],
                }
                row["value_times"][item["column_id"]] = item["submitted_utc"]

            primary_column = sort_column_id
            ranked = [item for item in grouped.values() if primary_column in item["values"]]
            ranked.sort(
                key=lambda item: (
                    float(item["values"][primary_column]["value"])
                    * (-1.0 if order == "desc" else 1.0),
                    item["value_times"][primary_column],
                    int(item["xuid"], 16),
                )
            )
            for rank, item in enumerate(ranked, start=1):
                item["rank"] = rank
                item["submitted_utc"] = item["value_times"][primary_column]
                item.pop("value_times", None)
                item["values"] = [
                    item["values"][column]
                    for column in normalized_columns
                    if column in item["values"]
                ]

            total_rows = len(ranked)
            ranked = slice_ranked_rows(ranked, by_rank, pivot)
            if normalized_xuids:
                ranked = [item for item in ranked if item["xuid"] in normalized_xuids]
            ranked = ranked[:max_rows]
            response_views.append(
                {
                    "view_id": view_id,
                    "columns": normalized_columns,
                    "sort_column_id": sort_column_id,
                    "order": order,
                    "total_rows": total_rows,
                    "rows": ranked,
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
        normalized_id = self._u32(achievement_id, "achievement_id")
        normalized_name = (
            f"Achievement {normalized_id:08X}"
            if name is None
            else (name.strip()[:128] if isinstance(name, str) and name.strip() else None)
        )
        if normalized_name is None:
            raise StoreError("achievement name must be non-empty text")
        normalized_source = normalize_source(source)
        unlocked_utc = utc_now()

        with self._lock:
            achievements = dict(self._achievements)
            key = (normalized_xuid, normalized_id)
            already_unlocked = key in achievements
            if not already_unlocked:
                achievements[key] = {
                    "xuid": normalized_xuid,
                    "achievement_id": normalized_id,
                    "name": normalized_name,
                    "unlocked_utc": unlocked_utc,
                    "source": normalized_source,
                }
                self._commit(
                    dict(self._stat_values),
                    achievements,
                    updated_utc=unlocked_utc,
                )
            item = achievements[key]

        return {
            "status": "unlocked",
            "already_unlocked": already_unlocked,
            "title_id": self.title_id,
            **item,
        }

    def list_achievements(self, xuid: Any) -> dict[str, Any]:
        normalized_xuid = normalize_xuid(xuid)
        with self._lock:
            items = [
                dict(item)
                for (item_xuid, _), item in sorted(
                    self._achievements.items(),
                    key=lambda pair: pair[0][1],
                )
                if item_xuid == normalized_xuid
            ]
        return {
            "title_id": self.title_id,
            "xuid": normalized_xuid,
            "achievements": [
                {
                    "achievement_id": item["achievement_id"],
                    "name": item["name"],
                    "unlocked_utc": item["unlocked_utc"],
                    "source": item["source"],
                }
                for item in items
            ],
        }

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "title_id": self.title_id,
                "stat_value_rows": len(self._stat_values),
                "achievement_unlocks": len(self._achievements),
            }
