"""Transport-neutral model for XUserCreateStatsEnumerator parameters."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ..db import TITLE_ID
from ..xam_compat import (
    MAX_ROWS,
    MAX_VIEWS,
    known_stats_sort_column,
    known_stats_sort_order,
)
from .candidate_results import StatsSpec


@dataclass(frozen=True)
class StatsEnumeratorRequest:
    title_id: str
    by_rank: bool
    pivot: int
    row_count: int
    specs: tuple[StatsSpec, ...]

    @property
    def selector_kind(self) -> str:
        if self.by_rank:
            return "rank"
        return "xuid" if self.pivot else "start"

    @property
    def pivot_xuid(self) -> str | None:
        if self.by_rank or not self.pivot:
            return None
        return f"{self.pivot:016X}"

    def as_read_payload(self) -> dict[str, object]:
        payload_specs: list[dict[str, object]] = []
        for spec in self.specs:
            payload = spec.as_payload()
            sort_column_id = known_stats_sort_column(spec.view_id)
            sort_order = known_stats_sort_order(spec.view_id)
            if (
                sort_column_id is not None
                and sort_order is not None
                and sort_column_id in spec.columns
            ):
                payload["sort_column_id"] = sort_column_id
                payload["order"] = sort_order
            payload_specs.append(payload)
        return {
            "title_id": self.title_id,
            "by_rank": self.by_rank,
            "pivot": self.pivot,
            "max_rows": self.row_count,
            "specs": payload_specs,
        }


def build_stats_enumerator_request(
    *,
    title_id: str | int,
    by_rank: bool,
    pivot: int,
    row_count: int,
    specs: Sequence[StatsSpec],
) -> StatsEnumeratorRequest:
    if isinstance(title_id, bool):
        raise ValueError("title_id must be 0 or the 8-hex-digit title id")
    if isinstance(title_id, int):
        if title_id not in (0, int(TITLE_ID, 16)):
            raise ValueError(f"title_id must be 0 or {TITLE_ID}")
        normalized_title = TITLE_ID
    elif isinstance(title_id, str):
        raw_title = title_id.removeprefix("0x").strip().upper()
        if raw_title == "00000000":
            normalized_title = TITLE_ID
        elif raw_title == TITLE_ID:
            normalized_title = TITLE_ID
        else:
            raise ValueError(f"title_id must be 0 or {TITLE_ID}")
    else:
        raise ValueError("title_id must be 0 or the 8-hex-digit title id")

    if not isinstance(by_rank, bool):
        raise ValueError("by_rank must be a boolean")
    if isinstance(pivot, bool) or not isinstance(pivot, int) or pivot < 0:
        raise ValueError("pivot must be a non-negative integer")
    if by_rank and pivot > 0xFFFFFFFF:
        raise ValueError("rank pivot must fit in u32")
    if not by_rank and pivot > 0xFFFFFFFFFFFFFFFF:
        raise ValueError("XUID pivot must fit in u64")
    if isinstance(row_count, bool) or not isinstance(row_count, int):
        raise ValueError("row_count must be an integer")
    if row_count <= 0 or row_count > MAX_ROWS:
        raise ValueError(f"row_count must be in the range 1..{MAX_ROWS}")
    if not specs or len(specs) > MAX_VIEWS:
        raise ValueError(f"specs must contain 1..{MAX_VIEWS} entries")
    if any(not isinstance(spec, StatsSpec) for spec in specs):
        raise ValueError("specs must contain StatsSpec values")

    return StatsEnumeratorRequest(
        title_id=normalized_title,
        by_rank=by_rank,
        pivot=pivot,
        row_count=row_count,
        specs=tuple(specs),
    )
