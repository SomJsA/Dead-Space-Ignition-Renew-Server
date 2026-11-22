"""Read the test-only ReXGlue leaderboard provider store and emit V1 fixtures.

This is a local fixture format used by the isolated XAM provider. It is not an
Xbox LIVE wire format and must not be used as evidence of live compatibility.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import struct
import tempfile
from typing import Iterable


STORE_MAGIC = b"HLBM0001"
STORE_VERSION = 1
RATED_STORE_MAGIC = b"HLBM0002"
RATED_STORE_VERSION = 2
STORE_HEADER_SIZE = 32
STORE_RECORD_SIZE = 64
MAX_GAMERTAG_CODE_UNITS = 15

VALUE_INT32 = 1
VALUE_RATING = 2
VALUE_DOUBLE = 3

_RATED_TITLE_ID = 0x58410A7B
_HEADER_STRUCT = struct.Struct("<IIII")
_RECORD_STRUCT = struct.Struct("<IIIIQQQII")


@dataclass(frozen=True, slots=True)
class ProviderRecord:
    xuid: int
    gamertag: str
    view_id: int
    column_id: int
    value_type: int
    value_bits: int
    submitted_filetime: int = 0

    @property
    def rating(self) -> int | None:
        if self.column_id != 0 or self.value_type != VALUE_RATING:
            return None
        return (
            self.value_bits - (1 << 64)
            if self.value_bits & (1 << 63)
            else self.value_bits
        )

    @classmethod
    def double(
        cls,
        *,
        xuid: int,
        gamertag: str,
        view_id: int,
        column_id: int,
        value: float,
        submitted_filetime: int = 0,
    ) -> "ProviderRecord":
        return cls(
            xuid=xuid,
            gamertag=gamertag,
            view_id=view_id,
            column_id=column_id,
            value_type=VALUE_DOUBLE,
            value_bits=struct.unpack("<Q", struct.pack("<d", value))[0],
            submitted_filetime=submitted_filetime,
        )

    @classmethod
    def int32(
        cls,
        *,
        xuid: int,
        gamertag: str,
        view_id: int,
        column_id: int,
        value: int,
        submitted_filetime: int = 0,
    ) -> "ProviderRecord":
        return cls(
            xuid=xuid,
            gamertag=gamertag,
            view_id=view_id,
            column_id=column_id,
            value_type=VALUE_INT32,
            value_bits=struct.unpack("<Q", struct.pack("<q", value & 0xFFFFFFFF))[0],
            submitted_filetime=submitted_filetime,
        )


@dataclass(frozen=True, slots=True)
class ProviderStore:
    title_id: int
    records: tuple[ProviderRecord, ...]
    version: int = STORE_VERSION


def _validate_u32(value: int, label: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"{label} must be a u32")


def _validate_property_value(record: ProviderRecord) -> None:
    if record.value_type not in (VALUE_INT32, VALUE_DOUBLE):
        raise ValueError("value_type must be INT32(1) or DOUBLE(3)")
    if isinstance(record.value_bits, bool) or not isinstance(record.value_bits, int):
        raise ValueError("value_bits must be a u64")
    if not 0 <= record.value_bits <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("value_bits must be a u64")
    if record.value_type == VALUE_DOUBLE:
        value = struct.unpack("<d", struct.pack("<Q", record.value_bits))[0]
        if not math.isfinite(value):
            raise ValueError("double value must be finite")
    elif record.value_bits > 0xFFFFFFFF:
        raise ValueError("INT32 value bits must fit in the low 32 bits")


def _validate_record(record: ProviderRecord) -> bytes:
    if isinstance(record.xuid, bool) or not isinstance(record.xuid, int):
        raise ValueError("xuid must be a non-zero u64")
    if not 0 < record.xuid <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("xuid must be a non-zero u64")
    _validate_u32(record.view_id, "view_id")
    if not record.view_id:
        raise ValueError("view_id must be non-zero")
    if isinstance(record.column_id, bool) or not isinstance(record.column_id, int):
        raise ValueError("column_id must be a non-zero u16")
    if not 0 < record.column_id <= 0xFFFF:
        raise ValueError("column_id must be a non-zero u16")
    _validate_property_value(record)
    if (
        isinstance(record.submitted_filetime, bool)
        or not isinstance(record.submitted_filetime, int)
        or not 0 <= record.submitted_filetime <= 0xFFFFFFFFFFFFFFFF
    ):
        raise ValueError("submitted_filetime must be a u64")
    if not record.gamertag or "\x00" in record.gamertag:
        raise ValueError("gamertag must be non-empty and contain no NUL")
    try:
        gamertag_bytes = record.gamertag.encode("utf-16le")
    except UnicodeEncodeError as exc:
        raise ValueError("gamertag cannot be encoded as UTF-16LE") from exc
    code_units = len(gamertag_bytes) // 2
    if code_units > MAX_GAMERTAG_CODE_UNITS:
        raise ValueError(f"gamertag must be at most {MAX_GAMERTAG_CODE_UNITS} UTF-16 code units")
    return gamertag_bytes


def parse_provider_store(payload: bytes, *, allow_v2: bool = False) -> ProviderStore:
    """Parse and strictly validate one canonical local provider store."""

    if not isinstance(payload, bytes):
        raise ValueError("provider store payload must be bytes")
    if len(payload) < STORE_HEADER_SIZE:
        raise ValueError("provider store header is truncated")
    rated_store = allow_v2 and payload[:8] == RATED_STORE_MAGIC
    if not rated_store and payload[:8] != STORE_MAGIC:
        raise ValueError("provider store magic must be HLBM0001")

    version, header_size, title_id, record_count = _HEADER_STRUCT.unpack_from(
        payload,
        8,
    )
    expected_version = RATED_STORE_VERSION if rated_store else STORE_VERSION
    if version != expected_version:
        raise ValueError(f"unsupported provider store version {version}")
    if header_size != STORE_HEADER_SIZE:
        raise ValueError(f"provider store header size must be {STORE_HEADER_SIZE}")
    _validate_u32(title_id, "title_id")
    if not title_id:
        raise ValueError("title_id must be non-zero")
    if rated_store and title_id != _RATED_TITLE_ID:
        raise ValueError("V2 provider store requires title 58410A7B")
    if any(payload[24:STORE_HEADER_SIZE]):
        raise ValueError("provider store header reserved bytes must be zero")
    if record_count == 0:
        raise ValueError("provider store must contain at least one record")
    if record_count > (len(payload) - STORE_HEADER_SIZE) // STORE_RECORD_SIZE:
        raise ValueError("provider store record count exceeds the payload")

    records: list[ProviderRecord] = []
    seen: set[tuple[int, int, int]] = set()
    ratings: dict[int, ProviderRecord] = {}
    owner_xuid = None
    previous_key: tuple[int, int, int] | None = None
    offset = STORE_HEADER_SIZE
    for record_index in range(record_count):
        if offset + STORE_RECORD_SIZE > len(payload):
            raise ValueError(f"provider record {record_index} is truncated")
        (
            record_size,
            view_id,
            column_id,
            value_type,
            xuid,
            value_bits,
            submitted_filetime,
            flags,
            code_units,
        ) = _RECORD_STRUCT.unpack_from(payload, offset)
        minimum_name_units = 0 if rated_store else 1
        if not minimum_name_units <= code_units <= MAX_GAMERTAG_CODE_UNITS:
            raise ValueError(
                f"provider record {record_index} gamertag length is outside {minimum_name_units}.."
                f"{MAX_GAMERTAG_CODE_UNITS}"
            )
        expected_size = STORE_RECORD_SIZE + code_units * 2
        if record_size != expected_size:
            raise ValueError(
                f"provider record {record_index} size {record_size} does not match "
                f"gamertag length {code_units}"
            )
        record_end = offset + record_size
        if record_end > len(payload):
            raise ValueError(f"provider record {record_index} payload is truncated")
        if flags != 0:
            raise ValueError(f"provider record {record_index} flags must be zero")
        if any(payload[offset + 48 : offset + STORE_RECORD_SIZE]):
            raise ValueError(f"provider record {record_index} reserved bytes must be zero")
        try:
            gamertag = payload[offset + STORE_RECORD_SIZE : record_end].decode(
                "utf-16le", errors="surrogatepass" if rated_store else "strict"
            )
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"provider record {record_index} gamertag is not valid UTF-16LE"
            ) from exc

        record = ProviderRecord(
            xuid=xuid,
            gamertag=gamertag,
            view_id=view_id,
            column_id=column_id,
            value_type=value_type,
            value_bits=value_bits,
            submitted_filetime=submitted_filetime,
        )
        key = (record.view_id, record.column_id, record.xuid)
        if not rated_store:
            _validate_record(record)
        if key in seen:
            raise ValueError(f"duplicate provider record {key}")
        if previous_key is not None and key < previous_key:
            raise ValueError("provider records must be in canonical sorted order")
        if rated_store:
            if owner_xuid is None:
                owner_xuid = xuid
            if not xuid or xuid != owner_xuid:
                raise ValueError("V2 provider records must use one non-zero XUID")
            if not view_id:
                raise ValueError("view_id must be non-zero")
            if column_id == 0:
                if record.rating is None or not 13 <= view_id <= 64:
                    raise ValueError("invalid V2 rating sentinel")
                ratings[view_id] = record
            else:
                _validate_property_value(record)
                rating = ratings.get(view_id)
                if rating is not None:
                    if (column_id, value_type) not in ((1, VALUE_INT32), (2, VALUE_DOUBLE)):
                        raise ValueError("invalid V2 rated view column")
                    if (
                        submitted_filetime != rating.submitted_filetime
                        or gamertag != rating.gamertag
                    ):
                        raise ValueError("V2 rated view columns must match the rating's lap")
        seen.add(key)
        records.append(record)
        previous_key = key
        offset = record_end

    if offset != len(payload):
        raise ValueError("provider store has trailing bytes")
    if rated_store and not ratings:
        raise ValueError("V2 provider store requires at least one rating sentinel")
    return ProviderStore(title_id=title_id, records=tuple(records), version=version)


def serialize_provider_store(
    title_id: int,
    records: Iterable[ProviderRecord],
) -> bytes:
    """Return a deterministic local provider store for one test profile."""

    _validate_u32(title_id, "title_id")
    if not title_id:
        raise ValueError("title_id must be non-zero")

    ordered = sorted(records, key=lambda item: (item.view_id, item.column_id, item.xuid))
    if not ordered:
        raise ValueError("at least one record is required")

    encoded_records: list[bytes] = []
    seen: set[tuple[int, int, int]] = set()
    for record in ordered:
        key = (record.view_id, record.column_id, record.xuid)
        if key in seen:
            raise ValueError(f"duplicate provider record {key}")
        seen.add(key)
        gamertag_bytes = _validate_record(record)
        record_size = STORE_RECORD_SIZE + len(gamertag_bytes)
        encoded = bytearray(record_size)
        struct.pack_into(
            "<IIIIQQQII",
            encoded,
            0,
            record_size,
            record.view_id,
            record.column_id,
            record.value_type,
            record.xuid,
            record.value_bits,
            record.submitted_filetime,
            0,
            len(gamertag_bytes) // 2,
        )
        encoded[STORE_RECORD_SIZE:] = gamertag_bytes
        encoded_records.append(bytes(encoded))

    header = bytearray(STORE_HEADER_SIZE)
    header[0:8] = STORE_MAGIC
    struct.pack_into(
        "<IIII",
        header,
        8,
        STORE_VERSION,
        STORE_HEADER_SIZE,
        title_id,
        len(encoded_records),
    )
    return bytes(header) + b"".join(encoded_records)


def write_provider_store_atomic(path: str | Path, payload: bytes) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
        if os.name != "nt":
            directory_fd = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
