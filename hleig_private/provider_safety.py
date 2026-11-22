"""Safety gates for local ReXGlue leaderboard provider artifacts."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from .db import LOCAL_XUID, TITLE_ID, normalize_title_id, normalize_xuid
from .identity import load_local_synthetic_xuid
from .provider_store import ProviderRecord


# The title's static selector table contains exactly view ids 13..64.
TITLE_PROVIDER_VIEW_IDS = frozenset(range(13, 65))


def certified_synthetic_xuid(identity_file: str | Path | None = None) -> str:
    """Return the one provider XUID supported by the current title profile."""

    if identity_file is None:
        return normalize_xuid(LOCAL_XUID)
    candidate = load_local_synthetic_xuid(identity_file)
    expected = normalize_xuid(LOCAL_XUID)
    if candidate != expected:
        raise ValueError(
            "provider artifacts currently support only the default local "
            f"synthetic XUID {expected}; identity-file XUID {candidate} "
            "requires a separately authenticated provider trust root"
        )
    return expected


def normalize_allowed_views(values: Iterable[int]) -> frozenset[int]:
    allowed: set[int] = set()
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("provider view allowlist entries must be integers")
        if value not in TITLE_PROVIDER_VIEW_IDS:
            raise ValueError(
                f"view {value} is outside the title provider allowlist 13..64"
            )
        allowed.add(value)
    if not allowed:
        raise ValueError("provider view allowlist must not be empty")
    return frozenset(allowed)


def normalize_provider_title_id(value: str | int) -> int:
    if isinstance(value, bool):
        raise ValueError("title_id must be an integer or 8-hex-digit string")
    if isinstance(value, int):
        if value != int(TITLE_ID, 16):
            raise ValueError(
                f"unsupported provider title 0x{value:08X}; expected {TITLE_ID}"
            )
        return value
    if isinstance(value, str):
        normalize_title_id(value, TITLE_ID)
        return int(TITLE_ID, 16)
    raise ValueError("title_id must be an integer or 8-hex-digit string")


def validate_provider_records(
    records: Iterable[ProviderRecord],
    *,
    title_id: str | int,
    synthetic_xuid: str | int,
    allowed_views: Iterable[int],
) -> tuple[ProviderRecord, ...]:
    """Enforce the local-only XUID and title-view scope before serialization."""

    normalize_provider_title_id(title_id)
    expected_xuid = normalize_xuid(synthetic_xuid)
    allowed = normalize_allowed_views(allowed_views)
    materialized = tuple(records)
    if not materialized:
        raise ValueError("provider artifact must contain at least one record")

    gamertag: str | None = None
    for record in materialized:
        record_xuid = normalize_xuid(record.xuid)
        if record_xuid != expected_xuid:
            raise ValueError(
                "provider artifact may contain only the certified synthetic XUID "
                f"{expected_xuid}; refusing XUID {record_xuid}"
            )
        if record.view_id not in allowed:
            raise ValueError(
                f"provider record view {record.view_id} is outside the explicit "
                f"allowlist {sorted(allowed)}"
            )
        if gamertag is None:
            gamertag = record.gamertag
        elif record.gamertag != gamertag:
            raise ValueError("all provider records for one XUID must use one gamertag")
    return materialized
