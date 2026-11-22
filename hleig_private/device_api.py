"""Account and device bindings for the separated Windows and Android boards."""

from contextlib import closing, contextmanager
import hashlib
from pathlib import Path
import re
import sqlite3
from typing import Any

from .app import ApiError, PrivateStatsApplication
from .db import LOCAL_XUID, normalize_xuid

DEVICE_XUID_PREFIX = "D5A0"
VIEW_OFFSETS = {"windows": 0x10000, "android": 0x20000}
OPERATIONS = {"bind", "unbind", "write-stats", "read-stats", "flush-stats"}
DEVICE_LIMIT = 5
_KEY = re.compile(r"[0-9a-fA-F]{64}")
_MASKED_CODE = re.compile(r"(?:[0-9]{3}\*{3}[0-9]{3}|\*{3})")


def _digest(kind: str, value: Any) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise ApiError(400, "invalid_" + kind, f"a valid {kind} key is required")
    return hashlib.sha256(kind.encode() + b"\0" + bytes.fromhex(value)).hexdigest()


def require_legacy_owner(payload: dict[str, Any], view_id=None) -> None:
    if normalize_xuid(payload.get("xuid")).startswith(DEVICE_XUID_PREFIX):
        raise ApiError(403, "device_required", "this score belongs to a bound account")
    views = payload.get("views")
    ids = [view_id, payload.get("view_id")]
    if isinstance(views, list):
        ids.extend(view.get("view_id") for view in views if isinstance(view, dict))
    if any(type(value) is int and 13 <= value - offset <= 16
           for value in ids for offset in VIEW_OFFSETS.values()):
        raise ApiError(403, "device_required", "this board requires a bound account")


def _stored_view(value: Any, offset: int) -> int:
    if type(value) is not int or not 13 <= value <= 16:
        raise ApiError(400, "invalid_view", "view_id must be an Ignition leaderboard view")
    return offset + value


class DeviceBoards:
    def __init__(self, database: Path) -> None:
        self.database = database

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.database, timeout=5.0)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS lb_accounts (
                    code_hash TEXT PRIMARY KEY,
                    masked_code TEXT NOT NULL,
                    windows_xuid TEXT NOT NULL UNIQUE,
                    android_xuid TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS lb_devices (
                    device_hash TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    code_hash TEXT NOT NULL REFERENCES lb_accounts(code_hash)
                );
                CREATE INDEX IF NOT EXISTS lb_devices_code ON lb_devices(code_hash);
            """)
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _account_id(db: sqlite3.Connection, account: str, platform: str) -> str:
        for nonce in range(256):
            digest = hashlib.sha256(f"{platform}:{account}:{nonce}".encode()).hexdigest()
            xuid = DEVICE_XUID_PREFIX + digest[:12].upper()
            if db.execute(
                "SELECT 1 FROM lb_accounts WHERE windows_xuid = ? OR android_xuid = ?",
                (xuid, xuid),
            ).fetchone() is None:
                return xuid
        raise ApiError(503, "identity_unavailable", "cannot allocate an account identity")

    def _bind(self, db, device, platform, payload, previous):
        code = _digest("code", payload.get("code_key"))
        masked = payload.get("masked_code")
        if not isinstance(masked, str) or not _MASKED_CODE.fullmatch(masked):
            raise ApiError(400, "invalid_gamertag", "a masked numeric identification code is required")
        if previous and previous != (platform, code):
            raise ApiError(409, "device_already_bound", "unbind this device before switching codes")
        count, = db.execute("SELECT count(*) FROM lb_devices WHERE code_hash = ?", (code,)).fetchone()
        if not previous and count >= DEVICE_LIMIT:
            raise ApiError(409, "device_limit", "this code already has five devices")
        row = db.execute("SELECT masked_code FROM lb_accounts WHERE code_hash = ?", (code,)).fetchone()
        if row is None:
            windows = self._account_id(db, code, "windows")
            android = self._account_id(db, code, "android")
            if windows == android:
                android = self._account_id(db, code, "android-collision")
            db.execute("INSERT INTO lb_accounts VALUES (?, ?, ?, ?)", (code, masked, windows, android))
        elif row[0] != masked:
            raise ApiError(409, "code_mismatch", "the masked display does not match the bound code")
        if not previous:
            db.execute("INSERT INTO lb_devices VALUES (?, ?, ?)", (device, platform, code))
        return {"status": "bound", "device_count": count + (not previous), "device_limit": DEVICE_LIMIT}

    def dispatch(
        self, app: PrivateStatsApplication, operation: str, platform: str, key: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if platform not in VIEW_OFFSETS:
            raise ApiError(400, "invalid_platform", "platform must be windows or android")
        device = _digest("device", key)
        with self._transaction() as db:
            previous = db.execute(
                "SELECT platform, code_hash FROM lb_devices WHERE device_hash = ?", (device,)
            ).fetchone()
            if operation == "bind":
                return self._bind(db, device, platform, payload, previous)
            if operation == "unbind":
                db.execute("DELETE FROM lb_devices WHERE device_hash = ? AND platform = ?", (device, platform))
                return {"status": "unbound"}
            if not previous or previous[0] != platform:
                raise ApiError(403, "device_unbound", "bind this device to a code first")
            name, windows, android = db.execute(
                "SELECT masked_code, windows_xuid, android_xuid FROM lb_accounts WHERE code_hash = ?",
                (previous[1],),
            ).fetchone()
            xuid = windows if platform == "windows" else android
            return self._stats(app, operation, VIEW_OFFSETS[platform], payload, xuid, name)

    @staticmethod
    def _stats(app, operation, offset, payload, xuid, name):
        if operation == "flush-stats":
            return app.flush_stats({**payload, "xuid": xuid})
        field = "views" if operation == "write-stats" else "specs"
        views = payload.get(field)
        if not isinstance(views, list) or not all(isinstance(view, dict) for view in views):
            raise ApiError(400, "invalid_payload", f"{field} must be an array of objects")
        mapped = [{**view, "view_id": _stored_view(view.get("view_id"), offset)} for view in views]
        if operation == "write-stats":
            return app.write_stats({**payload, "views": mapped, "xuid": xuid, "gamertag": name})
        query = {**payload, "specs": mapped}
        if query.get("by_rank", True) is False and query.get("pivot") == int(LOCAL_XUID, 16):
            query["pivot"] = int(xuid, 16)
        aliases = query.get("xuids")
        if isinstance(aliases, list):
            query["xuids"] = [xuid if normalize_xuid(alias) == LOCAL_XUID else alias for alias in aliases]
        result = app.read_stats(query)
        for view in result["views"]:
            view["view_id"] -= offset
            for row in view["rows"]:
                if "view_id" in row:
                    row["view_id"] -= offset
        return {**result, "owner_xuid": xuid}
