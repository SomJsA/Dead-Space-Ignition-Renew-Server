import unittest
from concurrent.futures import ThreadPoolExecutor
from hleig_private.rooms import Rooms
from hleig_private.app import ApiError


class QuickMatchTests(unittest.TestCase):
    def setUp(self):
        self.now = 1
        self.rooms = Rooms(self, clock=lambda: self.now)

    def require_active_device(self, platform, key):
        if not key:
            raise ApiError(403, "device_not_bound", "missing device")
        return key

    def join(self, key, action="quick", **more):
        fields = dict(compatibility="a"*64, mode="hardware-crack", level=1, frontend="xbox", peer=True)
        if action != "create":
            fields["guest_key"] = ("%064x" % ord(key)) if key else "0"*64
        return self.rooms.dispatch(action, "windows", key, dict(fields, **more))

    def test_match_and_retry(self):
        host = self.join("a")
        self.assertNotIn("invite", host)
        guest = self.join("b", frontend="godot")
        self.assertEqual(host["room_id"], guest["room_id"])
        self.assertEqual(guest["slot"], 2)
        self.assertEqual(self.join("b")["slot"], 2)
        self.assertEqual(self.join("a")["players"][1]["frontend"], "godot")
        with self.assertRaises(ApiError):
            self.join("b", guest_key="8"*64)
        with self.assertRaises(ApiError):
            self.join("a", "create")

    def test_never_match_private_or_stale(self):
        invite = self.join("a", "create")
        queued = self.join("b")
        self.assertNotEqual(invite["room_id"], queued["room_id"])
        self.now += 17
        self.assertNotEqual(queued["room_id"], self.join("c")["room_id"])

    def test_no_incompatible_room(self):
        rows = [self.join("a"), self.join("b", level=2), self.join("c", mode="trace-route"),
                self.join("d", compatibility="b"*64)]
        self.assertEqual(len({r["room_id"] for r in rows}), 4)
        for bad in [dict(frontend="godot",level=2),dict(ranked=True),dict(level=6)]:
            with self.assertRaises(ApiError):
                self.join("e",**bad)
        with self.assertRaises(ApiError):
            self.join("")

    def test_concurrent_pairs(self):
        with ThreadPoolExecutor(8) as pool:
            rooms = list(pool.map(self.join,"abcdefgh"))
        self.assertEqual(len({r["room_id"] for r in rooms}),4)
        self.assertEqual(sum(r["slot"]==2 for r in rooms),4)
