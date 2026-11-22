"""Shared contracts for the test-only XAM stats adapter."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol

XAM_STATS_APP = 0x000000FB

X_ERROR_SUCCESS = 0
X_ERROR_ACCESS_DENIED = 5
X_ERROR_INVALID_PARAMETER = 87
X_ERROR_INSUFFICIENT_BUFFER = 122
X_ERROR_FUNCTION_FAILED = 1627
X_ERROR_IO_PENDING = 997


class AdapterStatus(str, Enum):
    SUCCESS = "success"
    NO_OP = "no_op"
    INVALID_REQUEST = "invalid_request"
    CANDIDATE_LAYOUT_DISABLED = "candidate_layout_disabled"
    INSUFFICIENT_BUFFER = "insufficient_buffer"
    BACKEND_REJECTED = "backend_rejected"
    BACKEND_UNAUTHORIZED = "backend_unauthorized"
    BACKEND_TIMEOUT = "backend_timeout"
    BACKEND_UNREACHABLE = "backend_unreachable"
    BACKEND_PROTOCOL_ERROR = "backend_protocol_error"
    CANDIDATE_RESULT_INVALID = "candidate_result_invalid"


class BackendFailureKind(str, Enum):
    REJECTED = "rejected"
    UNAUTHORIZED = "unauthorized"
    TIMEOUT = "timeout"
    UNREACHABLE = "unreachable"
    PROTOCOL = "protocol"


_STATUS_GUEST_RESULT = {
    AdapterStatus.SUCCESS: X_ERROR_SUCCESS,
    AdapterStatus.NO_OP: X_ERROR_SUCCESS,
    AdapterStatus.INVALID_REQUEST: X_ERROR_INVALID_PARAMETER,
    AdapterStatus.CANDIDATE_LAYOUT_DISABLED: X_ERROR_FUNCTION_FAILED,
    AdapterStatus.INSUFFICIENT_BUFFER: X_ERROR_INSUFFICIENT_BUFFER,
    AdapterStatus.BACKEND_REJECTED: X_ERROR_FUNCTION_FAILED,
    AdapterStatus.BACKEND_UNAUTHORIZED: X_ERROR_ACCESS_DENIED,
    AdapterStatus.BACKEND_TIMEOUT: X_ERROR_FUNCTION_FAILED,
    AdapterStatus.BACKEND_UNREACHABLE: X_ERROR_FUNCTION_FAILED,
    AdapterStatus.BACKEND_PROTOCOL_ERROR: X_ERROR_FUNCTION_FAILED,
    AdapterStatus.CANDIDATE_RESULT_INVALID: X_ERROR_FUNCTION_FAILED,
}


def guest_result_for_status(status: AdapterStatus) -> int:
    return _STATUS_GUEST_RESULT[status]


def status_for_backend_failure(kind: BackendFailureKind) -> AdapterStatus:
    return {
        BackendFailureKind.REJECTED: AdapterStatus.BACKEND_REJECTED,
        BackendFailureKind.UNAUTHORIZED: AdapterStatus.BACKEND_UNAUTHORIZED,
        BackendFailureKind.TIMEOUT: AdapterStatus.BACKEND_TIMEOUT,
        BackendFailureKind.UNREACHABLE: AdapterStatus.BACKEND_UNREACHABLE,
        BackendFailureKind.PROTOCOL: AdapterStatus.BACKEND_PROTOCOL_ERROR,
    }[kind]


class BackendError(RuntimeError):
    def __init__(self, kind: BackendFailureKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


class GuestMemoryError(RuntimeError):
    """Raised when a guest range cannot be read or written."""


class CandidateResultsError(ValueError):
    def __init__(self, message: str, *, required_size: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.required_size = required_size


class GuestMemory(Protocol):
    def read(self, address: int, size: int) -> bytes:
        ...

    def write(self, address: int, data: bytes) -> None:
        ...


class StatsBackend(Protocol):
    def read_stats(self, payload: dict[str, Any]) -> dict[str, Any]:
        ...

    def write_stats(self, payload: dict[str, Any]) -> dict[str, Any]:
        ...

    def flush_stats(self, payload: dict[str, Any]) -> dict[str, Any]:
        ...


@dataclass(frozen=True)
class AdapterResult:
    status: AdapterStatus
    message: str
    request_kind: str | None = None
    bytes_written: int = 0
    required_size: int | None = None

    @property
    def guest_result(self) -> int:
        return guest_result_for_status(self.status)

    @property
    def succeeded(self) -> bool:
        return self.guest_result == X_ERROR_SUCCESS


@dataclass(frozen=True)
class CaptureEvent:
    timestamp_utc: str
    request_kind: str
    app: int
    message: int
    request_hex: str
    result: AdapterResult
    semantic_request: dict[str, Any] | None = None
    semantic_response: dict[str, Any] | None = None
    memory_ranges: tuple[dict[str, Any], ...] = ()
    candidate_layout: str | None = None
    candidate_result_hex: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


class CaptureSink(Protocol):
    def record(self, event: CaptureEvent) -> None:
        ...


def utc_now_text() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )
