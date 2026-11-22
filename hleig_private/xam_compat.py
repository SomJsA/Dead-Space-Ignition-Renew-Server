"""Parsers for the title-facing XAM stats ABI.

The title does not expose a title-owned HTTP endpoint. It sends XAM messages
and uses XAM enumerators. These helpers describe the byte layouts verified in
docs/ANDROID_LEADERBOARD_SERVER_RE_20261118.md so a future in-process adapter
can forward semantic data without repeating the earlier 20-byte ABI mistake.

Guest pointers are decoded as integers only. This module never dereferences
guest memory.
"""

from __future__ import annotations

import struct
from typing import Any

READ_STATS_MESSAGE = 0x000B0021
WRITE_STATS_MESSAGE = 0x000B0025
FLUSH_STATS_MESSAGE = 0x000B0026

READ_REQUEST_SIZE = 28
WRITE_REQUEST_SIZE = 24
STATS_SPEC_SIZE = 136
STATS_SPEC_MAX_COLUMNS = 64
WRITE_VIEW_HEADER_SIZE = 12
WRITE_COLUMN_SIZE = 48
RESULT_HEADER_SIZE = 8
RESULT_VIEW_SIZE = 16
# Consumer stride. The generated title's 2664-byte capacity calculation uses
# larger 52/28 values as an upper bound; it is not the wire layout.
RESULT_ROW_SIZE = 48
RESULT_COLUMN_SIZE = 24
RESULT_CAPACITY_ROW_SIZE = 52
RESULT_CAPACITY_COLUMN_SIZE = 28
RESULT_GAMERTAG_SIZE = 16
MAX_VIEWS = 10
MAX_ROWS = 100

VALUE_TYPE_INTEGER = 1
VALUE_TYPE_DOUBLE = 3

# ArcadeInfo.xml directly identifies view 64's Best Time key as column 2,
# Double, ascending. This is a view sort fact only; the four UI categories
# still do not have a proven selector mapping.
KNOWN_STATS_VIEW_SORT_COLUMNS = {64: 2}
KNOWN_STATS_VIEW_SORT_ORDERS = {64: "asc"}


class XamCompatibilityError(ValueError):
    """Raised when a byte sequence does not match the observed XAM layout."""


def known_stats_sort_column(view_id: int) -> int | None:
    return KNOWN_STATS_VIEW_SORT_COLUMNS.get(view_id)


def known_stats_sort_order(view_id: int) -> str | None:
    return KNOWN_STATS_VIEW_SORT_ORDERS.get(view_id)


def _require_size(data: bytes, required: int, label: str) -> None:
    if len(data) < required:
        raise XamCompatibilityError(f"{label} needs {required} bytes, got {len(data)}")


def _u32_be(data: bytes, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def _u64_be(data: bytes, offset: int) -> int:
    return struct.unpack_from(">Q", data, offset)[0]


def parse_read_stats_request(data: bytes) -> dict[str, Any]:
    """Parse the observed 28-byte XUserReadStats request."""

    if len(data) != READ_REQUEST_SIZE:
        raise XamCompatibilityError(
            f"XUserReadStats request must be {READ_REQUEST_SIZE} bytes, got {len(data)}"
        )
    return {
        "message": READ_STATS_MESSAGE,
        "title_id": _u32_be(data, 0),
        "xuid_count": _u32_be(data, 4),
        "xuid_array_ptr": _u32_be(data, 8),
        "spec_count": _u32_be(data, 12),
        "specs_ptr": _u32_be(data, 16),
        "results_size": _u32_be(data, 20),
        "results_ptr": _u32_be(data, 24),
    }


def parse_write_stats_request(data: bytes) -> dict[str, Any]:
    """Parse the aligned 24-byte write/flush request used by the title."""

    if len(data) != WRITE_REQUEST_SIZE:
        raise XamCompatibilityError(
            f"XSessionWriteStats request must be {WRITE_REQUEST_SIZE} bytes, got {len(data)}"
        )
    return {
        "session_object_ptr": _u32_be(data, 0),
        "padding": _u32_be(data, 4),
        "xuid": _u64_be(data, 8),
        "num_views": _u32_be(data, 16),
        "views_ptr": _u32_be(data, 20),
    }


def parse_stats_spec(data: bytes, offset: int = 0) -> dict[str, Any]:
    """Parse one 136-byte X_USER_STAT spec record."""

    _require_size(data[offset:], STATS_SPEC_SIZE, "stats spec")
    view_id = _u32_be(data, offset)
    column_count = _u32_be(data, offset + 4)
    if column_count > STATS_SPEC_MAX_COLUMNS:
        raise XamCompatibilityError(
            f"stats spec has {column_count} columns, maximum is {STATS_SPEC_MAX_COLUMNS}"
        )
    columns = [
        struct.unpack_from(">H", data, offset + 8 + index * 2)[0]
        for index in range(column_count)
    ]
    return {"view_id": view_id, "columns": columns}


def parse_stats_specs(data: bytes, count: int) -> list[dict[str, Any]]:
    """Parse ``count`` consecutive 136-byte stats specs."""

    if count < 0:
        raise XamCompatibilityError("spec count cannot be negative")
    required = count * STATS_SPEC_SIZE
    if len(data) != required:
        raise XamCompatibilityError(
            f"{count} stats specs must be {required} bytes, got {len(data)}"
        )
    return [parse_stats_spec(data, index * STATS_SPEC_SIZE) for index in range(count)]


def parse_write_view_header(data: bytes, offset: int = 0) -> dict[str, Any]:
    """Parse one 12-byte view header used by XSessionWriteStats."""

    _require_size(data[offset:], WRITE_VIEW_HEADER_SIZE, "write view header")
    return {
        "view_id": _u32_be(data, offset),
        "column_count": _u32_be(data, offset + 4),
        "columns_ptr": _u32_be(data, offset + 8),
    }


def parse_write_column(data: bytes, offset: int = 0) -> dict[str, Any]:
    """Parse one 48-byte column record used by XSessionWriteStats."""

    _require_size(data[offset:], WRITE_COLUMN_SIZE, "write column")
    column_id = _u32_be(data, offset)
    value_type = data[offset + 8]
    if value_type == VALUE_TYPE_INTEGER:
        raw_value = _u32_be(data, offset + 16)
        value = struct.unpack(">i", data[offset + 16 : offset + 20])[0]
        value_bits = f"{raw_value:016X}"
    elif value_type == VALUE_TYPE_DOUBLE:
        bits = _u64_be(data, offset + 16)
        value_bits = f"{bits:016X}"
        value = struct.unpack(">d", data[offset + 16 : offset + 24])[0]
    else:
        value = None
        value_bits = data[offset + 16 : offset + 24].hex().upper()
    return {
        "column_id": column_id,
        "value_type": value_type,
        "value": value,
        "value_bits": value_bits,
    }


def format_abi_summary() -> dict[str, Any]:
    """Return the non-secret ABI facts exposed by the local service."""

    return {
        "read_message": f"0x{READ_STATS_MESSAGE:08X}",
        "write_message": f"0x{WRITE_STATS_MESSAGE:08X}",
        "flush_message": f"0x{FLUSH_STATS_MESSAGE:08X}",
        "read_request_size": READ_REQUEST_SIZE,
        "write_request_size": WRITE_REQUEST_SIZE,
        "stats_spec_size": STATS_SPEC_SIZE,
        "write_view_header_size": WRITE_VIEW_HEADER_SIZE,
        "write_column_size": WRITE_COLUMN_SIZE,
        "result_layout_status": "consumer-layout-disassembly",
        "result_size_contract": "verified-generated-title-capacity-arithmetic",
        "result_capacity_formula": (
            "8 + 16 * views + 52 * rows + 28 * columns * rows"
        ),
        "result_encoded_formula": (
            "8 + 16 * views + 48 * rows + 24 * columns * rows"
        ),
        "result_field_offsets": "generated-consumer-disassembly",
        "producer_capture_evidence": "not-present",
        "known_view_sort": {
            "view_id": 64,
            "column_id": 2,
            "order": "asc",
            "evidence": "ArcadeInfo.xml column 2 Double Ascending",
        },
        "wire_valid": False,
    }
