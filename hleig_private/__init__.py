"""Local compatibility services for Dead Space Ignition."""

from .app import ApiError, PrivateStatsApplication
from .db import LeaderboardStore, StoreError
from .http_server import PrivateStatsServer
from .identity import load_local_synthetic_xuid, load_or_create_local_xuid
from .json_store import JsonLeaderboardStore

TITLE_ID = "58410A7B"
DEFAULT_LOCAL_XUID = "B13EBABEBABEBABE"

__all__ = [
    "ApiError",
    "DEFAULT_LOCAL_XUID",
    "LeaderboardStore",
    "JsonLeaderboardStore",
    "load_local_synthetic_xuid",
    "load_or_create_local_xuid",
    "PrivateStatsApplication",
    "PrivateStatsServer",
    "StoreError",
    "TITLE_ID",
]
