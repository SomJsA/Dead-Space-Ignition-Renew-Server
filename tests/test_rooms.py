"""Exercise the self-hosted lobby through the same HTTP API as the launchers."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import struct
import tempfile
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from hleig_private.app import PrivateStatsApplication
from hleig_private.db import LeaderboardStore
from hleig_private.http_server import PrivateStatsServer, ROOM_CONTROL_MEDIA_TYPE, ROOM_FRAME_MEDIA_TYPE


class RoomsTest(unittest.TestCase):
    BUILD = "a5" * 32
    STATE = "34" * 32
    HOST = "cd" * 32
    GUEST = "9f" * 32
    TOKEN = "local-room-tests"

    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        app = PrivateStatsApplication(LeaderboardStore(Path(data.name) / "score.sqlite3"))
        self.server = PrivateStatsServer(("127.0.0.1", 0), app, self.TOKEN)
        self.now = 1000
        self.server.rooms.clock = lambda: self.now
        thread = Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, path, body, *, device=None, token=TOKEN, frame_wire=False):
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
        if device is not None:
            headers.update({"X-HLEIG-Device": device, "X-HLEIG-Platform": "windows"})
        if frame_wire:
            headers["Accept"] = ROOM_CONTROL_MEDIA_TYPE if frame_wire == 2 else ROOM_FRAME_MEDIA_TYPE
        url = f"http://127.0.0.1:{self.server.server_port}{path}"
        with urlopen(Request(url, json.dumps(body).encode(), headers), timeout=5) as response:
            if frame_wire:
                self.assertEqual(response.headers["Content-Type"], headers["Accept"])
                return response.read()
            return json.load(response)

    def host(self, action, **payload):
        return self.post("/v1/rooms/" + action, payload, device=self.HOST)

    def guest(self, action, **payload):
        return self.post("/v1/rooms/" + action, {"guest_key": self.GUEST, **payload})

    def reject(self, status, code, action, *args, **kwargs):
        with self.assertRaises(HTTPError) as failure:
            action(*args, **kwargs)
        self.assertEqual(failure.exception.code, status)
        with failure.exception as response:
            self.assertEqual(json.load(response)["error"]["code"], code)

    def create(self, level=1, mode="trace-route"):
        account = {"code_key": "11" * 32, "masked_code": "123***789"}
        self.post("/v2/xam/bind", account, device=self.HOST)
        return self.host("create", mode=mode, level=level, compatibility=self.BUILD)

    def begin_loading(self, level=1, mode="trace-route"):
        h = self.create(level, mode)
        room = h["room_id"]
        joined = self.guest("join", invite=h["invite"], compatibility=self.BUILD)
        self.assertEqual((h["slot"], joined["slot"]), (1, 2))
        h = self.host("ready", room_id=room, revision=joined["revision"], ready=True)
        g = self.guest("ready", room_id=room, revision=h["revision"], ready=True)
        h = self.host("start", room_id=room, revision=g["revision"])
        self.assertEqual((h["phase"], h["round"]), ("loading", 1))
        self.assertNotIn("start_frame", h)
        return room

    def start(self):
        room = self.begin_loading()
        arguments = self.load_report(room)
        self.assertEqual(self.host("loaded", **arguments)["phase"], "loading")
        g = self.guest("loaded", **arguments)
        self.assertEqual((g["phase"], g["start_frame"]), ("running", 0))
        self.assertEqual(self.host("loaded", **arguments)["phase"], "running")
        return room

    def load_report(self, room, **changes):
        return {"room_id": room, "round": 1, "mode": "trace-route", "level": 1,
                "initial_state": self.STATE, **changes}

    def test_invitation_seats_readiness_controls_and_return(self):
        room = self.start()
        key = {"room_id": room, "round": 1}
        arguments = {**key, "frame": 0}
        pending = self.guest("pause", **arguments, after_control=0)
        self.assertEqual((pending["phase"], pending["control"]["requested_by"]), ("pausing", 2))
        second = self.host("pause", **key, frame=1, after_control=0)
        self.assertEqual(second["control"], pending["control"])
        ack = {**arguments, "sequence": pending["control"]["sequence"], "state_hash": self.STATE}
        self.reject(409, "frame_pending", self.guest, "control-applied", **ack)
        sample = [{"frame": 0, "pad": "00" * 12}]
        self.host("inputs", **key, after=-1, frames=sample)
        self.guest("inputs", **key, after=-1, frames=sample)
        self.assertEqual(self.guest("control-applied", **ack)["phase"], "pausing")
        self.assertEqual(self.host("control-applied", **ack)["phase"], "paused")
        resume = self.host("resume", **arguments, after_control=1)
        ack["sequence"] = resume["control"]["sequence"]
        pending = self.host("control-applied", **ack)
        self.assertEqual((pending["phase"], pending["control"]["remaining_ms"]), ("resuming", 0))
        self.now += 4
        pending = self.guest("state", room_id=room)
        self.assertEqual((pending["phase"], pending["control"]["applied"], pending["control"]["remaining_ms"]),
                         ("resuming", [1], 0))
        countdown = self.guest("control-applied", **ack)
        self.assertEqual((countdown["phase"], countdown["control"]["remaining_ms"]), ("resuming", 3000))
        self.now += 2.5
        self.assertEqual(self.guest("resume", **arguments, after_control=1)["control"]["remaining_ms"], 500)
        self.assertEqual(self.guest("control-applied", **ack)["control"]["remaining_ms"], 500)
        self.assertEqual(self.host("state", room_id=room)["control"]["remaining_ms"], 500)
        self.now += .5
        self.assertEqual(self.guest("state", room_id=room)["phase"], "running")
        self.reject(409, "control_changed", self.guest, "pause", **arguments, after_control=0)

        result = {**arguments, "winner": 2, "state_hash": self.STATE}
        self.assertEqual(self.guest("finish", **result)["phase"], "finishing")
        finished = self.host("finish", **result)
        self.assertEqual(finished["end"], {"reason": "finished", "frame": 0, "winner": 2})
        self.assertEqual(self.guest("state", room_id=room)["end"], finished["end"])
        for player in (self.host, self.guest):
            after_close = player("leave", **key, closing_game=True)
            self.assertEqual(after_close["end"], finished["end"])
            self.assertTrue(all(member["joined"] for member in after_close["players"]))
        new = self.host("reset", room_id=room, revision=finished["revision"])
        self.assertEqual(new["phase"], "waiting")
        self.assertEqual([(p["joined"], p["ready"]) for p in new["players"]], [(True, False), (True, False)])
        self.guest("leave", **key)
        self.assertFalse(self.host("state", room_id=room)["players"][1]["joined"])

    def test_stalled_game_input_requires_new_samples_after_shared_countdown(self):
        room = self.begin_loading()
        loaded = self.load_report(room, recover_stale_inputs=True)
        self.host("loaded", **loaded)
        self.guest("loaded", **loaded)
        key = {"room_id": room, "round": 1, "wait_at_boundary": True}
        neutral = "00" * 12
        stale = [{"frame": 1, "pad": "11" * 12}]
        start = [{"frame": 0, "pad": neutral}]
        self.host("inputs", **key, after=-1, after_control=0, frames=start)
        self.guest("inputs", **key, after=-1, after_control=0, frames=start)
        self.now += 1.5
        ahead = self.host("inputs", **key, after=0, after_control=0, frames=stale)
        self.assertEqual((ahead["phase"], ahead["next_frame"]), ("running", 1))
        self.now += .5
        self.guest("state", room_id=room)
        held = self.host("inputs", **key, after=0, after_control=0, frames=stale)
        self.assertEqual((held["phase"], held["next_frame"]), ("pausing", 1))
        self.assertTrue(held["control"]["recovering"])
        self.assertEqual((held["control"]["frame"], held["control"]["requested_by"]), (0, 2))
        self.assertTrue(held["players"][1]["connected"])
        wire = self.post("/v1/rooms/inputs", {**key, "guest_key": self.GUEST, "after": -1,
                         "after_control": 0, "frames": stale}, frame_wire=2)
        self.assertEqual(struct.unpack(">IIBBH", wire[-12:]), (1, 0, 1, 4, 0))

        ack = {"room_id": room, "round": 1, "frame": 0, "sequence": 1, "state_hash": self.STATE}
        self.assertEqual(self.host("control-applied", **ack)["phase"], "pausing")
        recovery = self.guest("control-applied", **ack)
        self.assertEqual((recovery["phase"], recovery["control"]["action"]), ("resuming", "resume"))
        self.assertTrue(recovery["control"]["recovering"])
        self.assertEqual(recovery["control"]["remaining_ms"], 0)
        ack["sequence"] = 2
        self.host("control-applied", **ack)
        armed = self.guest("control-applied", **ack)
        self.assertEqual(armed["control"]["remaining_ms"], 3000)
        self.now += 2.9
        self.assertEqual(self.host("inputs", **key, after=0, after_control=2, frames=stale)["next_frame"], 1)
        self.now += .11
        self.assertEqual(self.guest("inputs", **key, after=0, after_control=0, frames=stale)["next_frame"], 1)

        fresh = [{"frame": 1, "pad": neutral}]
        self.host("inputs", **key, after=0, after_control=2, frames=fresh)
        resumed = self.guest("inputs", **key, after=0, after_control=2, frames=fresh)
        self.assertEqual(resumed["inputs"], [{"frame": 1, "p1": neutral, "p2": neutral}])

    def test_stalled_input_recovery_requires_both_seats_to_support_it(self):
        room = self.begin_loading()
        self.host("loaded", **self.load_report(room, recover_stale_inputs=True))
        self.guest("loaded", **self.load_report(room))
        sample = [{"frame": 0, "pad": "00" * 12}]
        key = {"room_id": room, "round": 1}
        self.host("inputs", **key, after=-1, frames=sample)
        self.guest("inputs", **key, after=-1, frames=sample)
        self.now += 4
        self.assertEqual(self.host("inputs", **key, after=0, frames=[])["phase"], "running")

    def test_resume_after_a_connection_gap_requires_a_fresh_countdown(self):
        room = self.start()
        key = {"room_id": room, "round": 1}
        sample = [{"frame": 0, "pad": "00" * 12}]
        self.host("inputs", **key, after=-1, frames=sample)
        self.guest("inputs", **key, after=-1, frames=sample)
        self.host("pause", **key, after_control=0)
        ack = {**key, "frame": 0, "sequence": 1, "state_hash": self.STATE}
        self.host("control-applied", **ack)
        self.guest("control-applied", **ack)
        self.host("resume", **key, frame=0, after_control=1)
        ack["sequence"] = 2
        self.host("control-applied", **ack)
        self.assertEqual(self.guest("control-applied", **ack)["control"]["remaining_ms"], 3000)

        self.now += 16
        frame = {**key, "after": 0, "frames": [{"frame": 1, "pad": "00" * 12}],
                 "wait_at_boundary": True, "after_control": 2}
        held = self.guest("inputs", **frame)
        self.assertEqual((held["phase"], held["control"]["remaining_ms"], held["inputs"]), ("resuming", 0, []))
        restarted = self.host("inputs", **frame)
        self.assertEqual((restarted["phase"], restarted["control"]["remaining_ms"], restarted["inputs"]),
                         ("resuming", 3000, []))
        self.now += 2.5
        held = self.guest("inputs", **frame)
        self.assertEqual((held["phase"], held["next_frame"], held["inputs"]), ("resuming", 1, []))
        self.now += .5
        self.assertEqual(self.host("inputs", **frame)["inputs"], [])
        resumed = self.guest("inputs", **frame)
        self.assertEqual(resumed["phase"], "running")
        self.assertEqual(resumed["inputs"], [{"frame": 1, "p1": "00" * 12, "p2": "00" * 12}])

    def test_native_countdown_holds_the_boundary_and_ignores_old_steering(self):
        room = self.start()
        key = {"room_id": room, "round": 1}
        sample = [{"frame": 0, "pad": "00" * 12}]
        self.host("inputs", **key, after=-1, frames=sample)
        self.guest("inputs", **key, after=-1, frames=sample)
        stale = [{"frame": 1, "pad": "11" * 12}]
        self.host("inputs", **key, after=0, frames=stale, wait_at_boundary=True, after_control=0)
        paused = self.guest("pause", **key, after_control=0)
        self.assertEqual((paused["control"]["frame"], paused["control"]["sequence"]), (0, 1))
        ack = {**key, "frame": 0, "sequence": 1, "state_hash": self.STATE}
        self.host("control-applied", **ack)
        self.guest("control-applied", **ack)
        packet = self.post("/v1/rooms/state", key, device=self.HOST, frame_wire=2)
        self.assertEqual(struct.unpack(">4sIBBBBBBIIBBH", packet),
                         (b"HLF2", 1, 1, 4, 0, 0, 0, 0, 1, 0, 1, 3, 0))

        self.host("resume", **key, frame=0, after_control=1)
        ack["sequence"] = 2
        self.host("control-applied", **ack)
        packet = self.post("/v1/rooms/control-applied", {**ack, "guest_key": self.GUEST}, frame_wire=2)
        self.assertEqual(struct.unpack(">4sIBBBBBBIIBBH", packet),
                         (b"HLF2", 1, 2, 5, 0, 0, 0, 0, 2, 0, 2, 3, 3000))
        self.now += 2.9
        for post in (self.host, self.guest):
            held = post("inputs", **key, after=0, frames=stale, wait_at_boundary=True, after_control=2)
            self.assertEqual((held["phase"], held["next_frame"], held["inputs"]), ("resuming", 1, []))
        self.now += .1
        self.host("inputs", **key, after=0, frames=stale, wait_at_boundary=True, after_control=1)
        fresh = [{"frame": 1, "pad": "00" * 12}]
        waiting = self.guest("inputs", **key, after=0, frames=fresh, wait_at_boundary=True, after_control=2)
        self.assertEqual((waiting["phase"], waiting["next_frame"], waiting["inputs"]), ("running", 1, []))
        paired = self.host("inputs", **key, after=0, frames=fresh, wait_at_boundary=True, after_control=2)
        self.assertEqual(paired["inputs"], [{"frame": 1, "p1": fresh[0]["pad"], "p2": fresh[0]["pad"]}])

    def test_mismatched_checkpoint_ends_round_before_countdown(self):
        room = self.start()
        key = {"room_id": room, "round": 1}
        sample = [{"frame": 0, "pad": "00" * 12}]
        self.host("inputs", **key, after=-1, frames=sample)
        self.guest("inputs", **key, after=-1, frames=sample)
        self.host("pause", **key, after_control=0)
        ack = {**key, "frame": 0, "sequence": 1, "state_hash": self.STATE}
        self.host("control-applied", **ack)
        self.guest("control-applied", **ack)
        self.host("resume", **key, frame=0, after_control=1)
        ack["sequence"] = 2
        self.host("control-applied", **ack)
        disagreement = self.guest("control-applied", **{**ack, "state_hash": self.BUILD})
        self.assertEqual((disagreement["phase"], disagreement["control"]["remaining_ms"]), ("ended", 0))
        self.assertEqual(disagreement["end"], {"reason": "control_state_mismatch", "frame": 0})
        self.now += 3.5
        self.assertEqual(self.host("state", room_id=room)["phase"], "ended")

    def test_both_slots_get_the_same_ordered_pairs_and_retries(self):
        room = self.start()
        key = {"room_id": room, "round": 1}
        host_input = [{"frame": 1, "pad": "02" * 12}, {"frame": 0, "pad": "01" * 12}]
        guest_input = [{"frame": 1, "pad": "04" * 12}, {"frame": 0, "pad": "03" * 12}]
        self.assertFalse(self.host("inputs", **key, after=-1, frames=host_input)["inputs"])
        self.assertFalse(self.guest("inputs", **key, after=-1, frames=guest_input[:1])["inputs"])
        result = self.guest("inputs", **key, after=-1, frames=guest_input[1:])
        expected = [{"frame": 0, "p1": "01" * 12, "p2": "03" * 12},
                    {"frame": 1, "p1": "02" * 12, "p2": "04" * 12}]
        self.assertEqual(result["inputs"], expected)
        self.assertEqual(self.host("inputs", **key, after=-1, frames=host_input)["inputs"], expected)
        self.assertEqual(self.host("inputs", **key, after=0, frames=[])["inputs"], expected[1:])
        self.reject(409, "frame_changed", self.host, "inputs", **key, after=1, frames=guest_input)
        self.reject(409, "invalid_pause_frame", self.host, "pause", **key, frame=0, after_control=0)
        self.host("pause", **key, frame=1, after_control=0)
        self.reject(409, "inputs_paused", self.guest, "inputs", **key, after=1,
                    frames=[{"frame": 2, "pad": "00" * 12}])

    def test_reject_unbound_wrong_build_intruder_and_revoked_host(self):
        self.reject(403, "device_unbound", self.host, "create", mode="trace-route",
                    level=1, compatibility=self.BUILD)
        h = self.create()
        self.reject(401, "unauthorized", self.post, "/v1/rooms/join", {}, token="incorrect")
        self.reject(409, "incompatible_build", self.guest, "join", invite=h["invite"], compatibility=self.STATE)
        g = self.guest("join", invite=h["invite"], compatibility=self.BUILD)
        self.assertNotIn("invite", g)
        self.reject(404, "room_unavailable", self.guest, "state", room_id=h["room_id"], guest_key=self.STATE)
        self.reject(403, "host_required", self.guest, "start", room_id=h["room_id"], revision=g["revision"])
        self.reject(409, "players_not_ready", self.host, "start", room_id=h["room_id"], revision=g["revision"])
        self.post("/v2/xam/unbind", {}, device=self.HOST)
        self.reject(403, "device_unbound", self.host, "state", room_id=h["room_id"])

    def test_single_guest_when_clients_race(self):
        h = self.create()
        def reserve(key):
            try:
                return self.guest("join", invite=h["invite"], compatibility=self.BUILD, guest_key=key)["slot"]
            except HTTPError as failure:
                with failure:
                    return failure.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(reserve, [self.GUEST, self.STATE])), [2, 404])

    def test_no_start_on_state_mismatch_and_result_survives_exit(self):
        room = self.begin_loading()
        self.host("loaded", **self.load_report(room))
        g = self.guest("loaded", **self.load_report(room, initial_state=self.BUILD))
        self.assertEqual(g["end"], {"reason": "initial_state_mismatch"})
        self.assertEqual(g["phase"], "ended")
        self.assertNotIn("start_frame", g)
        self.guest("leave", room_id=room, round=1)
        h = self.host("state", room_id=room)
        self.assertEqual(h["end"], {"reason": "initial_state_mismatch"})
        self.assertFalse(h["players"][1]["joined"])
        self.assertFalse(h["players"][1]["loaded"])

    def test_exit_during_match_is_visible_to_the_peer(self):
        room = self.start()
        self.guest("leave", room_id=room, round=1, closing_game=True)
        h = self.host("state", room_id=room)
        self.assertEqual((h["phase"], h["end"]), ("ended", {"reason": "left", "slot": 2}))
        self.assertFalse(h["players"][1]["joined"])
        for _ in range(2):
            returned = self.host("leave", room_id=room, round=1, closing_game=True)
            self.assertEqual((returned["phase"], returned["revision"], returned["end"]),
                             ("ended", h["revision"], h["end"]))
            self.assertTrue(returned["players"][0]["joined"])
        rematch = self.host("reset", room_id=room, revision=h["revision"])
        self.assertEqual((rematch["phase"], rematch["room_id"]), ("waiting", room))
        self.assertEqual(len(rematch["invite"]), 12)
        closed = self.host("leave", room_id=room, round=1)
        self.assertEqual(closed["phase"], "closed")

    def test_guest_game_can_acknowledge_an_already_closed_room(self):
        room = self.start()
        closed = self.host("leave", room_id=room, round=1, closing_game=True)
        self.assertEqual((closed["phase"], closed["end"]), ("closed", {"reason": "left", "slot": 1}))
        returned = self.guest("leave", room_id=room, round=1, closing_game=True)
        self.assertEqual((returned["phase"], returned["revision"], returned["end"]),
                         ("closed", closed["revision"], closed["end"]))

    def test_load_barrier_waits_for_both_live_and_expires_disconnected_guest(self):
        room = self.begin_loading()
        self.host("loaded", **self.load_report(room))
        self.now += 16
        g = self.guest("loaded", **self.load_report(room))
        self.assertEqual(g["phase"], "loading")
        self.assertFalse(g["players"][0]["connected"])
        self.assertEqual(self.host("state", room_id=room)["phase"], "running")
        for _ in range(9):
            self.now += 14
            result = self.host("state", room_id=room)
        self.assertEqual(result["end"], {"reason": "timeout", "slot": 2})

    def test_native_load_barrier_rejects_wrong_scene_and_waits_for_both_reports(self):
        room = self.begin_loading()
        ready = self.load_report(room)
        self.reject(409, "load_selection_mismatch", self.guest, "loaded",
                    **self.load_report(room, mode="system-override"))
        self.reject(409, "load_selection_mismatch", self.guest, "loaded",
                    **self.load_report(room, level=2))
        packet = struct.Struct(">4sIBBBBBB")
        waiting = self.post("/v1/rooms/loaded", ready, device=self.HOST, frame_wire=True)
        self.assertEqual(packet.unpack(waiting), (b"HLF1", 1, 1, 1, 0, 0, 0, 0))
        self.assertFalse(self.host("state", room_id=room)["players"][1]["loaded"])
        guest = self.post("/v1/rooms/loaded", {**ready, "guest_key": self.GUEST}, frame_wire=True)
        self.assertEqual(packet.unpack(guest), (b"HLF1", 1, 2, 2, 0, 0, 0, 0))
        host = self.post("/v1/rooms/loaded", ready, device=self.HOST, frame_wire=True)
        self.assertEqual(packet.unpack(host), (b"HLF1", 1, 1, 2, 0, 0, 0, 0))

    def test_native_finish_reports_agreement_and_keeps_the_last_draft_readable(self):
        room = self.start()
        key = {"room_id": room, "round": 1}
        sample = [{"frame": 0, "pad": "00" * 12}]
        self.guest("inputs", **key, after=-1, frames=sample)
        self.host("inputs", **key, after=-1, frames=sample)
        self.host("inputs", **key, after=0, frames=[],
                  trace={"after": -1, "draft": [{"frame": 0, "bits": 5}]})
        report = {**key, "frame": 0, "winner": 2, "state_hash": self.STATE}
        pending = self.post("/v1/rooms/finish", report, device=self.HOST, frame_wire=True)
        packet = struct.Struct(">4sIBBBBBBB")
        self.assertEqual(packet.unpack(pending), (b"HLF1", 1, 1, 6, 0, 0, 0, 0, 0))
        last = self.guest("inputs", **key, after=-1, frames=sample, trace={"after": -1})
        self.assertEqual(last["phase"], "finishing")
        self.assertEqual(last["trace"]["draft"], [{"frame": 0, "bits": 5}])
        self.assertEqual(last["inputs"][0]["frame"], 0)
        guest = self.post("/v1/rooms/finish", {**report, "guest_key": self.GUEST}, frame_wire=True)
        self.assertEqual(packet.unpack(guest), (b"HLF1", 1, 2, 7, 0, 0, 0, 0, 1))
        host = self.post("/v1/rooms/finish", report, device=self.HOST, frame_wire=True)
        self.assertEqual(packet.unpack(host), (b"HLF1", 1, 1, 7, 0, 0, 0, 0, 1))

    def test_system_override_pairs_native_inputs_without_trace_draft(self):
        room = self.begin_loading(level=2, mode="system-override")
        ready = self.load_report(room, mode="system-override", level=2)
        self.assertEqual(self.host("loaded", **ready)["phase"], "loading")
        self.assertEqual(self.guest("loaded", **ready)["start_frame"], 0)
        key = {"room_id": room, "round": 1}
        host_pad = "80" + "00" * 11
        guest_pad = "10" + "00" * 11
        self.reject(409, "invalid_mode", self.host, "inputs", **key, after=-1,
                    frames=[], trace={"after": -1})
        pending = self.host("inputs", **key, after=-1, frames=[{"frame": 0, "pad": host_pad}])
        self.assertEqual(pending["next_frame"], 0)
        paired = self.guest("inputs", **key, after=-1, frames=[{"frame": 0, "pad": guest_pad}])
        self.assertEqual(paired["next_frame"], 1)
        self.assertNotIn("trace", paired)
        self.assertEqual(paired["inputs"][0]["frame"], 0)
        result = {**key, "frame": 0, "winner": 2, "state_hash": self.STATE}
        self.assertEqual(self.host("finish", **result)["phase"], "finishing")
        self.assertEqual(self.guest("finish", **result)["end"],
                         {"reason": "finished", "frame": 0, "winner": 2})

    def test_hardware_crack_native_tie_is_a_committed_result(self):
        room = self.begin_loading(level=5, mode="hardware-crack")
        loaded = self.load_report(room, mode="hardware-crack", level=5)
        self.assertEqual(self.host("loaded", **loaded)["phase"], "loading")
        self.assertEqual(self.guest("loaded", **loaded)["start_frame"], 0)
        round_key = {"room_id": room, "round": 1}
        sample = [{"frame": 0, "pad": "00" * 12}]
        for player in (self.host, self.guest):
            player("inputs", **round_key, after=-1, frames=sample)
        finish = {**round_key, "frame": 0, "winner": 0, "state_hash": self.STATE}
        self.assertEqual(self.guest("finish", **finish)["phase"], "finishing")
        result = self.host("finish", **finish)
        self.assertEqual(result["end"], {"reason": "finished", "frame": 0, "winner": 0})
        closed = self.guest("leave", **round_key, closing_game=True)
        self.assertEqual(closed["end"], result["end"])
        self.assertTrue(closed["players"][1]["joined"])

    def test_finishing_still_serves_published_frames_to_a_client_with_a_batch_in_flight(self):
        room = self.begin_loading(mode="system-override")
        loaded = self.load_report(room, mode="system-override")
        self.host("loaded", **loaded)
        self.guest("loaded", **loaded)
        key = {"room_id": room, "round": 1}
        frames = [{"frame": n, "pad": "00" * 12} for n in range(4)]
        self.host("inputs", **key, after=-1, frames=frames)
        self.guest("inputs", **key, after=-1, frames=frames)
        result = {**key, "frame": 1, "winner": 2, "state_hash": self.STATE}
        self.assertEqual(self.host("finish", **result)["phase"], "finishing")
        fetched = self.guest("inputs", **key, after=0, frames=[
            frames[1], {"frame": 4, "pad": "40" + "00" * 11}
        ], wait_at_boundary=True, after_control=0)
        self.assertEqual(fetched["next_frame"], 4)
        self.assertEqual([frame["frame"] for frame in fetched["inputs"]], [1, 2, 3])
        self.assertEqual(self.guest("finish", **result)["end"],
                         {"reason": "finished", "frame": 1, "winner": 2})

    def test_native_finish_does_not_confirm_a_divergent_result(self):
        room = self.start()
        key = {"room_id": room, "round": 1}
        sample = [{"frame": 0, "pad": "00" * 12}]
        self.host("inputs", **key, after=-1, frames=sample)
        self.guest("inputs", **key, after=-1, frames=sample)
        report = {**key, "frame": 0, "winner": 1, "state_hash": self.STATE}
        self.host("finish", **report)
        guest = self.post("/v1/rooms/finish", {**report, "state_hash": self.BUILD, "guest_key": self.GUEST},
                          frame_wire=True)
        self.assertEqual(struct.unpack(">4sIBBBBBBB", guest), (b"HLF1", 1, 2, 7, 0, 0, 0, 0, 0))
        self.assertEqual(self.host("state", room_id=room)["end"], {"reason": "result_mismatch"})

    def test_slow_cold_start_can_load_after_the_normal_inactivity_limit(self):
        room = self.begin_loading()
        report = self.load_report(room)
        self.host("loaded", **report)
        for _ in range(27):
            self.now += 10
            state = self.host("state", room_id=room)
        self.assertEqual(state["phase"], "loading")
        self.assertEqual(state["next_frame"], 0)
        self.assertTrue(state["players"][1]["joined"])
        self.assertFalse(state["players"][1]["connected"])
        started = self.guest("loaded", **report)
        self.assertEqual(started["phase"], "running")
        self.assertEqual(started["next_frame"], 0)

    def test_loading_deadline_ends_round_even_while_both_launchers_poll(self):
        room = self.begin_loading()
        self.host("loaded", **self.load_report(room))
        for _ in range(29):
            self.now += 10
            self.host("state", room_id=room)
            guest = self.guest("state", room_id=room)
        self.assertEqual(guest["phase"], "loading")
        self.now += 9
        guest = self.guest("state", room_id=room)
        self.assertEqual(guest["phase"], "loading")
        self.now += 1
        guest = self.guest("state", room_id=room)
        self.assertEqual(guest["end"], {"reason": "load_timeout", "pending": [2]})
        self.assertEqual(guest["phase"], "ended")
        self.reject(409, "invalid_phase", self.guest, "loaded", **self.load_report(room))
        reset = self.host("reset", room_id=room, revision=guest["revision"])
        self.assertEqual(reset["phase"], "waiting")
        self.assertTrue(all(player["joined"] for player in reset["players"]))

    def test_level_change_rejects_ready_and_start_from_stale_lobby(self):
        host = self.create()
        room = host["room_id"]
        guest = self.guest("join", invite=host["invite"], compatibility=self.BUILD)
        host = self.host("ready", room_id=room, revision=guest["revision"], ready=True)
        old_revision = host["revision"]
        new = self.host("configure", room_id=room, revision=old_revision, mode="trace-route", level=2)
        self.assertEqual(new["level"], 2)
        self.assertFalse(any(player["ready"] for player in new["players"]))
        self.reject(409, "room_changed", self.guest, "ready", room_id=room,
                    revision=old_revision, ready=True)
        self.reject(409, "room_changed", self.host, "start", room_id=room, revision=old_revision)

    def test_guest_reconnect_reuses_slot_and_receives_missing_frames(self):
        room = self.start()
        key = {"room_id": room, "round": 1}
        left = [{"frame": n, "pad": "00" * 12} for n in range(3)]
        right = [{"frame": n, "pad": "02" * 12} for n in range(3)]
        self.host("inputs", **key, after=-1, frames=left)
        first = self.guest("inputs", **key, after=-1, frames=right[:1])
        self.assertEqual([frame["frame"] for frame in first["inputs"]], [0])

        self.now += 18
        waiting = self.host("inputs", **key, after=0, frames=[])
        self.assertEqual((waiting["next_frame"], waiting["inputs"]), (1, []))
        self.assertTrue(waiting["players"][1]["joined"])
        self.assertFalse(waiting["players"][1]["connected"])
        self.reject(404, "room_unavailable", self.guest, "inputs", **key, after=0,
                    frames=right[1:], guest_key=self.STATE)

        recovered = self.guest("inputs", **key, after=0, frames=right[1:])
        self.assertEqual((recovered["slot"], recovered["next_frame"]), (2, 3))
        self.assertTrue(recovered["players"][1]["connected"])
        self.assertEqual([frame["frame"] for frame in recovered["inputs"]], [1, 2])
        self.assertEqual(self.host("inputs", **key, after=0, frames=[])["inputs"], recovered["inputs"])

    def test_peer_latency_requires_the_other_seat_and_expires(self):
        room = self.start()
        key = {"room_id": room, "round": 1, "after": -1, "frames": []}
        left, right = "a3" * 16, "ef" * 16
        initial = self.host("inputs", **key, latency={"probe": left, "echo": [left]})
        self.assertEqual(initial["latency"], {"to_echo": [], "echoed": []})
        guest = self.guest("inputs", **key, latency={"probe": right})
        self.assertEqual(guest["latency"], {"to_echo": [left], "echoed": []})
        guest = self.guest("inputs", **key, latency={"echo": [left]})
        self.assertEqual(guest["latency"], {"to_echo": [], "echoed": []})
        host = self.host("inputs", **key, latency={"echo": [right]})
        self.assertEqual(host["latency"], {"to_echo": [], "echoed": [left]})
        guest = self.guest("inputs", **key, latency={})
        self.assertEqual(guest["latency"], {"to_echo": [], "echoed": [right]})
        self.now += 4
        expired = self.host("inputs", **key, latency={})
        self.assertEqual(expired["latency"], {"to_echo": [], "echoed": []})
        self.reject(400, "invalid_latency", self.host, "inputs", **key, latency={"echo": [left] * 9})

    def test_trace_authority_is_host_only_and_reaches_the_wire(self):
        room = self.start()
        key = {"room_id": room, "round": 1, "after": -1}
        report = {"after": -1, "draft": [{"frame": 0, "bits": 9}]}
        self.reject(400, "invalid_trace", self.host, "inputs", **key, frames=[], trace=report)
        pad1, pad2 = "a1" * 12, "b2" * 12
        self.host("inputs", **key, frames=[{"frame": 0, "pad": pad1}])
        self.guest("inputs", **key, frames=[{"frame": 0, "pad": pad2}])
        self.reject(403, "host_required", self.guest, "inputs", **key, frames=[], trace=report)
        host = self.host("inputs", **key, frames=[], trace=report)
        self.assertEqual(host["trace"], {"next_frame": 1, "draft": [{"frame": 0, "bits": 9}]})
        self.assertEqual(self.host("inputs", **key, frames=[], trace=report)["trace"], host["trace"])
        self.reject(409, "trace_changed", self.host, "inputs", **key, frames=[],
                    trace={"after": -1, "draft": [{"frame": 0, "bits": 2}]})
        result = self.post("/v1/rooms/inputs", {**key, "guest_key": self.GUEST, "frames": [],
                                               "trace": {"after": -1}}, frame_wire=True)
        self.assertEqual(result, struct.pack(">4sIBBBBBBI12s12sIB", b"HLF1", 1, 2, 2, 1, 1, 0, 0,
                                             0, bytes.fromhex(pad1), bytes.fromhex(pad2), 0, 9))
