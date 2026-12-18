"""Platform-separated boards, with enough provenance to retire a device's scores."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
from pathlib import Path
import re
import sqlite3
from threading import Lock
import time
from typing import Any

from .app import ApiError, PrivateStatsApplication
from .db import LOCAL_XUID, LeaderboardStore, normalize_xuid

ACCOUNT_PREFIX = "D5A0"
DEVICE_PREFIX = "D5A1"
VIEW_OFFSETS = {"windows": 0x10000, "android": 0x20000}
OPERATIONS = {"bind", "login", "unbind", "write-stats", "read-stats", "flush-stats"}
DEVICE_LIMIT = 5
_KEY = re.compile(r"[0-9a-fA-F]{64}")
_MASKED_CODE = re.compile(r"(?:[0-9]{3}\*{3}[0-9]{3}|\*{3})")

_SCHEMA = """
    CREATE TABLE IF NOT EXISTS lb_accounts (
        code_hash TEXT PRIMARY KEY,
        masked_code TEXT NOT NULL,
        windows_xuid TEXT NOT NULL UNIQUE,
        android_xuid TEXT NOT NULL UNIQUE
    );
    CREATE TABLE IF NOT EXISTS lb_device_bindings (
        device_hash TEXT NOT NULL,
        platform TEXT NOT NULL,
        code_hash TEXT NOT NULL REFERENCES lb_accounts(code_hash),
        score_xuid TEXT NOT NULL UNIQUE,
        last_login INTEGER NOT NULL,
        active INTEGER NOT NULL CHECK (active IN (0, 1)),
        PRIMARY KEY (device_hash, platform, code_hash)
    );
    CREATE UNIQUE INDEX IF NOT EXISTS lb_one_active_binding
        ON lb_device_bindings(device_hash) WHERE active = 1;
    CREATE INDEX IF NOT EXISTS lb_active_by_login
        ON lb_device_bindings(code_hash, last_login, device_hash) WHERE active = 1;
    CREATE VIEW IF NOT EXISTS lb_ranked_scores AS
        WITH candidates AS (
            SELECT s.title_id, s.view_id, s.board_key, s.column_id,
                   CASE d.platform WHEN 'windows' THEN a.windows_xuid ELSE a.android_xuid END AS xuid,
                   a.masked_code AS gamertag, s.value_type, s.value_real, s.value_bits,
                   s.submitted_utc, s.xuid AS score_xuid
            FROM stat_values AS s JOIN lb_device_bindings AS d ON s.xuid = d.score_xuid
                 JOIN lb_accounts AS a ON a.code_hash = d.code_hash
        ), ordered AS (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY title_id, view_id, column_id, xuid
                ORDER BY value_real, submitted_utc, score_xuid
            ) AS preference
            FROM candidates
        )
        SELECT * FROM ordered WHERE preference = 1;
"""


def _key_hash(kind: str, value: Any) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise ApiError(400, "invalid_" + kind, f"a valid {kind} key is required")
    return hashlib.sha256(kind.encode() + b"\0" + bytes.fromhex(value)).hexdigest()


def require_legacy_owner(payload: dict[str, Any], view_id=None) -> None:
    if normalize_xuid(payload.get("xuid")).startswith((ACCOUNT_PREFIX, DEVICE_PREFIX)):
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


class _TransactionStore(LeaderboardStore):
    """Reuse v1 validation and ranking inside the same transaction as device changes."""

    _read_table = "lb_ranked_scores"

    def __init__(self, configured: LeaderboardStore, transaction: sqlite3.Connection) -> None:
        self.title_id = configured.title_id
        self.transaction = transaction

    @contextmanager
    def _stats_session(self, transaction: str):
        yield self.transaction


class DeviceBoards:
    def __init__(self, database: Path, title_id: str) -> None:
        self.database = database
        self.title_id = title_id
        self._store = None
        self._init_lock = Lock()

    def _configured_store(self):
        with self._init_lock:
            if self._store is None:
                store = LeaderboardStore(self.database, title_id=self.title_id)
                with closing(store._connect()) as db:
                    db.executescript(_SCHEMA)
                self._store = store
            return self._store

    def require_active_device(self, platform: str, key: str) -> str:
        """Return the internal binding identity without creating or refreshing a binding."""
        if platform not in VIEW_OFFSETS:
            raise ApiError(400, "invalid_platform", "platform must be windows or android")
        device = _key_hash("device", key)
        with closing(self._configured_store()._connect()) as db:
            row = db.execute(
                """SELECT score_xuid FROM lb_device_bindings
                   WHERE device_hash = ? AND platform = ? AND active = 1""",
                (device, platform),
            ).fetchone()
        if row is None:
            raise ApiError(403, "device_unbound", "bind this device to an existing code first")
        return row[0]

    def peer_ranking_accounts(self, bindings):
        """Resolve two active and distinct accounts from private binding identities."""
        if len(bindings) != 2 or not all(bindings) or bindings[0] == bindings[1]:
            return None
        with closing(self._configured_store()._connect()) as db:
            rows = dict(db.execute(
                "SELECT score_xuid, code_hash FROM lb_device_bindings WHERE active=1 AND score_xuid IN (?, ?)",
                bindings,
            ))
        if len(rows) != 2 or len(set(rows.values())) != 2:
            return None
        return tuple(rows[binding] for binding in bindings)

    def save_peer_rank_result(self, room_id, round_number, mode, level, compatibility, accounts, report):
        frame, winner, digest = report
        with closing(self._configured_store()._connect()) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS peer_rank_matches (
                    room_id TEXT, round INTEGER, mode TEXT NOT NULL, level INTEGER NOT NULL,
                    compatibility TEXT NOT NULL, host_account TEXT NOT NULL, guest_account TEXT NOT NULL,
                    frame INTEGER NOT NULL, winner INTEGER NOT NULL, state_digest TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending_review', submitted_utc TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (room_id, round))"""
            )
            db.execute(
                """INSERT OR IGNORE INTO peer_rank_matches
                   (room_id, round, mode, level, compatibility, host_account, guest_account, frame, winner, state_digest)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (room_id, round_number, mode, level, compatibility, *accounts, frame, winner, digest),
            )

    @staticmethod
    def _allocate_id(db, seed: str, prefix: str, exclude: str = "") -> str:
        query = ("SELECT 1 FROM lb_accounts WHERE windows_xuid = ? OR android_xuid = ?"
                 if prefix == ACCOUNT_PREFIX else "SELECT 1 FROM lb_device_bindings WHERE score_xuid = ?")
        for nonce in range(256):
            digest = hashlib.sha256(f"{seed}:{nonce}".encode()).hexdigest()
            xuid = prefix + digest[:12].upper()
            args = (xuid, xuid) if prefix == ACCOUNT_PREFIX else (xuid,)
            if xuid != exclude and db.execute(query, args).fetchone() is None:
                return xuid
        raise ApiError(503, "identity_unavailable", "cannot allocate an account identity")

    @staticmethod
    def _replace_if_confirmed(db, device, code, payload):
        oldest = db.execute(
            """SELECT score_xuid, last_login FROM lb_device_bindings
               WHERE code_hash = ? AND active = 1 ORDER BY last_login, device_hash LIMIT 1""",
            (code,),
        ).fetchone()
        score_xuid, last_login = oldest
        ticket = hashlib.sha256(f"{device}:{code}:{score_xuid}:{last_login}".encode()).hexdigest()
        requested = payload.get("replacement_ticket")
        if not isinstance(requested, str) or not _KEY.fullmatch(requested) or not hmac.compare_digest(requested, ticket):
            records, = db.execute("SELECT count(*) FROM stat_values WHERE xuid = ?", (score_xuid,)).fetchone()
            timestamp = datetime.fromtimestamp(last_login // 1_000_000_000, tz=timezone.utc)
            return {
                "status": "replace_required", "replacement_ticket": ticket,
                "last_login_utc": timestamp.isoformat(), "scores_to_clear": records,
                "device_limit": DEVICE_LIMIT,
            }
        db.execute("DELETE FROM stat_values WHERE xuid = ?", (score_xuid,))
        db.execute("DELETE FROM lb_device_bindings WHERE score_xuid = ?", (score_xuid,))
        return None

    def _bind(self, db, device, platform, payload, previous):
        code = _key_hash("code", payload.get("code_key"))
        masked = payload.get("masked_code")
        if not isinstance(masked, str) or not _MASKED_CODE.fullmatch(masked):
            raise ApiError(400, "invalid_gamertag", "a masked numeric identification code is required")
        if previous and (previous["platform"], previous["code_hash"]) != (platform, code):
            raise ApiError(409, "device_already_bound", "unbind this device before switching codes")
        row = db.execute("SELECT masked_code FROM lb_accounts WHERE code_hash = ?", (code,)).fetchone()
        if row is None:
            windows = self._allocate_id(db, "windows:" + code, ACCOUNT_PREFIX)
            android = self._allocate_id(db, "android:" + code, ACCOUNT_PREFIX, windows)
            db.execute("INSERT INTO lb_accounts VALUES (?, ?, ?, ?)", (code, masked, windows, android))
        elif row[0] != masked:
            raise ApiError(409, "code_mismatch", "the masked display does not match the bound code")

        count, = db.execute(
            "SELECT count(*) FROM lb_device_bindings WHERE code_hash = ? AND active = 1", (code,)
        ).fetchone()
        if not previous and count >= DEVICE_LIMIT:
            warning = self._replace_if_confirmed(db, device, code, payload)
            if warning is not None:
                return warning
            count -= 1
        binding = db.execute(
            "SELECT score_xuid FROM lb_device_bindings WHERE device_hash = ? AND platform = ? AND code_hash = ?",
            (device, platform, code),
        ).fetchone()
        login = time.time_ns()
        if binding:
            db.execute("UPDATE lb_device_bindings SET active = 1, last_login = ? WHERE score_xuid = ?",
                       (login, binding[0]))
        else:
            xuid = self._allocate_id(db, f"{platform}:{device}:{code}", DEVICE_PREFIX)
            db.execute("INSERT INTO lb_device_bindings VALUES (?, ?, ?, ?, ?, 1)",
                       (device, platform, code, xuid, login))
        return {"status": "bound", "device_count": count + (not previous), "device_limit": DEVICE_LIMIT}

    def dispatch(self, operation: str, platform: str, key: str, payload: dict[str, Any]):
        if platform not in VIEW_OFFSETS:
            raise ApiError(400, "invalid_platform", "platform must be windows or android")
        device = _key_hash("device", key)
        store = self._configured_store()
        with closing(store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                """SELECT platform, code_hash, score_xuid FROM lb_device_bindings
                   WHERE device_hash = ? AND active = 1""", (device,)
            ).fetchone()
            if operation == "bind":
                return self._bind(db, device, platform, payload, previous)
            if operation == "unbind":
                db.execute("UPDATE lb_device_bindings SET active = 0 WHERE device_hash = ? AND platform = ?",
                           (device, platform))
                return {"status": "unbound"}
            if not previous or previous["platform"] != platform:
                raise ApiError(403, "device_unbound", "bind this device to a code first")
            if operation == "login":
                db.execute("UPDATE lb_device_bindings SET last_login = ? WHERE score_xuid = ?",
                           (time.time_ns(), previous["score_xuid"]))
                return {"title_id": self.title_id, "status": "logged_in"}
            name, windows, android = db.execute(
                "SELECT masked_code, windows_xuid, android_xuid FROM lb_accounts WHERE code_hash = ?",
                (previous["code_hash"],),
            ).fetchone()
            xuid = windows if platform == "windows" else android
            app = PrivateStatsApplication(_TransactionStore(store, db))
            return self._stats(app, operation, VIEW_OFFSETS[platform], payload,
                               xuid, previous["score_xuid"], name)

    @staticmethod
    def _stats(app, operation, offset, payload, xuid, score_xuid, name):
        if operation == "flush-stats":
            return app.flush_stats({**payload, "xuid": xuid})
        field = "views" if operation == "write-stats" else "specs"
        views = payload.get(field)
        if not isinstance(views, list) or not all(isinstance(view, dict) for view in views):
            raise ApiError(400, "invalid_payload", f"{field} must be an array of objects")
        mapped = [{**view, "view_id": _stored_view(view.get("view_id"), offset)} for view in views]
        if operation == "write-stats":
            result = app.write_stats({**payload, "views": mapped, "xuid": score_xuid, "gamertag": name})
            return {**result, "xuid": xuid}
        query = {**payload, "specs": mapped}
        if query.get("by_rank", True) is False and query.get("pivot") == int(LOCAL_XUID, 16):
            query["pivot"] = int(xuid, 16)
        aliases = query.get("xuids")
        if isinstance(aliases, list):
            query["xuids"] = [xuid if normalize_xuid(alias) == LOCAL_XUID else alias for alias in aliases]
        result = app.read_stats(query)
        for view in result["views"]:
            view["view_id"] -= offset
        return {**result, "owner_xuid": xuid}
