"""Run a temporary two-player room over one explicitly selected IPv4 interface."""

from contextlib import ExitStack
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from threading import BoundedSemaphore, Lock, Thread
import hmac
import json
import secrets
import socket
import sys

from hleig_private.app import ApiError
from hleig_private.http_server import ROOM_CONTROL_MEDIA_TYPE, ROOM_FRAME_MEDIA_TYPE, room_frame_body
from hleig_private.rooms import Rooms


DEFAULT_PORT = 27878
MAX_BODY = 16384
JSON_TYPE = "application/json"
ROOM_PATH = "/v1/rooms/"
GUEST_ACTIONS = {"join", "state", "ready", "leave", "loaded", "inputs", "pause",
                 "resume", "control-applied", "finish"}
HOST_ACTIONS = GUEST_ACTIONS | {"create", "configure", "start", "reset", "approve"}
PENDING_ACTIONS = {"join", "state", "leave"}


def _address(value):
    address = IPv4Address(value)
    if address.is_unspecified or address.is_multicast or address.is_reserved:
        raise ValueError("An individual IPv4 address is required")
    return str(address)


def _json(data):
    return json.dumps(data, separators=(",", ":")).encode("utf-8")


def _error(status, code):
    return status, JSON_TYPE, _json({"error": {"code": code}})


class LocalRoom:
    def __init__(self):
        self.rooms = Rooms(self)
        self.lock = Lock()
        self.admitted = None
        self.frontends = {}

    @staticmethod
    def require_active_device(_platform, _key):
        return "lan-host"

    def dispatch(self, guest, action, accept, payload):
        if action not in (GUEST_ACTIONS if guest else HOST_ACTIONS - {"join"}):
            return _error(404, "unknown_operation")
        # Local-only matches must never acquire a public eligibility ticket.
        payload = dict(payload)
        frontend = payload.pop("lan_frontend", "")
        if frontend not in ("xbox", "godot"):
            frontend = ""
        payload.update(peer=False, ranked=False)
        if not guest:
            payload.pop("guest_key", None)
        try:
            with self.lock:
                if guest and not payload.get("guest_key"):
                    return _error(400, "invalid_guest_key")
                room = next((room for room in self.rooms.rooms.values() if room.phase != "closed"), None)
                if room is None:
                    self.frontends.clear()
                elif room.guest is None:
                    self.frontends.pop(2, None)
                if room is not None and (room.guest is None or room.guest is not self.admitted):
                    self.admitted = None
                if guest and self.admitted is None and action not in PENDING_ACTIONS:
                    return _error(409, "lan_approval_required")
                if action == "approve":
                    result = self.rooms.dispatch("state", "", "", payload)
                    if (room is None or room.phase != "waiting" or room.guest is None or
                            not result["players"][1]["connected"] or
                            payload.get("revision") != result["revision"]):
                        return _error(409, "room_changed")
                    self.admitted = room.guest
                else:
                    result = self.rooms.dispatch(action, "", "", payload)
                    if action in {"create", "join"}:
                        self.frontends[result["slot"]] = frontend
                room = self.rooms.rooms[result["room_id"]]
                result["lan_admitted"] = room.guest is not None and self.admitted is room.guest
                for player in result["players"]:
                    player["lan_frontend"] = self.frontends.get(player["slot"], "")
            frame = room_frame_body(action, accept, result)
            if frame is not None:
                return 200, accept, frame
            return 200, JSON_TYPE, _json(result)
        except ApiError as error:
            return _error(error.status, error.code)


class RoomHttp(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *_args):
        pass

    def finish(self):
        try:
            super().finish()
        finally:
            if hasattr(self, "remote"):
                self.remote.close()

    def do_POST(self):
        server = self.server
        if server.token and not hmac.compare_digest(
            self.headers.get("Authorization", "").encode("utf-8"), ("Bearer " + server.token).encode("ascii")
        ):
            self.respond(_error(401, "unauthorized"))
            return
        action = self.path[len(ROOM_PATH):] if self.path.startswith(ROOM_PATH) else ""
        if action not in HOST_ACTIONS:
            self.respond(_error(404, "unknown_operation"))
            return
        try:
            length = int(self.headers["Content-Length"])
            if self.headers.get("Transfer-Encoding") or not 0 < length <= MAX_BODY:
                raise ValueError
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError
        except (TypeError, ValueError):
            self.respond(_error(400, "invalid_request"))
            return
        accept = self.headers.get("Accept", "")
        if server.destination is None:
            result = server.room.dispatch(not server.token, action, accept, payload)
        else:
            result = self.forward(action, accept, body)
        self.respond(result)

    def forward(self, action, accept, body):
        if action not in GUEST_ACTIONS:
            return _error(404, "unknown_operation")
        if not hasattr(self, "remote"):
            self.remote = HTTPConnection(*self.server.destination, timeout=2.5,
                                         source_address=(self.server.interface, 0))
        try:
            self.remote.request("POST", ROOM_PATH + action, body,
                                {"Content-Type": JSON_TYPE, "Accept": accept})
            with self.remote.getresponse() as response:
                data = response.read(MAX_BODY + 1)
                content = response.headers.get_content_type()
                if len(data) > MAX_BODY or content not in {JSON_TYPE, ROOM_FRAME_MEDIA_TYPE, ROOM_CONTROL_MEDIA_TYPE}:
                    return _error(502, "bad_response")
                return response.status, content, data
        except (OSError, HTTPException):
            self.remote.close()
            return _error(503, "peer_timeout")

    def respond(self, result):
        status, content, body = result
        # Close rejected requests because an unread body can still be on the socket.
        if status >= 400:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


class RoomServer(ThreadingHTTPServer):
    def __init__(self, endpoint, *, token="", room=None, destination=None, interface=None):
        self.token = token
        self.room = room
        self.destination = destination
        self.interface = interface
        self.slots = BoundedSemaphore(16)
        super().__init__(endpoint, RoomHttp)

    def process_request(self, request, address):
        request.settimeout(4)
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


class LanSession:
    """Own the loopback endpoint and, for a host, the listener on the selected IPv4 address."""

    def __init__(self, ticket):
        interface = _address(ticket["interface"])
        port = ticket.get("port", DEFAULT_PORT)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid LAN port")
        role = ticket["role"]
        token = secrets.token_hex(32)
        with ExitStack() as stack:
            if role == "host":
                room = LocalRoom()
                external = stack.enter_context(RoomServer((interface, port), room=room))
                destination = None
            elif role == "guest":
                room = external = None
                destination = (_address(ticket["address"]), port)
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as selected:
                    selected.bind((interface, 0))
            else:
                raise ValueError("Invalid LAN role")

            local = stack.enter_context(RoomServer(("127.0.0.1", 0), token=token, room=room,
                                                   destination=destination, interface=interface))
            for server in (local, external) if external else (local,):
                Thread(target=server.serve_forever, daemon=True).start()
                stack.callback(server.shutdown)
            self.endpoint = {"transport": "lan", "port": local.server_port, "token": token}
            self._stack = stack.pop_all()

    def close(self):
        self._stack.close()


def start_embedded_lan(ticket_json):
    return LanSession(json.loads(ticket_json))


def run_lan(ticket):
    session = LanSession(ticket)
    try:
        print(_json(session.endpoint).decode(), flush=True)
        sys.stdin.buffer.read(1)
    finally:
        session.close()
