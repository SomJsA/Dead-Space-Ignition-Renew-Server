"""Bridge the existing game frame protocol to a WebRTC data channel."""

import asyncio
import base64
from concurrent.futures import TimeoutError as RequestTimeout
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import sys
from threading import Thread
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from hleig_private.app import ApiError
from hleig_private.http_server import ROOM_CONTROL_MEDIA_TYPE, ROOM_FRAME_MEDIA_TYPE, room_frame_body
from hleig_private.rooms import Room, Rooms, _guest
from lan_room import run_lan


OPERATIONS = {"inputs", "loaded", "finish", "leave", "state", "pause", "resume", "control-applied"}
CHANNEL = "hleig-frame-http-1"
MESSAGE_LIMIT = 16384
JSON_TYPE = "application/json"


def encode(message):
    return json.dumps(message, separators=(",", ":")).encode()


def json_error(status, code):
    return status, JSON_TYPE, encode({"error": {"code": code}})


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Coordinator:
    def __init__(self, ticket):
        origin = urlsplit(ticket["origin"])
        if (origin.scheme != "https" and (origin.scheme != "http" or origin.hostname != "127.0.0.1") or
                origin.username or origin.password or origin.path not in {"", "/"} or
                origin.query or origin.fragment or not origin.hostname):
            raise ValueError("Peer signaling requires HTTPS or IPv4 loopback")
        self.ticket = ticket
        self.origin = origin.geturl().rstrip("/")
        self.requester = build_opener(ProxyHandler({}), NoRedirect())

    def post(self, operation, data):
        ticket = self.ticket
        fields = {**data, "room_id": ticket["room_id"], "round": ticket["round"]}
        headers = {"Content-Type": JSON_TYPE, "Authorization": "Bearer " + ticket["token"]}
        if ticket["slot"] == 2:
            fields["guest_key"] = ticket["key"]
        else:
            headers.update({"X-HLEIG-Platform": ticket["platform"], "X-HLEIG-Device": ticket["key"]})
        request = Request(f"{self.origin}/v1/rooms/{operation}", encode(fields), headers)
        with self.requester.open(request, timeout=2) as response:
            body = response.read(MESSAGE_LIMIT + 1)
        if len(body) > MESSAGE_LIMIT:
            raise ValueError("Invalid signaling response")
        state = json.loads(body)
        if any(state[key] != ticket[key] for key in ("room_id", "round", "slot")):
            raise ValueError("Mismatched signaling response")
        return state


class LocalHost:
    def __init__(self, ticket):
        self.guest = secrets.token_hex(32)
        self.authority = Rooms(self)
        now = self.authority.clock()
        self.room = Room(
            ticket["room_id"], "host", ticket["compatibility"], ticket["mode"], ticket["level"],
            "", 0, {1: now, 2: now}, guest=_guest({"guest_key": self.guest}),
            phase="loading", round_number=ticket["round"], load_until=now + 300,
        )
        self.authority.rooms[self.room.room_id] = self.room

    @staticmethod
    def require_active_device(_platform, _device):
        return "host"

    def dispatch(self, slot, operation, accept, payload):
        if payload.get("room_id") != self.room.room_id:
            return json_error(404, "room_unavailable")
        if operation not in OPERATIONS:
            return json_error(404, "unknown_operation")
        request = {key: value for key, value in payload.items() if key != "guest_key"}
        if slot == 2:
            request["guest_key"] = self.guest
        try:
            result = self.authority.dispatch(operation, "", "", request)
        except ApiError as error:
            return error.status, JSON_TYPE, encode({"error": {"code": error.code}})
        packet = room_frame_body(operation, accept, result)
        return (200, accept, packet) if packet is not None else (200, JSON_TYPE, encode(result))


class Bridge:
    def __init__(self, ticket, coordinator):
        from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection

        self.ticket = ticket
        self.api = coordinator
        self.slot = ticket["slot"]
        self.host = LocalHost(ticket) if self.slot == 1 else None
        self.channel = None
        self.opened = asyncio.Event()
        self.pending = {}
        self.sequence = 0
        self.report = None
        self.sent_report = False
        self.ranking_ticket = None
        self.local_token = secrets.token_hex(32)
        servers = [RTCIceServer(urls=url) for url in os.getenv("HLEIG_P2P_STUN", "").split() if url]
        turn = os.getenv("HLEIG_P2P_TURN")
        if turn:
            servers.append(RTCIceServer(urls=turn, username=os.getenv("HLEIG_P2P_TURN_USER"),
                                        credential=os.getenv("HLEIG_P2P_TURN_PASSWORD")))
        self.connection = RTCPeerConnection(RTCConfiguration(iceServers=servers))
        self.connection.on("datachannel", self.attach)
        self.loop = asyncio.get_running_loop()

    def attach(self, channel):
        if channel.label != CHANNEL or self.channel is not None:
            channel.close()
            return
        self.channel = channel
        channel.on("open", self.opened.set)
        channel.on("message", self.message)
        if channel.readyState == "open":
            self.opened.set()

    def message(self, raw):
        if not isinstance(raw, bytes) or len(raw) > MESSAGE_LIMIT:
            return
        try:
            message = json.loads(raw)
            sequence = message["seq"]
            if type(sequence) is not int:
                return
            if self.host:
                status, content, body = self.host.dispatch(2, message["operation"], message["accept"],
                                                           message["payload"])
                self.channel.send(encode({"seq": sequence, "status": status, "content": content,
                                          "body": base64.b64encode(body).decode("ascii")}))
            else:
                answer = self.pending.get(sequence)
                if answer is not None and not answer.done():
                    body = base64.b64decode(message["body"], validate=True)
                    status, content = message["status"], message["content"]
                    if type(status) is int and 200 <= status <= 599 and content in {
                        JSON_TYPE, ROOM_CONTROL_MEDIA_TYPE, ROOM_FRAME_MEDIA_TYPE,
                    }:
                        answer.set_result((status, content, body))
        except (KeyError, TypeError, AttributeError, ValueError):
            return

    async def signal(self, **fields):
        return await asyncio.to_thread(self.api.post, "peer-signal", fields)

    async def connect(self):
        from aiortc import RTCSessionDescription

        if self.host:
            self.attach(self.connection.createDataChannel(CHANNEL))
            await self.connection.setLocalDescription(await self.connection.createOffer())
            state = await self.signal(sdp=self.connection.localDescription.sdp)
        else:
            state = await self.signal()
        while not state["remote_sdp"] and state["transport"] == "negotiating":
            await asyncio.sleep(0.2)
            state = await self.signal()
        if state["transport"] != "negotiating":
            return state
        await self.connection.setRemoteDescription(RTCSessionDescription(
            sdp=state["remote_sdp"], type="answer" if self.host else "offer"))
        if not self.host:
            await self.connection.setLocalDescription(await self.connection.createAnswer())
            state = await self.signal(sdp=self.connection.localDescription.sdp)
            if state["transport"] != "negotiating":
                return state
        await self.opened.wait()
        state = await self.signal(direct=True)
        while state["transport"] == "negotiating":
            await asyncio.sleep(0.2)
            state = await self.signal()
        return state

    async def request(self, operation, accept, payload):
        if self.host:
            result = self.host.dispatch(1, operation, accept, payload)
        else:
            if self.channel.readyState != "open" or len(self.pending) >= 8:
                return json_error(503, "peer_disconnected")
            self.sequence += 1
            sequence = self.sequence
            answer = self.pending[sequence] = self.loop.create_future()
            try:
                self.channel.send(encode({"seq": sequence, "operation": operation, "accept": accept,
                                          "payload": payload}))
                result = await asyncio.wait_for(answer, 1.25)
            except (TimeoutError, asyncio.TimeoutError):
                return json_error(503, "peer_timeout")
            finally:
                self.pending.pop(sequence, None)
        if result[0] == 200 and operation == "finish":
            self.report = {key: payload[key] for key in ("frame", "winner", "state_hash")}
            if self.ranking_ticket:
                self.report["ranking_ticket"] = self.ranking_ticket
        return result

    async def publish(self):
        if self.report is not None and not self.sent_report:
            await asyncio.to_thread(self.api.post, "peer-result", self.report)
            self.sent_report = True
        else:
            await asyncio.to_thread(self.api.post, "state", {})


class GameHttp(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def do_POST(self):
        bridge = self.server.bridge
        prefix, _, operation = self.path.rpartition("/")
        if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + bridge.local_token):
            status, content, body = json_error(401, "unauthorized")
        elif prefix != "/v1/rooms" or operation not in OPERATIONS:
            status, content, body = json_error(404, "unknown_operation")
        else:
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length <= MESSAGE_LIMIT:
                    raise ValueError("invalid body size")
                self.connection.settimeout(3)
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("invalid body")
                pending = asyncio.run_coroutine_threadsafe(
                    bridge.request(operation, self.headers.get("Accept", ""), payload), bridge.loop)
                status, content, body = pending.result(timeout=1.6)
            except (TypeError, ValueError):
                status, content, body = json_error(400, "invalid_request")
            except (RequestTimeout, TimeoutError, OSError):
                status, content, body = json_error(503, "peer_timeout")
        self.send_response(status)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(body)))
        if status != 200:
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)


async def run(ticket):
    bridge = Bridge(ticket, Coordinator(ticket))
    try:
        try:
            state = await asyncio.wait_for(bridge.connect(), 13)
        except (OSError, ValueError, asyncio.TimeoutError):
            state = await bridge.signal(direct=False)
        transport = state["transport"]
        if transport != "peer":
            print(encode({"transport": transport}).decode(), flush=True)
            return
        if bridge.channel is None or bridge.channel.readyState != "open":
            await asyncio.to_thread(bridge.api.post, "peer-result", {"abandoned": True})
            raise OSError("Peer connection closed during setup")
        bridge.ranking_ticket = state.get("ranking_ticket")
        stop = asyncio.Event()
        with ThreadingHTTPServer(("127.0.0.1", 0), GameHttp) as server:
            server.bridge = bridge
            Thread(target=server.serve_forever, daemon=True).start()
            def wait_for_parent():
                sys.stdin.buffer.read(1)
                bridge.loop.call_soon_threadsafe(stop.set)
            Thread(target=wait_for_parent, daemon=True).start()
            print(encode({"transport": "peer", "port": server.server_port,
                          "token": bridge.local_token}).decode(), flush=True)
            try:
                while not stop.is_set():
                    try:
                        await asyncio.wait_for(stop.wait(), 1)
                    except asyncio.TimeoutError:
                        try:
                            await bridge.publish()
                        except OSError:
                            pass
                try:
                    await asyncio.to_thread(bridge.api.post, "peer-result", bridge.report or {"abandoned": True})
                except OSError:
                    pass
            finally:
                server.shutdown()
    finally:
        await bridge.connection.close()


if __name__ == "__main__":
    # Keep the DTLS ClientHello within aiortc's BIO datagram size on OpenSSL 3.5+.
    os.environ["OPENSSL_CONF"] = str(Path(__file__).with_name("openssl-peer.cnf"))
    try:
        ticket = json.loads(sys.stdin.buffer.readline(MESSAGE_LIMIT))
        if ticket.get("transport") == "lan":
            run_lan(ticket)
        else:
            asyncio.run(run(ticket))
    except Exception as error:
        # Startup failures must not echo the ticket or either party's SDP.
        print(type(error).__name__, file=sys.stderr)
        sys.exit(1)
