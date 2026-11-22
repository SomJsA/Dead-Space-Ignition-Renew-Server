"""Transport-neutral API for the local compatibility service."""

from __future__ import annotations

from typing import Any

from .db import (
    LeaderboardStore,
    StoreError,
    normalize_title_id,
    normalize_xuid,
    normalize_value,
    normalize_value_type,
)
from .json_store import JsonLeaderboardStore
from .xam_compat import (
    MAX_ROWS,
    MAX_VIEWS,
    format_abi_summary,
    known_stats_sort_column,
    known_stats_sort_order,
)


class ApiError(ValueError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ApiError(400, "invalid_payload", f"{label} must be a JSON object")
    return value


def _integer(value: Any, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "invalid_payload", f"{label} must be an integer")
    if value < minimum or value > maximum:
        raise ApiError(
            400,
            "invalid_payload",
            f"{label} must be in the range {minimum}..{maximum}",
        )
    return value


class PrivateStatsApplication:
    """Implements the local HTTP contract over LeaderboardStore."""

    def __init__(self, store: LeaderboardStore | JsonLeaderboardStore) -> None:
        self.store = store

    def info(self) -> dict[str, Any]:
        return {
            "service": "hleig-private-stats-compat",
            "version": 1,
            "title_id": self.store.title_id,
            "local_xuid": self.store.local_xuid,
            "transport": "http-json-local-compatibility",
            "title_transport": "in-process XAM messages and enumerators",
            "title_reachable": False,
            "live_compatible": False,
            "xbox_live_auth": False,
            "tls": False,
            "persistence": self.store.persistence_backend,
            "notes": [
                "This service is not an Xbox Live replacement.",
                "The title cannot call these HTTP routes without a future XAM adapter.",
                "Semantic write/read routes mirror XSessionWriteStats and XUserReadStats.",
            ],
            "xam": format_abi_summary(),
            "summary": self.store.summary(),
        }

    def write_stats(self, payload: Any) -> dict[str, Any]:
        data = _object(payload, "payload")
        normalize_title_id(data.get("title_id", self.store.title_id), self.store.title_id)
        xuid = normalize_xuid(data.get("xuid"))
        gamertag = data.get("gamertag")
        source = data.get("source", "local")

        views = data.get("views")
        if views is None and "view_id" in data:
            views = [
                {
                    "view_id": data.get("view_id"),
                    "board_key": data.get("board_key"),
                    "values": data.get("values"),
                }
            ]
        if not isinstance(views, list) or not views:
            raise ApiError(400, "invalid_payload", "views must be a non-empty array")
        if len(views) > MAX_VIEWS:
            raise ApiError(400, "invalid_payload", f"views cannot exceed {MAX_VIEWS} entries")

        normalized_views: list[dict[str, Any]] = []
        for view_index, raw_view in enumerate(views):
            view = _object(raw_view, f"views[{view_index}]")
            view_id = _integer(view.get("view_id"), "view_id", 1, 0xFFFFFFFF)
            values = view.get("values")
            if not isinstance(values, list) or not values:
                raise ApiError(
                    400,
                    "invalid_payload",
                    f"views[{view_index}].values must be a non-empty array",
                )
            if len(values) > 64:
                raise ApiError(
                    400,
                    "invalid_payload",
                    f"views[{view_index}].values cannot exceed 64 entries",
                )
            normalized_values: list[dict[str, Any]] = []
            for value_index, raw_value in enumerate(values):
                value = _object(raw_value, f"views[{view_index}].values[{value_index}]")
                column_id = _integer(
                    value.get("column_id"),
                    f"views[{view_index}].values[{value_index}].column_id",
                    1,
                    0xFFFF,
                )
                value_type = normalize_value_type(value.get("value_type"))
                normalized = normalize_value(
                    value_type,
                    value=value.get("value"),
                    value_bits=value.get("value_bits"),
                )
                normalized_values.append({"column_id": column_id, **normalized})
            normalized_views.append(
                {
                    "view_id": view_id,
                    "board_key": view.get("board_key"),
                    "values": normalized_values,
                }
            )

        try:
            return self.store.write_views(
                xuid=xuid,
                gamertag=gamertag,
                views=normalized_views,
                source=source,
            )
        except StoreError as exc:
            raise ApiError(400, "invalid_payload", str(exc)) from exc

    def read_stats(self, payload: Any) -> dict[str, Any]:
        data = _object(payload, "payload")
        normalize_title_id(data.get("title_id", self.store.title_id), self.store.title_id)
        xuids = data.get("xuids")
        if xuids is None:
            normalized_xuids: list[str] | None = None
        else:
            if not isinstance(xuids, list) or len(xuids) > 4:
                raise ApiError(400, "invalid_payload", "xuids must be an array of at most 4 values")
            normalized_xuids = [normalize_xuid(xuid) for xuid in xuids]

        specs = data.get("specs")
        if not isinstance(specs, list) or not specs:
            raise ApiError(400, "invalid_payload", "specs must be a non-empty array")
        if len(specs) > 10:
            raise ApiError(400, "invalid_payload", "specs cannot exceed 10 entries")
        normalized_specs: list[dict[str, Any]] = []
        for spec_index, raw_spec in enumerate(specs):
            spec = _object(raw_spec, f"specs[{spec_index}]")
            view_id = _integer(spec.get("view_id"), "spec view_id", 1, 0xFFFFFFFF)
            columns = spec.get("columns")
            if not isinstance(columns, list) or not columns:
                raise ApiError(
                    400,
                    "invalid_payload",
                    f"specs[{spec_index}].columns must be a non-empty array",
                )
            if len(columns) > 64:
                raise ApiError(
                    400,
                    "invalid_payload",
                    f"specs[{spec_index}].columns cannot exceed 64 entries",
                )
            normalized_columns = [
                _integer(column, "spec column", 1, 0xFFFF) for column in columns
            ]
            known_sort_column = known_stats_sort_column(view_id)
            default_sort_column = (
                known_sort_column
                if known_sort_column in normalized_columns
                else normalized_columns[0]
            )
            sort_column_id = _integer(
                spec.get("sort_column_id", default_sort_column),
                "spec sort_column_id",
                1,
                0xFFFF,
            )
            if sort_column_id not in normalized_columns:
                raise ApiError(
                    400,
                    "invalid_payload",
                    f"specs[{spec_index}].sort_column_id must be one of its columns",
                )
            default_order = known_stats_sort_order(view_id) or "asc"
            order = spec.get("order", default_order)
            if order not in ("asc", "desc"):
                raise ApiError(
                    400,
                    "invalid_payload",
                    f"specs[{spec_index}].order must be 'asc' or 'desc'",
                )
            normalized_specs.append(
                {
                    "view_id": view_id,
                    "columns": normalized_columns,
                    "sort_column_id": sort_column_id,
                    "order": order,
                }
            )

        by_rank = data.get("by_rank", False)
        if not isinstance(by_rank, bool):
            raise ApiError(400, "invalid_payload", "by_rank must be a boolean")
        pivot = data.get("pivot", 0)
        pivot_maximum = 0xFFFFFFFF if by_rank else 0xFFFFFFFFFFFFFFFF
        if isinstance(pivot, bool) or not isinstance(pivot, int):
            raise ApiError(400, "invalid_payload", "pivot must be a non-negative integer")
        if pivot < 0 or pivot > pivot_maximum:
            raise ApiError(
                400,
                "invalid_payload",
                f"pivot must be in the range 0..{pivot_maximum}",
            )
        max_rows = _integer(data.get("max_rows", MAX_ROWS), "max_rows", 1, MAX_ROWS)
        try:
            return self.store.read_stats(
                specs=normalized_specs,
                xuids=normalized_xuids,
                by_rank=by_rank,
                pivot=pivot,
                max_rows=max_rows,
            )
        except StoreError as exc:
            raise ApiError(400, "invalid_payload", str(exc)) from exc

    def flush_stats(self, payload: Any) -> dict[str, Any]:
        data = _object(payload, "payload")
        normalize_title_id(data.get("title_id", self.store.title_id), self.store.title_id)
        xuid = normalize_xuid(data.get("xuid"))
        persistence = self.store.persistence_backend
        return {
            "status": "accepted",
            "title_id": self.store.title_id,
            "xuid": xuid,
            "persisted": True,
            "note": (
                f"Writes are synchronously committed to {persistence}; "
                "flush is a compatibility no-op."
            ),
        }

    def unlock_achievement(self, payload: Any) -> dict[str, Any]:
        data = _object(payload, "payload")
        normalize_title_id(data.get("title_id", self.store.title_id), self.store.title_id)
        try:
            return self.store.unlock_achievement(
                xuid=data.get("xuid"),
                achievement_id=data.get("achievement_id"),
                name=data.get("name"),
                source=data.get("source", "local"),
            )
        except StoreError as exc:
            raise ApiError(400, "invalid_payload", str(exc)) from exc

    def list_achievements(self, xuid: Any) -> dict[str, Any]:
        try:
            return self.store.list_achievements(xuid)
        except StoreError as exc:
            raise ApiError(400, "invalid_payload", str(exc)) from exc

    def leaderboard(
        self,
        view_id: int,
        columns: list[int],
        limit: int = MAX_ROWS,
        xuids: list[str] | None = None,
        order: str = "asc",
    ) -> dict[str, Any]:
        return self.read_stats(
            {
                "specs": [{"view_id": view_id, "columns": columns, "order": order}],
                "xuids": xuids,
                "max_rows": limit,
            }
        )

    def submit_score(self, view_id: int, payload: Any) -> dict[str, Any]:
        """Submit one local score through the explicit leaderboard REST route."""

        data = _object(payload, "payload")
        column_id = _integer(data.get("column_id", 2), "column_id", 1, 0xFFFF)
        value_type = data.get("value_type", "double")
        raw_value = data.get("score", data.get("value"))
        result = self.write_stats(
            {
                "title_id": data.get("title_id", self.store.title_id),
                "xuid": data.get("xuid"),
                "gamertag": data.get("gamertag"),
                "source": data.get("source", "local-http"),
                "views": [
                    {
                        "view_id": view_id,
                        "board_key": data.get("board_key"),
                        "values": [
                            {
                                "column_id": column_id,
                                "value_type": value_type,
                                "value": raw_value,
                            }
                        ],
                    }
                ],
            }
        )
        return {**result, "view_id": view_id}
