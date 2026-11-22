"""Opt-in encoder for the game's XAM stats result buffer contract.

The generated title code computes a result-capacity upper bound as::

    8 + 16 * views + 52 * rows + 28 * columns * rows

The title consumer itself advances by 48-byte rows and 24-byte columns. The
larger 52/28 arithmetic is retained as a buffer-size bound. A same-process
capture is still required before treating producer bytes as wire-valid.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any, Sequence

from ..xam_compat import (
    MAX_ROWS,
    MAX_VIEWS,
    RESULT_CAPACITY_COLUMN_SIZE,
    RESULT_CAPACITY_ROW_SIZE,
    RESULT_COLUMN_SIZE,
    RESULT_GAMERTAG_SIZE,
    RESULT_HEADER_SIZE,
    RESULT_ROW_SIZE,
    RESULT_VIEW_SIZE,
    STATS_SPEC_MAX_COLUMNS,
)
from .models import CandidateResultsError

TITLE_RESULT_CAPACITY = 2664
CANDIDATE_LAYOUT_ID = "hleig-xam-stats-game-v3"
CANDIDATE_LAYOUT_STATUS = "consumer-layout-candidate"
TITLE_CAPACITY_FORMULA = "8 + 16 * views + 52 * rows + 28 * columns * rows"
ENCODED_SIZE_FORMULA = "8 + 16 * views + 48 * rows + 24 * columns * rows"


@dataclass(frozen=True)
class StatsSpec:
    view_id: int
    columns: tuple[int, ...]

    def as_payload(self) -> dict[str, Any]:
        return {"view_id": self.view_id, "columns": list(self.columns)}


@dataclass(frozen=True)
class CandidateEncoding:
    layout_id: str
    layout_status: str
    data: bytes
    required_size: int
    row_counts: tuple[int, ...]


def candidate_layout_manifest() -> dict[str, Any]:
    return {
        "layout_id": CANDIDATE_LAYOUT_ID,
        "layout_status": CANDIDATE_LAYOUT_STATUS,
        "wire_valid": False,
        "size_contract_evidence": "verified-generated-title-capacity-arithmetic",
        "field_offset_evidence": "generated-consumer-disassembly",
        "gamertag_encoding_evidence": "unresolved-unverified",
        "consumer_capture_evidence": "not-present",
        "source": (
            "generated/default/ds_ignition_recomp.23.cpp "
            "(sub_8214CB10) and XUSER_STATS_* headers"
        ),
        "title_capacity": TITLE_RESULT_CAPACITY,
        "title_capacity_formula": TITLE_CAPACITY_FORMULA,
        "encoded_size_formula": ENCODED_SIZE_FORMULA,
        "capacity_row_size": RESULT_CAPACITY_ROW_SIZE,
        "capacity_column_size": RESULT_CAPACITY_COLUMN_SIZE,
        "sizes": {
            "results_header": RESULT_HEADER_SIZE,
            "view_header": RESULT_VIEW_SIZE,
            "row_header": RESULT_ROW_SIZE,
            "column_record": RESULT_COLUMN_SIZE,
            "gamertag_slot": RESULT_GAMERTAG_SIZE,
        },
        "big_endian": True,
        "pointer_base": "guest results buffer address",
        "view_payload_order": (
            "contiguous rows for the view followed by one trailing column block per row"
        ),
        "row_offsets": {
            "xuid": 0,
            "rank": 8,
            "padding_12": 12,
            "rating": 16,
            "gamertag": 24,
            "column_count": 40,
            "columns_pointer": 44,
        },
        "column_offsets": {
            "column_id": 0,
            "column_id_width": 2,
            "padding_after_id": 2,
            "value_type": 8,
            "padding_after_type": 9,
            "value_bits": 16,
        },
        "residual_risk": (
            "The generated consumer advances by 48/24 records and uses the "
            "documented field offsets; the 2664-byte capacity calculation uses "
            "52/28 only as an upper bound. No non-empty producer buffer has been "
            "captured yet, and 8-bit gamertag text encoding remains unvalidated."
        ),
    }


def _u32(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CandidateResultsError(f"{label} must be an integer")
    if value < 0 or value > 0xFFFFFFFF:
        raise CandidateResultsError(f"{label} must fit in u32")
    return value


def _xuid(value: Any) -> int:
    if isinstance(value, bool):
        raise CandidateResultsError("row xuid must be 16-hex-digit text")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        raw = value.removeprefix("0x").strip()
        if len(raw) != 16:
            raise CandidateResultsError("row xuid must be exactly 16 hexadecimal digits")
        try:
            parsed = int(raw, 16)
        except ValueError as exc:
            raise CandidateResultsError("row xuid must be hexadecimal text") from exc
    else:
        raise CandidateResultsError("row xuid must be 16-hex-digit text")
    if parsed <= 0 or parsed > 0xFFFFFFFFFFFFFFFF:
        raise CandidateResultsError("row xuid must be non-zero and fit in u64")
    return parsed


def _u64(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CandidateResultsError(f"{label} must be an integer")
    if value < 0 or value > 0xFFFFFFFFFFFFFFFF:
        raise CandidateResultsError(f"{label} must fit in u64")
    return value


def _write_u32(buffer: bytearray, offset: int, value: int) -> None:
    struct.pack_into(">I", buffer, offset, value)


def _write_u16(buffer: bytearray, offset: int, value: int) -> None:
    struct.pack_into(">H", buffer, offset, value)


def _write_u64(buffer: bytearray, offset: int, value: int) -> None:
    struct.pack_into(">Q", buffer, offset, value)


@dataclass(frozen=True)
class _EncodedRow:
    xuid: int
    rank: int
    gamertag: bytes
    values: dict[int, tuple[int, int]]


@dataclass(frozen=True)
class _EncodedView:
    view_id: int
    total_rows: int
    columns: tuple[int, ...]
    rows: tuple[_EncodedRow, ...]


def _normalize_response(
    response: dict[str, Any],
    specs: Sequence[StatsSpec],
) -> list[_EncodedView]:
    if not isinstance(response, dict):
        raise CandidateResultsError("read response must be an object")
    raw_views = response.get("views")
    if not isinstance(raw_views, list) or len(raw_views) != len(specs):
        raise CandidateResultsError("read response must contain one view per stats spec")

    encoded_views: list[_EncodedView] = []
    for view_index, (raw_view, spec) in enumerate(zip(raw_views, specs)):
        if not isinstance(raw_view, dict):
            raise CandidateResultsError(f"views[{view_index}] must be an object")
        view_id = _u32(raw_view.get("view_id"), f"views[{view_index}].view_id")
        if view_id != spec.view_id:
            raise CandidateResultsError(
                f"views[{view_index}] id {view_id} does not match spec {spec.view_id}"
            )

        raw_rows = raw_view.get("rows")
        if not isinstance(raw_rows, list) or len(raw_rows) > MAX_ROWS:
            raise CandidateResultsError(
                f"views[{view_index}].rows must be a list of at most {MAX_ROWS} rows"
            )
        total_rows = _u32(
            raw_view.get("total_rows", len(raw_rows)),
            f"views[{view_index}].total_rows",
        )
        if total_rows < len(raw_rows):
            raise CandidateResultsError(
                f"views[{view_index}].total_rows cannot be smaller than its row list"
            )

        rows: list[_EncodedRow] = []
        for row_index, raw_row in enumerate(raw_rows):
            if not isinstance(raw_row, dict):
                raise CandidateResultsError(
                    f"views[{view_index}].rows[{row_index}] must be an object"
                )
            rank = _u32(
                raw_row.get("rank"),
                f"views[{view_index}].rows[{row_index}].rank",
            )
            if rank == 0:
                raise CandidateResultsError("row rank must be one-based")
            gamertag = raw_row.get("gamertag")
            if not isinstance(gamertag, str):
                raise CandidateResultsError("row gamertag must be text")
            try:
                gamertag_bytes = gamertag.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise CandidateResultsError("row gamertag cannot be encoded as UTF-8") from exc
            if b"\x00" in gamertag_bytes:
                raise CandidateResultsError("row gamertag cannot contain NUL")
            if any(byte >= 0x80 for byte in gamertag_bytes):
                raise CandidateResultsError(
                    "non-ASCII gamertag encoding is not validated"
                )
            if len(gamertag_bytes) >= RESULT_GAMERTAG_SIZE:
                raise CandidateResultsError(
                    f"row gamertag exceeds {RESULT_GAMERTAG_SIZE - 1} UTF-8 bytes"
                )

            raw_values = raw_row.get("values")
            if not isinstance(raw_values, list):
                raise CandidateResultsError("row values must be a list")
            values: dict[int, tuple[int, int]] = {}
            for raw_value in raw_values:
                if not isinstance(raw_value, dict):
                    raise CandidateResultsError("row value must be an object")
                column_id = _u32(raw_value.get("column_id"), "row value column_id")
                if not column_id or column_id in values:
                    raise CandidateResultsError("row value columns must be unique and non-zero")
                value_type = _u32(raw_value.get("value_type"), "row value type")
                if value_type not in (1, 3):
                    raise CandidateResultsError("row value type must be 1 or 3")
                value_bits = raw_value.get("value_bits")
                if not isinstance(value_bits, str):
                    raise CandidateResultsError("row value_bits must be 16-hex-digit text")
                raw_bits = value_bits.removeprefix("0x").strip()
                if len(raw_bits) != 16:
                    raise CandidateResultsError("row value_bits must be 16-hex-digit text")
                try:
                    bits = int(raw_bits, 16)
                except ValueError as exc:
                    raise CandidateResultsError("row value_bits must be hexadecimal") from exc
                if bits < 0 or bits > 0xFFFFFFFFFFFFFFFF:
                    raise CandidateResultsError("row value_bits must fit in u64")
                values[column_id] = (value_type, bits)

            rows.append(
                _EncodedRow(
                    xuid=_xuid(raw_row.get("xuid")),
                    rank=rank,
                    gamertag=gamertag_bytes,
                    values=values,
                )
            )
        encoded_views.append(
            _EncodedView(
                view_id=view_id,
                total_rows=total_rows,
                columns=tuple(spec.columns),
                rows=tuple(rows),
            )
        )
    return encoded_views


class CandidateResultsEncoder:
    """Encode semantic rank rows into the historical candidate envelope."""

    def __init__(self, capacity: int = TITLE_RESULT_CAPACITY) -> None:
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity <= 0:
            raise ValueError("capacity must be a positive integer")
        self.capacity = capacity

    def encode(
        self,
        response: dict[str, Any],
        specs: Sequence[StatsSpec],
        guest_buffer_address: int,
        capacity: int | None = None,
    ) -> CandidateEncoding:
        if not specs:
            raise CandidateResultsError("at least one stats spec is required")
        if len(specs) > MAX_VIEWS:
            raise CandidateResultsError(f"at most {MAX_VIEWS} stats specs are supported")
        for index, spec in enumerate(specs):
            if not isinstance(spec, StatsSpec):
                raise CandidateResultsError(f"specs[{index}] must be a StatsSpec")
            view_id = _u32(spec.view_id, f"specs[{index}].view_id")
            if view_id == 0:
                raise CandidateResultsError(f"specs[{index}].view_id cannot be zero")
            if not 1 <= len(spec.columns) <= STATS_SPEC_MAX_COLUMNS:
                raise CandidateResultsError(
                    f"specs[{index}] must contain 1..{STATS_SPEC_MAX_COLUMNS} columns"
                )
            if len(set(spec.columns)) != len(spec.columns):
                raise CandidateResultsError(f"specs[{index}] columns must be unique")
            if any(
                isinstance(column, bool)
                or not isinstance(column, int)
                or column <= 0
                or column > 0xFFFF
                for column in spec.columns
            ):
                raise CandidateResultsError(
                    f"specs[{index}] columns must be u16 ids in 1..65535"
                )
        base = _u32(guest_buffer_address, "guest_buffer_address")
        effective_capacity = self.capacity if capacity is None else capacity
        if (
            isinstance(effective_capacity, bool)
            or not isinstance(effective_capacity, int)
            or effective_capacity <= 0
        ):
            raise CandidateResultsError("result capacity must be a positive integer")

        views = _normalize_response(response, specs)
        fixed_size = RESULT_HEADER_SIZE + len(views) * RESULT_VIEW_SIZE
        if effective_capacity < fixed_size:
            raise CandidateResultsError(
                f"result capacity {effective_capacity} cannot hold {fixed_size} bytes of headers",
                required_size=fixed_size,
            )

        output_capacity = min(effective_capacity, TITLE_RESULT_CAPACITY)
        if output_capacity < fixed_size:
            raise CandidateResultsError(
                f"candidate layout needs {fixed_size} bytes for headers",
                required_size=fixed_size,
            )
        row_sizes = [
            RESULT_ROW_SIZE + len(view.columns) * RESULT_COLUMN_SIZE
            for view in views
        ]
        largest_row = max(row_sizes)
        safe_rows = min(MAX_ROWS, (output_capacity - fixed_size) // largest_row)
        limited_views = [
            _EncodedView(
                view_id=view.view_id,
                total_rows=view.total_rows,
                columns=view.columns,
                rows=view.rows[:safe_rows],
            )
            for view in views
        ]
        required_size = fixed_size + sum(
            len(view.rows)
            * (RESULT_ROW_SIZE + len(view.columns) * RESULT_COLUMN_SIZE)
            for view in limited_views
        )
        if required_size > effective_capacity:
            raise CandidateResultsError(
                f"candidate result needs {required_size} bytes, capacity is {effective_capacity}",
                required_size=required_size,
            )
        if base + required_size > 0x100000000:
            raise CandidateResultsError(
                "candidate result pointers would overflow the 32-bit guest address space",
                required_size=required_size,
            )

        buffer = bytearray(required_size)
        _write_u32(buffer, 0, len(limited_views))
        _write_u32(buffer, 4, base + RESULT_HEADER_SIZE)
        tail_offset = fixed_size
        view_offset = RESULT_HEADER_SIZE
        for view in limited_views:
            rows_offset = tail_offset
            columns_base_offset = rows_offset + len(view.rows) * RESULT_ROW_SIZE
            _write_u32(buffer, view_offset, view.view_id)
            _write_u32(buffer, view_offset + 4, view.total_rows)
            _write_u32(buffer, view_offset + 8, len(view.rows))
            _write_u32(buffer, view_offset + 12, base + rows_offset)

            for row_index, row in enumerate(view.rows):
                row_offset = rows_offset + row_index * RESULT_ROW_SIZE
                columns_offset = columns_base_offset + row_index * (
                    len(view.columns) * RESULT_COLUMN_SIZE
                )
                _write_u64(buffer, row_offset, row.xuid)
                _write_u32(buffer, row_offset + 8, row.rank)
                # +12 padding and +16 rating stay neutral for this rank path.
                buffer[
                    row_offset + 24 : row_offset + 24 + len(row.gamertag)
                ] = row.gamertag
                _write_u32(buffer, row_offset + 40, len(view.columns))
                _write_u32(buffer, row_offset + 44, base + columns_offset)

                for column_index, column_id in enumerate(view.columns):
                    column_offset = (
                        columns_offset + column_index * RESULT_COLUMN_SIZE
                    )
                    value_type, value_bits = row.values.get(column_id, (0, 0))
                    _write_u16(buffer, column_offset, column_id)
                    buffer[column_offset + 8] = value_type
                    _write_u64(buffer, column_offset + 16, value_bits)

            tail_offset += len(view.rows) * (
                    RESULT_ROW_SIZE + len(view.columns) * RESULT_COLUMN_SIZE
                )
            view_offset += RESULT_VIEW_SIZE

        return CandidateEncoding(
            layout_id=CANDIDATE_LAYOUT_ID,
            layout_status=CANDIDATE_LAYOUT_STATUS,
            data=bytes(buffer),
            required_size=required_size,
            row_counts=tuple(len(view.rows) for view in limited_views),
        )
