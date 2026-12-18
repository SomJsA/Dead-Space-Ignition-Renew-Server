"""Exercise a LAN host and source-bound guest through the packaged sidecar protocol."""

import json
from http.client import HTTPConnection
import os
from pathlib import Path
import socket
import subprocess
import sys
import unittest

from lan_room import ROOM_CONTROL_MEDIA_TYPE


class LanRoomTest(unittest.TestCase):
    HOST = "127.0.0.2"
    GUEST = "127.0.0.3"
    BUILD = "a5" * 32
    STATE = "34" * 32
    KEY = "9f" * 32

    def start_sidecar(self, ticket):
        packed = os.environ.get("HLEIG_TEST_PEER_EXE")
        command = [packed] if packed else [sys.executable, "-B", "peer_client.py"]
        process = subprocess.Popen(
            command, cwd=Path(__file__).resolve().parents[1], text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

        def cleanup():
            try:
                process.stdin.close()
                process.wait(timeout=6)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)
                process.stdout.close()
                process.stderr.close()

        self.addCleanup(cleanup)
        process.stdin.write(json.dumps({"transport": "lan", **ticket}) + "\n")
        process.stdin.flush()
        line = process.stdout.readline()
        self.assertTrue(line, process.stderr.read() if not line else "")
        reply = json.loads(line)
        self.assertEqual(reply["transport"], "lan")
        return reply["port"], reply["token"]

    def setUp(self):
        with socket.socket() as listener:
            listener.bind((self.HOST, 0))
            self.port = listener.getsockname()[1]
        self.local_host = self.start_sidecar({"role": "host", "interface": self.HOST, "port": self.port})
        self.local_guest = self.start_sidecar(
            {"role": "guest", "interface": self.GUEST, "address": self.HOST, "port": self.port}
        )

    def post(self, endpoint, action, payload, accept="", address="127.0.0.1"):
        port, token = endpoint
        connection = HTTPConnection(address, port, timeout=4)
        try:
            headers = {"Content-Type": "application/json", "Accept": accept}
            if token:
                headers["Authorization"] = "Bearer " + token
            connection.request("POST", "/v1/rooms/" + action, json.dumps(payload), headers)
            with connection.getresponse() as response:
                data = response.read()
                return response.status, data if response.getheader("Content-Type") == accept else json.loads(data)
        finally:
            connection.close()

    def host(self, action, **payload):
        return self.post(self.local_host, action, payload)

    def guest(self, action, **payload):
        return self.post(self.local_guest, action, {"guest_key": self.KEY, **payload})

    def test_admit_and_finish_without_account(self):
        for mode in ("trace-route", "system-override", "hardware-crack"):
            with self.subTest(mode=mode):
                status, host = self.host("create", mode=mode, level=1, compatibility=self.BUILD,
                                         ranked=True, peer=True, lan_frontend="xbox")
                self.assertEqual(status, 200)
                room = {"room_id": host["room_id"]}
                code = {"invite": host["invite"], "compatibility": self.BUILD}
                self.assertEqual(self.guest("join", **{**code, "compatibility": "ab" * 32})[0], 409)
                self.assertEqual(self.guest("join", **code, ranked=True, peer=True, lan_frontend="godot")[0], 200)
                host = self.host("state", **room)[1]
                self.assertEqual([seat["lan_frontend"] for seat in host["players"]], ["xbox", "godot"])
                ready = {"ready": True, "revision": host["revision"]}
                self.assertEqual(self.guest("ready", **room, **ready)[1]["error"]["code"], "lan_approval_required")
                self.assertFalse(host["lan_admitted"])
                self.assertTrue(self.host("approve", **room, revision=host["revision"])[1]["lan_admitted"])
                host = self.host("ready", **room, **ready)[1]
                guest = self.guest("ready", **room, ready=True, revision=host["revision"])[1]
                ticket = self.host("start", **room, revision=guest["revision"])[1]
                self.assertEqual(ticket["phase"], "loading")
                self.assertNotIn("transport", ticket)
                key = {**room, "round": ticket["round"]}
                loaded = {**key, "mode": mode, "level": 1, "initial_state": self.STATE}
                self.assertEqual(self.host("loaded", **loaded)[1]["phase"], "loading")
                self.assertEqual(self.guest("loaded", **loaded)[1]["start_frame"], 0)
                frames = {**key, "after": -1, "frames": [{"frame": 0, "pad": "00" * 12}]}
                self.assertEqual(self.host("inputs", **frames)[0], 200)
                status, frame = self.post(self.local_guest, "inputs", {**frames, "guest_key": self.KEY},
                                          accept=ROOM_CONTROL_MEDIA_TYPE)
                self.assertEqual(status, 200)
                self.assertEqual(frame[:4], b"HLF2")
                result = {**key, "frame": 0, "winner": 2, "state_hash": self.STATE}
                self.assertEqual(self.guest("finish", **result)[1]["phase"], "finishing")
                summary = self.host("finish", **result)[1]["end"]
                self.assertEqual(summary, {"reason": "finished", "frame": 0, "winner": 2})
                self.assertEqual(self.guest("state", **room)[1]["end"], summary)
                self.assertEqual(self.host("leave", **key)[1]["phase"], "closed")

    def test_local_and_guest_permissions(self):
        self.assertEqual(self.post((self.local_host[0], ""), "create", {})[0], 401)
        self.assertEqual(self.post((self.port, ""), "create", {}, address=self.HOST)[0], 404)
        self.assertEqual(self.post((self.port, ""), "approve", {}, address=self.HOST)[0], 404)
        self.assertEqual(self.guest("start")[0], 404)
        self.assertEqual(self.post((self.port, ""), "state", {}, address=self.HOST)[0], 400)
        with self.assertRaises(OSError):
            self.post((self.port, ""), "join", {}, address=self.GUEST)
