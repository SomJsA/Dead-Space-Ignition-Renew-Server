"""Test-only semantic adapter for the title's XAM stats messages."""

from __future__ import annotations

import hashlib
import math
import re
import struct
from dataclasses import dataclass, field
from typing import Any

from ..db import TITLE_ID, normalize_gamertag
from ..xam_compat import (
    FLUSH_STATS_MESSAGE,
    READ_STATS_MESSAGE,
    STATS_SPEC_SIZE,
    WRITE_STATS_MESSAGE,
    WRITE_VIEW_HEADER_SIZE,
    WRITE_COLUMN_SIZE,
    XamCompatibilityError,
    parse_read_stats_request,
    parse_stats_spec,
    parse_write_column,
    parse_write_stats_request,
    parse_write_view_header,
)
from .candidate_results import (
    CANDIDATE_LAYOUT_ID,
    TITLE_RESULT_CAPACITY,
    CandidateResultsEncoder,
    CandidateResultsError,
    StatsSpec,
)
from .models import (
    XAM_STATS_APP,
    AdapterResult,
    AdapterStatus,
    BackendError,
    BackendFailureKind,
    CaptureEvent,
    CaptureSink,
    GuestMemory,
    GuestMemoryError,
    StatsBackend,
    status_for_backend_failure,
    utc_now_text,
)

_XUID_RE = re.compile(r"^[0-9A-F]{16}$")
_TITLE_ID_INT = int(TITLE_ID, 16)


@dataclass
class _Outcome:
    result: AdapterResult
    semantic_request: dict[str, Any] | None = None
    semantic_response: dict[str, Any] | None = None
    memory_ranges: list[dict[str, Any]] = field(default_factory=list)
    candidate_layout: str | None = None
    candidate_result_hex: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


def _xuid_text(value: int, label: str) -> str:
    if value <= 0 or value > 0xFFFFFFFFFFFFFFFF:
        raise XamCompatibilityError(f"{label} must be non-zero and fit in u64")
    return f"{value:016X}"


def _title_text(value: int) -> str:
    if value not in (0, _TITLE_ID_INT):
        raise XamCompatibilityError(
            f"unsupported title id {value:08X}; expected 00000000 or {TITLE_ID}"
        )
    return TITLE_ID


def _u32_capture_address(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > 0xFFFFFFFF:
        raise ValueError(f"{label} must fit in u32")
    return value


class XamStatsAdapter:
    """Translate title XAM stats messages into strict private-service calls.

    This class has no ReXGlue dependency. A test-only in-process hook supplies
    guest memory and the stats backend. Candidate result encoding is disabled by
    default and must be enabled explicitly after capture validation.
    """

    def __init__(
        self,
        backend: StatsBackend,
        local_xuid: str,
        *,
        local_gamertag: str | None = None,
        enable_candidate_result_layout: bool = False,
        result_capacity: int = TITLE_RESULT_CAPACITY,
        capture_sink: CaptureSink | None = None,
    ) -> None:
        normalized_xuid = local_xuid.removeprefix("0x").upper()
        if _XUID_RE.fullmatch(normalized_xuid) is None or int(normalized_xuid, 16) == 0:
            raise ValueError("local_xuid must be one non-zero 64-bit hexadecimal value")
        if (
            isinstance(result_capacity, bool)
            or not isinstance(result_capacity, int)
            or result_capacity <= 0
        ):
            raise ValueError("result_capacity must be positive")
        self.backend = backend
        self.local_xuid = normalized_xuid
        self.local_gamertag = (
            None if local_gamertag is None else normalize_gamertag(local_gamertag)
        )
        self.enable_candidate_result_layout = enable_candidate_result_layout
        self.result_capacity = result_capacity
        self.capture_sink = capture_sink
        self.candidate_encoder = CandidateResultsEncoder(result_capacity)
        self.capture_errors: list[str] = []

    def dispatch(
        self,
        app: int,
        message: int,
        request: bytes,
        memory: GuestMemory,
        *,
        request_address: int | None = None,
        overlapped_address: int | None = None,
    ) -> AdapterResult:
        raw_request = bytes(request)
        request_kind = {
            READ_STATS_MESSAGE: "XUserReadStats",
            WRITE_STATS_MESSAGE: "XSessionWriteStats",
            FLUSH_STATS_MESSAGE: "XSessionFlushStats",
        }.get(message, "unknown")

        if app != XAM_STATS_APP:
            outcome = self._invalid(
                "XMsg app must be 0x000000FB for these stats messages",
                request_kind,
            )
        elif message == READ_STATS_MESSAGE:
            outcome = self._dispatch_read(raw_request, memory)
        elif message == WRITE_STATS_MESSAGE:
            outcome = self._dispatch_write(raw_request, memory)
        elif message == FLUSH_STATS_MESSAGE:
            outcome = self._dispatch_flush(raw_request)
        else:
            outcome = self._invalid(
                f"unsupported XAM stats message 0x{message:08X}",
                request_kind,
            )

        if request_address is not None:
            outcome.details["request_address"] = _u32_capture_address(
                request_address,
                "request_address",
            )
        if overlapped_address is not None:
            outcome.details["overlapped_address"] = _u32_capture_address(
                overlapped_address,
                "overlapped_address",
            )
        self._record_capture(
            request_kind=request_kind,
            app=app,
            message=message,
            request=raw_request,
            outcome=outcome,
        )
        return outcome.result

    def _dispatch_read(self, request: bytes, memory: GuestMemory) -> _Outcome:
        ranges: list[dict[str, Any]] = []
        try:
            parsed = parse_read_stats_request(request)
            title_id = _title_text(parsed["title_id"])
            xuid_count = parsed["xuid_count"]
            if xuid_count > 4:
                raise XamCompatibilityError("XUserReadStats accepts at most four XUIDs")
            spec_count = parsed["spec_count"]
            if spec_count <= 0 or spec_count > 10:
                raise XamCompatibilityError("XUserReadStats needs 1..10 stats specs")
            results_size = parsed["results_size"]
            results_ptr = parsed["results_ptr"]
            if results_size <= 0 or results_ptr == 0:
                raise XamCompatibilityError("XUserReadStats needs a non-empty result buffer")
            if results_size > self.result_capacity:
                results_size = self.result_capacity

            if xuid_count:
                raw_xuids = self._read_guest(
                    memory,
                    parsed["xuid_array_ptr"],
                    xuid_count * 8,
                    "xuid array",
                    ranges,
                )
                xuids = [
                    _xuid_text(struct.unpack_from(">Q", raw_xuids, index * 8)[0], "xuid")
                    for index in range(xuid_count)
                ]
            else:
                xuids = [self.local_xuid]

            raw_specs = self._read_guest(
                memory,
                parsed["specs_ptr"],
                spec_count * STATS_SPEC_SIZE,
                "stats specs",
                ranges,
            )
            specs: list[StatsSpec] = []
            for spec_index in range(spec_count):
                parsed_spec = parse_stats_spec(
                    raw_specs,
                    spec_index * STATS_SPEC_SIZE,
                )
                view_id = parsed_spec["view_id"]
                columns = tuple(parsed_spec["columns"])
                if view_id == 0:
                    raise XamCompatibilityError("stats spec view id cannot be zero")
                if not columns or any(column == 0 for column in columns):
                    raise XamCompatibilityError("stats spec needs non-zero column ids")
                if len(set(columns)) != len(columns):
                    raise XamCompatibilityError("stats spec columns cannot contain duplicates")
                specs.append(StatsSpec(view_id=view_id, columns=columns))

            semantic_request = {
                "title_id": title_id,
                "xuids": xuids,
                "specs": [spec.as_payload() for spec in specs],
                "by_rank": False,
                "pivot": 0,
                "max_rows": 100,
            }
            if not self.enable_candidate_result_layout:
                return _Outcome(
                    result=AdapterResult(
                        status=AdapterStatus.CANDIDATE_LAYOUT_DISABLED,
                        message=(
                            "candidate XAM result layout is disabled; "
                            "no success result was fabricated"
                        ),
                        request_kind="XUserReadStats",
                    ),
                    semantic_request=semantic_request,
                    memory_ranges=ranges,
                    details={
                        "overlapped_completion_result": "fail_closed",
                        "candidate_layout": CANDIDATE_LAYOUT_ID,
                    },
                )

            response = self._call_backend(
                self.backend.read_stats,
                semantic_request,
                "read",
            )
            try:
                encoded = self.candidate_encoder.encode(
                    response,
                    specs,
                    results_ptr,
                    results_size,
                )
            except CandidateResultsError as exc:
                status = (
                    AdapterStatus.INSUFFICIENT_BUFFER
                    if exc.required_size and exc.required_size > results_size
                    else AdapterStatus.BACKEND_PROTOCOL_ERROR
                )
                return _Outcome(
                    result=AdapterResult(
                        status=status,
                        message=exc.message,
                        request_kind="XUserReadStats",
                        required_size=exc.required_size,
                    ),
                    semantic_request=semantic_request,
                    semantic_response=response,
                    memory_ranges=ranges,
                    candidate_layout=CANDIDATE_LAYOUT_ID,
                    details={
                        "overlapped_completion_result": "fail_closed",
                        "candidate_layout": CANDIDATE_LAYOUT_ID,
                    },
                )

            try:
                memory.write(results_ptr, encoded.data)
            except Exception as exc:
                raise GuestMemoryError(
                    f"cannot write candidate results at 0x{results_ptr:08X}: {exc}"
                ) from exc
            ranges.append(
                {
                    "label": "candidate results write",
                    "address": results_ptr,
                    "size": len(encoded.data),
                    "sha256": hashlib.sha256(encoded.data).hexdigest(),
                }
            )
            return _Outcome(
                result=AdapterResult(
                    status=AdapterStatus.SUCCESS,
                    message=(
                        "candidate XAM results encoded and written; "
                        "wire compatibility remains unverified"
                    ),
                    request_kind="XUserReadStats",
                    bytes_written=len(encoded.data),
                    required_size=encoded.required_size,
                ),
                semantic_request=semantic_request,
                semantic_response=response,
                memory_ranges=ranges,
                candidate_layout=encoded.layout_id,
                candidate_result_hex=encoded.data.hex().upper(),
                details={
                    "overlapped_completion_result": "success",
                    "candidate_layout": encoded.layout_id,
                    "candidate_layout_status": encoded.layout_status,
                    "row_counts": list(encoded.row_counts),
                },
            )
        except XamCompatibilityError as exc:
            return _Outcome(
                result=AdapterResult(
                    status=AdapterStatus.INVALID_REQUEST,
                    message=exc.message if hasattr(exc, "message") else str(exc),
                    request_kind="XUserReadStats",
                ),
                memory_ranges=ranges,
            )
        except GuestMemoryError as exc:
            return _Outcome(
                result=AdapterResult(
                    status=AdapterStatus.INVALID_REQUEST,
                    message=str(exc),
                    request_kind="XUserReadStats",
                ),
                memory_ranges=ranges,
            )
        except BackendError as exc:
            return _Outcome(
                result=AdapterResult(
                    status=status_for_backend_failure(exc.kind),
                    message=exc.message,
                    request_kind="XUserReadStats",
                ),
                semantic_request=locals().get("semantic_request"),
                memory_ranges=ranges,
                details={
                    "overlapped_completion_result": "fail_closed",
                    "backend_failure_kind": exc.kind.value,
                },
            )

    def _dispatch_write(self, request: bytes, memory: GuestMemory) -> _Outcome:
        ranges: list[dict[str, Any]] = []
        try:
            parsed = parse_write_stats_request(request)
            xuid = _xuid_text(parsed["xuid"], "write xuid")
            num_views = parsed["num_views"]
            if num_views > 10:
                raise XamCompatibilityError("XSessionWriteStats accepts at most ten views")
            if num_views and parsed["views_ptr"] == 0:
                raise XamCompatibilityError("XSessionWriteStats views pointer cannot be zero")

            semantic_views: list[dict[str, Any]] = []
            if num_views:
                raw_views = self._read_guest(
                    memory,
                    parsed["views_ptr"],
                    num_views * WRITE_VIEW_HEADER_SIZE,
                    "write view headers",
                    ranges,
                )
                for view_index in range(num_views):
                    view_header = parse_write_view_header(
                        raw_views,
                        view_index * WRITE_VIEW_HEADER_SIZE,
                    )
                    view_id = view_header["view_id"]
                    column_count = view_header["column_count"]
                    columns_ptr = view_header["columns_ptr"]
                    if view_id == 0:
                        raise XamCompatibilityError("write view id cannot be zero")
                    if column_count <= 0 or column_count > 64:
                        raise XamCompatibilityError("write view needs 1..64 columns")
                    if columns_ptr == 0:
                        raise XamCompatibilityError("write view columns pointer cannot be zero")
                    raw_columns = self._read_guest(
                        memory,
                        columns_ptr,
                        column_count * WRITE_COLUMN_SIZE,
                        f"write view[{view_index}] columns",
                        ranges,
                    )
                    values: list[dict[str, Any]] = []
                    seen_columns: set[int] = set()
                    for column_index in range(column_count):
                        parsed_column = parse_write_column(
                            raw_columns,
                            column_index * WRITE_COLUMN_SIZE,
                        )
                        column_id = parsed_column["column_id"]
                        value_type = parsed_column["value_type"]
                        if column_id == 0:
                            raise XamCompatibilityError("write column id cannot be zero")
                        if column_id in seen_columns:
                            raise XamCompatibilityError(
                                "write view columns cannot contain duplicates"
                            )
                        if value_type not in (1, 3):
                            raise XamCompatibilityError(
                                "write column type must be 1/integer or 3/double"
                            )
                        if value_type == 3 and not math.isfinite(parsed_column["value"]):
                            raise XamCompatibilityError(
                                "write double column must contain a finite value"
                            )
                        seen_columns.add(column_id)
                        values.append(
                            {
                                "column_id": column_id,
                                "value_type": value_type,
                                "value": parsed_column["value"],
                                "value_bits": parsed_column["value_bits"],
                            }
                        )
                    semantic_views.append(
                        {
                            "view_id": view_id,
                            "values": values,
                        }
                    )

            semantic_request = {
                "title_id": TITLE_ID,
                "xuid": xuid,
                "views": semantic_views,
            }
            if xuid == self.local_xuid and self.local_gamertag is not None:
                semantic_request["gamertag"] = self.local_gamertag
            if num_views == 0:
                return _Outcome(
                    result=AdapterResult(
                        status=AdapterStatus.NO_OP,
                        message="XSessionWriteStats carried zero views; historical no-op preserved",
                        request_kind="XSessionWriteStats",
                    ),
                    semantic_request=semantic_request,
                    memory_ranges=ranges,
                    details={
                        "overlapped_completion_result": "success",
                        "no_op_reason": "zero_views",
                    },
                )

            response = self._call_backend(
                self.backend.write_stats,
                semantic_request,
                "write",
            )
            self._validate_write_response(response, xuid)
            return _Outcome(
                result=AdapterResult(
                    status=AdapterStatus.SUCCESS,
                    message="XSessionWriteStats persisted by the private stats service",
                    request_kind="XSessionWriteStats",
                ),
                semantic_request=semantic_request,
                semantic_response=response,
                memory_ranges=ranges,
                details={"overlapped_completion_result": "success"},
            )
        except XamCompatibilityError as exc:
            return _Outcome(
                result=AdapterResult(
                    status=AdapterStatus.INVALID_REQUEST,
                    message=str(exc),
                    request_kind="XSessionWriteStats",
                ),
                memory_ranges=ranges,
            )
        except GuestMemoryError as exc:
            return _Outcome(
                result=AdapterResult(
                    status=AdapterStatus.INVALID_REQUEST,
                    message=str(exc),
                    request_kind="XSessionWriteStats",
                ),
                memory_ranges=ranges,
            )
        except BackendError as exc:
            return _Outcome(
                result=AdapterResult(
                    status=status_for_backend_failure(exc.kind),
                    message=exc.message,
                    request_kind="XSessionWriteStats",
                ),
                semantic_request=locals().get("semantic_request"),
                memory_ranges=ranges,
                details={
                    "overlapped_completion_result": "fail_closed",
                    "backend_failure_kind": exc.kind.value,
                },
            )

    def _dispatch_flush(self, request: bytes) -> _Outcome:
        try:
            parsed = parse_write_stats_request(request)
            xuid = _xuid_text(parsed["xuid"], "flush xuid")
            num_views = parsed["num_views"]
            if num_views > 10:
                raise XamCompatibilityError("XSessionFlushStats accepts at most ten views")
            if num_views and parsed["views_ptr"] == 0:
                raise XamCompatibilityError("XSessionFlushStats views pointer cannot be zero")
            semantic_request = {
                "title_id": TITLE_ID,
                "xuid": xuid,
            }
            response = self._call_backend(
                self.backend.flush_stats,
                semantic_request,
                "flush",
            )
            self._validate_flush_response(response, xuid)
            return _Outcome(
                result=AdapterResult(
                    status=AdapterStatus.SUCCESS,
                    message="XSessionFlushStats completed against the private stats service",
                    request_kind="XSessionFlushStats",
                ),
                semantic_request=semantic_request,
                semantic_response=response,
                details={"overlapped_completion_result": "success"},
            )
        except XamCompatibilityError as exc:
            return _Outcome(
                result=AdapterResult(
                    status=AdapterStatus.INVALID_REQUEST,
                    message=str(exc),
                    request_kind="XSessionFlushStats",
                )
            )
        except BackendError as exc:
            return _Outcome(
                result=AdapterResult(
                    status=status_for_backend_failure(exc.kind),
                    message=exc.message,
                    request_kind="XSessionFlushStats",
                ),
                semantic_request=locals().get("semantic_request"),
                details={
                    "overlapped_completion_result": "fail_closed",
                    "backend_failure_kind": exc.kind.value,
                },
            )

    @staticmethod
    def _read_guest(
        memory: GuestMemory,
        address: int,
        size: int,
        label: str,
        ranges: list[dict[str, Any]],
    ) -> bytes:
        if address <= 0 or size <= 0:
            raise XamCompatibilityError(f"{label} address and size must be non-zero")
        if address > 0xFFFFFFFF or size > 0x100000000 - address:
            raise XamCompatibilityError(
                f"{label} range 0x{address:08X}+{size} wraps the 32-bit guest address space"
            )
        try:
            data = memory.read(address, size)
        except Exception as exc:
            raise GuestMemoryError(
                f"cannot read {label} at 0x{address:08X}: {exc}"
            ) from exc
        if not isinstance(data, bytes) or len(data) != size:
            raise GuestMemoryError(
                f"{label} read at 0x{address:08X} returned the wrong size"
            )
        ranges.append(
            {
                "label": label,
                "address": address,
                "size": size,
                "sha256": hashlib.sha256(data).hexdigest(),
                "data_hex": data.hex().upper(),
            }
        )
        return data

    @staticmethod
    def _call_backend(
        operation: Any,
        payload: dict[str, Any],
        label: str,
    ) -> dict[str, Any]:
        try:
            response = operation(payload)
        except BackendError:
            raise
        except TimeoutError as exc:
            raise BackendError(
                BackendFailureKind.TIMEOUT,
                f"private stats {label} timed out: {exc}",
            ) from exc
        except OSError as exc:
            raise BackendError(
                BackendFailureKind.UNREACHABLE,
                f"private stats {label} failed: {exc}",
            ) from exc
        except Exception as exc:
            raise BackendError(
                BackendFailureKind.PROTOCOL,
                f"private stats {label} raised {type(exc).__name__}: {exc}",
            ) from exc
        if not isinstance(response, dict):
            raise BackendError(
                BackendFailureKind.PROTOCOL,
                f"private stats {label} response must be an object",
            )
        return response

    @staticmethod
    def _validate_write_response(response: dict[str, Any], xuid: str) -> None:
        if response.get("status") != "accepted" or response.get("xuid") != xuid:
            raise BackendError(
                BackendFailureKind.PROTOCOL,
                "private stats write response did not acknowledge the requested XUID",
            )
        for field_name in ("accepted_columns", "improved_columns"):
            value = response.get(field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise BackendError(
                    BackendFailureKind.PROTOCOL,
                    f"private stats write response has invalid {field_name}",
                )

    @staticmethod
    def _validate_flush_response(response: dict[str, Any], xuid: str) -> None:
        if response.get("status") != "accepted" or response.get("xuid") != xuid:
            raise BackendError(
                BackendFailureKind.PROTOCOL,
                "private stats flush response did not acknowledge the requested XUID",
            )

    @staticmethod
    def _invalid(message: str, request_kind: str) -> _Outcome:
        return _Outcome(
            result=AdapterResult(
                status=AdapterStatus.INVALID_REQUEST,
                message=message,
                request_kind=request_kind,
            )
        )

    def _record_capture(
        self,
        *,
        request_kind: str,
        app: int,
        message: int,
        request: bytes,
        outcome: _Outcome,
    ) -> None:
        if self.capture_sink is None:
            return
        try:
            self.capture_sink.record(
                CaptureEvent(
                    timestamp_utc=utc_now_text(),
                    request_kind=request_kind,
                    app=app,
                    message=message,
                    request_hex=request.hex().upper(),
                    result=outcome.result,
                    semantic_request=outcome.semantic_request,
                    semantic_response=outcome.semantic_response,
                    memory_ranges=tuple(outcome.memory_ranges),
                    candidate_layout=outcome.candidate_layout,
                    candidate_result_hex=outcome.candidate_result_hex,
                    details=outcome.details,
                )
            )
        except Exception as exc:
            self.capture_errors.append(f"{type(exc).__name__}: {exc}")
