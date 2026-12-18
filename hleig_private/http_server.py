"""Minimal standard-library HTTP server for the local compatibility API."""

from __future__ import annotations

import hmac
import json
import struct
import sys
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .app import ApiError, PrivateStatsApplication
from .db import StoreError
from . import device_api, rooms

MAX_REQUEST_BYTES = 256 * 1024
ROOM_FRAME_MEDIA_TYPE = "application/vnd.hleig.room-frame-v1"
ROOM_CONTROL_MEDIA_TYPE = "application/vnd.hleig.room-frame-v2"
ROOM_PHASES = ("waiting", "loading", "running", "pausing", "paused", "resuming",
               "finishing", "ended", "closed")


def _room_frame_response(result: dict[str, Any], controls: bool = False) -> bytes:
    frames = result.get("inputs", [])
    draft = result.get("trace", {}).get("draft", [])
    latency = result.get("latency", {})
    probes, receipts = latency.get("to_echo", []), latency.get("echoed", [])
    packet = bytearray(struct.pack(">4sIBBBBBB", b"HLF2" if controls else b"HLF1", result["round"], result["slot"],
                                   ROOM_PHASES.index(result["phase"]), len(frames), len(draft),
                                   len(probes), len(receipts)))
    for frame in frames:
        packet.extend(struct.pack(">I12s12s", frame["frame"], bytes.fromhex(frame["p1"]),
                                  bytes.fromhex(frame["p2"])))
    for frame in draft:
        packet.extend(struct.pack(">IB", frame["frame"], frame["bits"]))
    for nonce in (*probes, *receipts):
        packet.extend(bytes.fromhex(nonce))
    if controls:
        control = result["control"]
        if control:
            applied = sum(1 << (slot - 1) for slot in control["applied"])
            if control.get("recovering"):
                applied |= 4
            action = 1 if control["action"] == "pause" else 2
            packet.extend(struct.pack(">IIBBH", control["sequence"], control["frame"], action,
                                      applied, control["remaining_ms"]))
        else:
            packet.extend(bytes(12))
    return bytes(packet)


def room_frame_body(operation, accept, result):
    frames = {"inputs", "loaded", "finish"}
    controls = {"state", "pause", "resume", "control-applied"}
    if not ((accept == ROOM_FRAME_MEDIA_TYPE and operation in frames) or
            (accept == ROOM_CONTROL_MEDIA_TYPE and operation in frames | controls)):
        return None
    packet = _room_frame_response(result, controls=accept == ROOM_CONTROL_MEDIA_TYPE)
    if operation == "finish":
        packet += bytes((int((result["end"] or {}).get("reason") == "finished"),))
    return packet


class PrivateStatsServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        app: PrivateStatsApplication,
        token: str | None = None,
    ) -> None:
        self.app = app
        self.token = token
        self.device_boards = device_api.DeviceBoards(
            app.store.path.with_name(app.store.path.name + ".accounts.sqlite3"), app.store.title_id
        )
        self.rooms = rooms.Rooms(self.device_boards)
        super().__init__(server_address, PrivateStatsHandler)


class PrivateStatsHandler(BaseHTTPRequestHandler):
    server: PrivateStatsServer
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            return

    def log_message(self, format_string: str, *args: Any) -> None:
        sys.stderr.write(
            "%s - - [%s] %s\n"
            % (self.client_address[0], self.log_date_time_string(), format_string % args)
        )

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        close_connection: bool = False,
    ) -> None:
        close_connection = close_connection or self._has_unconsumed_body()
        if close_connection:
            self.close_connection = True
        encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self._send_body(status, "application/json; charset=utf-8", encoded, close_connection)

    def _send_body(self, status: int, media_type: str, encoded: bytes, close_connection: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if close_connection:
            self.send_header("Connection", "close")
        if status == HTTPStatus.UNAUTHORIZED:
            self.send_header("WWW-Authenticate", 'Bearer realm="hleig-private"')
        self.end_headers()
        self.wfile.write(encoded)

    def _has_unconsumed_body(self) -> bool:
        if getattr(self, "_request_body_consumed", False):
            return False
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return False
        try:
            return int(raw_length) > 0
        except ValueError:
            return True

    def _send_error(
        self,
        status: int,
        code: str,
        message: str,
        *,
        close_connection: bool = False,
    ) -> None:
        self._send_json(
            status,
            {"error": {"code": code, "message": message}},
            close_connection=close_connection,
        )

    def _authorized(self) -> bool:
        if not self.server.token:
            return True
        header = self.headers.get("Authorization", "")
        scheme, _, supplied = header.partition(" ")
        if scheme.lower() != "bearer":
            return False
        try:
            supplied_bytes = supplied.strip().encode("utf-8")
            token_bytes = self.server.token.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return hmac.compare_digest(supplied_bytes, token_bytes)

    def _require_authorized(self) -> bool:
        if self._authorized():
            return True
        self._send_error(
            HTTPStatus.UNAUTHORIZED,
            "unauthorized",
            "bearer token required",
        )
        return False

    def _read_json(self) -> dict[str, Any]:
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("application/json"):
            raise ApiError(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "unsupported_media_type",
                "Content-Type must be application/json",
            )
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ApiError(HTTPStatus.LENGTH_REQUIRED, "length_required", "Content-Length required")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ApiError(
                HTTPStatus.BAD_REQUEST, "invalid_content_length", "invalid Content-Length"
            ) from exc
        if length <= 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "empty_body", "request body is empty")
        if length > MAX_REQUEST_BYTES:
            raise ApiError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "payload_too_large",
                f"request body exceeds {MAX_REQUEST_BYTES} bytes",
            )
        body = self.rfile.read(length)
        self._request_body_consumed = True
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_json", "request body is not valid JSON") from exc
        if not isinstance(decoded, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_payload", "JSON root must be an object")
        return decoded

    def _dispatch(self, method: str) -> None:
        self._request_body_consumed = False
        split = urlsplit(self.path)
        path = split.path.rstrip("/") or "/"
        query = parse_qs(split.query, keep_blank_values=True)

        if method == "GET" and path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "hleig-private-stats-compat",
                    "live_compatible": False,
                },
            )
            return

        if not self._require_authorized():
            return

        try:
            if method == "GET" and path == "/v1/info":
                info = self.server.app.info()
                info["rooms"] = {
                    "enabled": True,
                    "modes": sorted(rooms.MODES),
                    "frame_media_types": [ROOM_FRAME_MEDIA_TYPE, ROOM_CONTROL_MEDIA_TYPE],
                }
                self._send_json(HTTPStatus.OK, info)
                return

            if method == "GET" and path == "/v1/leaderboard":
                view_id = self._query_int(query, "view_id", 1, 0xFFFFFFFF)
                columns = self._query_columns(query)
                limit = self._query_int(query, "limit", 1, 100, default=100)
                xuids = query.get("xuid", []) + query.get("xuids", [])
                if xuids:
                    xuids = [item for group in xuids for item in group.split(",") if item]
                order = query.get("order", ["asc"])[0]
                result = self.server.app.leaderboard(
                    view_id, columns, limit, xuids or None, order
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if method == "GET" and path.startswith("/v1/leaderboard/"):
                raw_view_id = unquote(path.rsplit("/", 1)[-1])
                view_id = self._parse_int(raw_view_id, "view_id", 1, 0xFFFFFFFF)
                columns = self._query_columns(query)
                limit = self._query_int(query, "limit", 1, 100, default=100)
                xuids = query.get("xuid", []) + query.get("xuids", [])
                if xuids:
                    xuids = [item for group in xuids for item in group.split(",") if item]
                order = query.get("order", ["asc"])[0]
                result = self.server.app.leaderboard(
                    view_id, columns, limit, xuids or None, order
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if method == "GET" and path == "/v1/achievements":
                xuid_values = query.get("xuid", [])
                if not xuid_values:
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST, "invalid_query", "xuid query parameter required"
                    )
                self._send_json(
                    HTTPStatus.OK,
                    self.server.app.list_achievements(xuid_values[0]),
                )
                return

            if method == "POST":
                payload = self._read_json()
                room_operation = path.removeprefix("/v1/rooms/")
                if path.startswith("/v1/rooms/") and room_operation in rooms.OPERATIONS:
                    result = self.server.rooms.dispatch(
                        room_operation, self.headers.get("X-HLEIG-Platform", ""),
                        self.headers.get("X-HLEIG-Device", ""), payload,
                    )
                    accept = self.headers.get("Accept")
                    packet = room_frame_body(room_operation, accept, result)
                    if packet is not None:
                        self._send_body(HTTPStatus.OK, accept, packet)
                    else:
                        self._send_json(HTTPStatus.OK, result)
                    return
                operation = path.removeprefix("/v2/xam/")
                if path.startswith("/v2/xam/") and operation in device_api.OPERATIONS:
                    result = self.server.device_boards.dispatch(
                        operation,
                        self.headers.get("X-HLEIG-Platform", ""),
                        self.headers.get("X-HLEIG-Device", ""),
                        payload,
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return
                submit_view_id = self._submit_view_id(path)
                if submit_view_id is not None:
                    device_api.require_legacy_owner(payload, submit_view_id)
                    self._send_json(
                        HTTPStatus.OK,
                        self.server.app.submit_score(submit_view_id, payload),
                    )
                    return
                if path in {"/v1/stats/write", "/v1/xam/write-stats"}:
                    device_api.require_legacy_owner(payload)
                    self._send_json(HTTPStatus.OK, self.server.app.write_stats(payload))
                    return
                if path in {"/v1/stats/read", "/v1/xam/read-stats"}:
                    self._send_json(HTTPStatus.OK, self.server.app.read_stats(payload))
                    return
                if path == "/v1/xam/flush-stats":
                    device_api.require_legacy_owner(payload)
                    self._send_json(HTTPStatus.OK, self.server.app.flush_stats(payload))
                    return
                if path == "/v1/achievements/unlock":
                    self._send_json(
                        HTTPStatus.OK,
                        self.server.app.unlock_achievement(payload),
                    )
                    return

            self._send_error(HTTPStatus.NOT_FOUND, "not_found", "route not found")
        except ApiError as exc:
            self._send_error(exc.status, exc.code, exc.message)
        except StoreError as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_payload", str(exc))
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal_error",
                "internal server error",
            )

    @staticmethod
    def _parse_int(value: str, label: str, minimum: int, maximum: int) -> int:
        try:
            parsed = int(value, 0)
        except ValueError as exc:
            raise ApiError(
                HTTPStatus.BAD_REQUEST, "invalid_query", f"{label} must be an integer"
            ) from exc
        if parsed < minimum or parsed > maximum:
            raise ApiError(
                HTTPStatus.BAD_REQUEST,
                "invalid_query",
                f"{label} must be in the range {minimum}..{maximum}",
            )
        return parsed

    @classmethod
    def _query_int(
        cls,
        query: dict[str, list[str]],
        name: str,
        minimum: int,
        maximum: int,
        default: int | None = None,
    ) -> int:
        values = query.get(name)
        if not values:
            if default is None:
                raise ApiError(
                    HTTPStatus.BAD_REQUEST, "invalid_query", f"{name} query parameter required"
                )
            return default
        return cls._parse_int(values[0], name, minimum, maximum)

    @classmethod
    def _query_columns(cls, query: dict[str, list[str]]) -> list[int]:
        values = query.get("columns")
        if not values:
            return [2]
        columns = [item.strip() for item in values[0].split(",") if item.strip()]
        if not columns or len(columns) > 64:
            raise ApiError(
                HTTPStatus.BAD_REQUEST, "invalid_query", "columns must contain 1..64 ids"
            )
        return [cls._parse_int(column, "column", 1, 0xFFFF) for column in columns]

    @classmethod
    def _submit_view_id(cls, path: str) -> int | None:
        parts = [part for part in path.split("/") if part]
        if len(parts) != 4 or parts[:2] != ["v1", "leaderboard"] or parts[3] != "submit":
            return None
        return cls._parse_int(unquote(parts[2]), "view_id", 1, 0xFFFFFFFF)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._send_error(
            HTTPStatus.METHOD_NOT_ALLOWED,
            "method_not_allowed",
            "method not allowed",
            close_connection=True,
        )

    def do_DELETE(self) -> None:
        self._send_error(
            HTTPStatus.METHOD_NOT_ALLOWED,
            "method_not_allowed",
            "method not allowed",
            close_connection=True,
        )
