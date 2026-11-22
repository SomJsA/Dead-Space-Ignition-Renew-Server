"""Opt-in test adapter for observed Dead Space Ignition XAM stats messages."""

from .backend import HttpStatsBackend
from .candidate_results import (
    CANDIDATE_LAYOUT_ID,
    CANDIDATE_LAYOUT_STATUS,
    TITLE_RESULT_CAPACITY,
    CandidateEncoding,
    CandidateResultsEncoder,
    StatsSpec,
    candidate_layout_manifest,
)
from .capture import JsonlCaptureSink, MemoryCaptureSink
from .dispatcher import XamStatsAdapter
from .enumerator import StatsEnumeratorRequest, build_stats_enumerator_request
from .models import (
    AdapterResult,
    AdapterStatus,
    BackendError,
    BackendFailureKind,
    CaptureEvent,
    GuestMemory,
    GuestMemoryError,
    StatsBackend,
)

__all__ = [
    "AdapterResult",
    "AdapterStatus",
    "BackendError",
    "BackendFailureKind",
    "CANDIDATE_LAYOUT_ID",
    "CANDIDATE_LAYOUT_STATUS",
    "CandidateEncoding",
    "CandidateResultsEncoder",
    "CaptureEvent",
    "GuestMemory",
    "GuestMemoryError",
    "HttpStatsBackend",
    "JsonlCaptureSink",
    "MemoryCaptureSink",
    "StatsBackend",
    "StatsEnumeratorRequest",
    "StatsSpec",
    "TITLE_RESULT_CAPACITY",
    "XamStatsAdapter",
    "build_stats_enumerator_request",
    "candidate_layout_manifest",
]
