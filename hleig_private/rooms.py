"""Two-player lobby and round barriers for independently rendered matches."""

from dataclasses import dataclass, field
from hashlib import sha256
from math import ceil
import re
import secrets
from threading import Lock
import time

from .app import ApiError
from .input_frames import InputFrames, LAST_FRAME, LEAD, PeerLatency, TraceDraft
from .peer_round import PeerRound

OPERATIONS = {
    "create", "join", "state", "configure", "ready", "start", "loaded",
    "inputs", "pause", "resume", "control-applied", "finish", "leave", "reset",
    "peer-signal", "peer-result", "quick",
}
MODES = {"trace-route", "system-override", "hardware-crack"}
_CODES = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_INVITE = re.compile(f"[{_CODES}]{{12}}")
_HEX_128 = re.compile(r"[0-9a-f]{32}")
_HEX_256 = re.compile(r"[0-9a-f]{64}")
_INVITE_SECONDS = 600
_CONNECTED_SECONDS = 15
_INPUT_STALL_SECONDS = 2
_IDLE_SECONDS = 120
_LOAD_SECONDS = 300
_RESUME_SECONDS = 3
_MAX_ROOMS = 1024
_PEER_FRAME_OPERATIONS = {"inputs", "loaded", "pause", "resume", "control-applied", "finish"}


def _hex(payload, field, pattern=_HEX_256):
    value = payload.get(field)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ApiError(400, "invalid_" + field, f"invalid {field}")
    return value


def _settings(payload):
    mode, level = payload.get("mode"), payload.get("level")
    if not isinstance(mode, str) or mode not in MODES or type(level) is not int or not 1 <= level <= 255:
        raise ApiError(400, "invalid_selection", "choose a supported mode and a level number from 1 to 255")
    return mode, level


def _check_frontend(mode, level, frontend):
    if frontend == "godot" and (mode, level) != ("hardware-crack", 1):
        raise ApiError(409, "incompatible_build", "this frontend supports Hardware Crack MP1 only")


def _guest(payload):
    return sha256(bytes.fromhex(_hex(payload, "guest_key"))).hexdigest()


def _joined(slots):
    return set(slots) == {1, 2}


def _frame(payload):
    value = payload.get("frame")
    if type(value) is not int or not 0 <= value <= LAST_FRAME:
        raise ApiError(400, "invalid_frame", "frame must be a non-negative integer")
    return value


@dataclass
class Control:
    sequence: int
    action: str
    frame: int
    requested_by: int
    applied: dict[int, str] = field(default_factory=dict)
    release_at: float | None = None
    recovering: bool = False

    def snapshot(self, now):
        remaining_ms = max(0, ceil(1000 * (self.release_at - now))) if self.release_at else 0
        snapshot = {"sequence": self.sequence, "action": self.action, "frame": self.frame,
                    "requested_by": self.requested_by, "applied": sorted(self.applied),
                    "remaining_ms": min(_RESUME_SECONDS * 1000, remaining_ms)}
        if self.recovering:
            snapshot["recovering"] = True
        return snapshot


@dataclass
class Room:
    room_id: str
    host: str
    compatibility: str
    mode: str
    level: int
    invite: str
    invite_until: float
    seen: dict[int, float]
    guest: str | None = None
    phase: str = "waiting"
    revision: int = 1
    round_number: int = 0
    load_until: float = 0
    ready: set[int] = field(default_factory=set)
    loaded: dict[int, str] = field(default_factory=dict)
    recovery_slots: set[int] = field(default_factory=set)
    input_activity: dict[int, float] = field(default_factory=dict)
    control: Control | None = None
    finish: dict[int, tuple] = field(default_factory=dict)
    inputs: InputFrames = field(default_factory=InputFrames)
    latency: PeerLatency = field(default_factory=PeerLatency)
    trace_draft: TraceDraft = field(default_factory=TraceDraft)
    ended: dict | None = None
    remove_at: float = 0
    peer_support: set[int] = field(default_factory=set)
    rank_bindings: dict[int, str] = field(default_factory=dict)
    peer: PeerRound | None = None
    matchmaking: bool = False
    matched_device: str | None = None
    frontends: dict[int, str] = field(default_factory=dict)

    def connected(self, slot, now):
        return slot in self.seen and now - self.seen[slot] < _CONNECTED_SECONDS

    def snapshot(self, slot, now):
        state = {
            "room_id": self.room_id, "slot": slot, "phase": self.phase, "revision": self.revision,
            "mode": self.mode, "level": self.level, "compatibility": self.compatibility,
            "round": self.round_number, "end": self.ended,
            "control": None if self.control is None else self.control.snapshot(now),
            "next_frame": self.inputs.next_frame,
            "players": [
                {"slot": member, "joined": member in self.seen, "connected": self.connected(member, now),
                 "ready": member in self.ready, "loaded": member in self.loaded}
                for member in (1, 2)
            ],
        }
        if self.matchmaking:
            state["matchmaking"] = True
        for player in state["players"]:
            if player["slot"] in self.frontends:
                player["frontend"] = self.frontends[player["slot"]]
        if not self.matchmaking and slot == 1 and self.phase == "waiting" and self.guest is None and now < self.invite_until:
            state["invite"] = self.invite
        if self.phase == "running":
            state["start_frame"] = 0
        if self.peer is not None:
            state["transport"] = self.peer.transport
        return state


class Rooms:
    def __init__(self, devices, clock=time.monotonic):
        self.devices = devices
        self.clock = clock
        self.lock = Lock()
        self.rooms = {}

    def _invite(self, now):
        active = {room.invite for room in self.rooms.values() if room.invite_until > now}
        while True:
            code = "".join(secrets.choice(_CODES) for _ in range(12))
            if code not in active:
                return code

    def _expire(self, now):
        for room_id, room in tuple(self.rooms.items()):
            if room.phase == "closed":
                if room.remove_at <= now:
                    self.rooms.pop(room_id)
                continue
            if room.phase == "loading":
                if room.peer is not None:
                    room.peer.expire_negotiation(now)
                # Cold title startup may outlast the normal room inactivity limit.
                if now >= room.load_until:
                    room.phase = "ended"
                    room.ended = {"reason": "load_timeout", "pending": sorted({1, 2} - room.loaded.keys())}
                    room.revision += 1
                continue
            if now - room.seen[1] >= _IDLE_SECONDS:
                self._leave(room, 1, now, "timeout")
            elif room.guest and now - room.seen[2] >= _IDLE_SECONDS:
                self._leave(room, 2, now, "timeout")

    def _renew_invite(self, room, now):
        room.invite = self._invite(now)
        room.invite_until = now + _INVITE_SECONDS

    def _leave(self, room, slot, now, reason):
        if room.phase != "ended":
            room.ended = {"reason": reason, "slot": slot}
        if room.phase == "resuming":
            room.control.release_at = None
        room.revision += 1
        room.ready.clear()
        room.loaded.pop(slot, None)
        if slot == 1:
            room.phase = "closed"
            room.remove_at = now + _IDLE_SECONDS
            room.seen.pop(1)
            return
        room.guest = None
        room.matched_device = None
        room.frontends.pop(2, None)
        room.matchmaking = False
        room.seen.pop(2)
        room.peer_support.discard(2)
        room.rank_bindings.pop(2, None)
        if room.phase == "waiting":
            self._renew_invite(room, now)
        else:
            room.phase = "ended"

    def _create(self, host, payload, now):
        compatibility = _hex(payload, "compatibility")
        mode, level = _settings(payload)
        _check_frontend(mode, level, payload.get("frontend"))
        for room in self.rooms.values():
            if room.phase != "closed" and room.matchmaking and host in (room.host, room.matched_device):
                raise ApiError(409, "room_changed", "leave quick match first")
            if room.host == host and room.phase != "closed":
                _check_frontend(room.mode, room.level, payload.get("frontend"))
                room.seen[1] = now
                if room.phase == "waiting":
                    self._peer_capability(room, 1, payload)
                if room.phase == "waiting" and room.guest is None and now >= room.invite_until:
                    self._renew_invite(room, now)
                    room.revision += 1
                return room
        if len(self.rooms) >= _MAX_ROOMS:
            raise ApiError(503, "rooms_full", "server room capacity reached")
        room_id = secrets.token_hex(16)
        room = Room(room_id, host, compatibility, mode, level, self._invite(now),
                    now + _INVITE_SECONDS, {1: now})
        self.rooms[room_id] = room
        self._peer_capability(room, 1, payload)
        return room

    def _quick(self, device, payload, now):
        # Called under the same membership lock as invite joins. Only explicit
        # queues are matchable. A retried request cannot reserve a second seat.
        guest = _guest(payload)
        compatibility = _hex(payload, "compatibility")
        mode, level = _settings(payload)
        _check_frontend(mode, level, payload.get("frontend"))
        if level > 5 or payload.get("ranked", False) is not False:
            raise ApiError(400, "invalid_selection", "quick matches are unranked, levels 1-5")
        key = compatibility, mode, level
        candidate = None
        for room in self.rooms.values():
            if room.phase == "closed":
                continue
            same = key == (room.compatibility, room.mode, room.level)
            if room.host == device or room.matched_device == device:
                slot = 1 if room.host == device else 2
                if not same or not room.matchmaking or (slot == 2 and guest != room.guest):
                    raise ApiError(409, "room_changed", "leave the previous room first")
                room.seen[slot] = now
                return room.snapshot(slot, now)
            if (candidate is None and room.matchmaking and same and room.phase == "waiting"
                    and room.guest is None and room.connected(1, now)):
                candidate = room
        if candidate is None:
            room = self._create(device, payload, now)
            room.matchmaking = True
            return room.snapshot(1, now)
        candidate.guest = guest
        candidate.matched_device = device
        self._peer_capability(candidate, 2, payload)
        candidate.seen[2] = now
        candidate.ready.clear()
        candidate.revision += 1
        return candidate.snapshot(2, now)

    def _join(self, guest, payload, now):
        invite = payload.get("invite")
        if not isinstance(invite, str) or not _INVITE.fullmatch(invite):
            raise ApiError(400, "invalid_invite", "a valid room invitation is required")
        compatibility = _hex(payload, "compatibility")
        for room in self.rooms.values():
            if room.matchmaking or room.invite != invite or room.phase == "closed":
                continue
            if room.compatibility != compatibility:
                raise ApiError(409, "incompatible_build", "the host and guest require the same simulation version")
            _check_frontend(room.mode, room.level, payload.get("frontend"))
            if room.guest == guest:
                room.seen[2] = now
                if room.phase == "waiting":
                    self._peer_capability(room, 2, payload)
                return room
            if room.phase != "waiting" or room.guest is not None or now >= room.invite_until:
                break
            room.guest = guest
            self._peer_capability(room, 2, payload)
            room.seen[2] = now
            room.ready.clear()
            room.ended = None
            room.revision += 1
            return room
        raise ApiError(404, "invite_unavailable", "the invitation is expired or already used")

    def dispatch(self, operation, platform, device_key, payload):
        if operation == "quick":
            device = self.devices.require_active_device(platform, device_key)
            with self.lock:
                now = self.clock()
                self._expire(now)
                return self._quick(device, payload, now)
        host = guest = None
        if operation == "join" or (operation != "create" and "guest_key" in payload):
            guest = _guest(payload)
        else:
            host = self.devices.require_active_device(platform, device_key)
        binding = None
        if operation in {"create", "join"} and payload.get("ranked") is True:
            binding = host if host is not None else self.devices.require_active_device(platform, device_key)
        with self.lock:
            now = self.clock()
            self._expire(now)
            if operation == "create":
                room = self._create(host, payload, now)
                self._record_rank_binding(room, 1, binding)
                return room.snapshot(1, now)
            if operation == "join":
                room = self._join(guest, payload, now)
                self._record_rank_binding(room, 2, binding)
                return room.snapshot(2, now)

            room = self.rooms.get(_hex(payload, "room_id", _HEX_128))
            if room is None or not (host is not None and host == room.host or guest is not None and guest == room.guest):
                raise ApiError(404, "room_unavailable", "room membership cannot be found")
            slot = 1 if host is not None else 2
            if (room.phase == "resuming" and room.control.release_at is not None and
                    not all(room.connected(member, now) for member in (1, 2))):
                # Check before refreshing the sender, which may itself be returning after a gap.
                room.control.release_at = None
                room.revision += 1
            if room.phase != "closed":
                room.seen[slot] = now
            if room.phase == "loading" and _joined(room.loaded) and all(room.connected(member, now) for member in (1, 2)):
                self._complete_loading(room)
            self._advance_resume(room, now)
            if operation == "state":
                return room.snapshot(slot, now)
            if operation == "leave":
                self._require_round(room, payload)
                closing_game = payload.get("closing_game", False)
                if type(closing_game) is not bool:
                    raise ApiError(400, "invalid_leave", "closing_game must be boolean")
                if closing_game and room.phase in {"ended", "closed"}:
                    return room.snapshot(slot, now)
            if room.phase == "closed":
                raise ApiError(409, "room_closed", "the room is closed")
            if operation in {"peer-signal", "peer-result"}:
                return self._peer_action(room, slot, operation, payload, now)
            if (room.peer and room.peer.transport != "http" and
                    (operation in _PEER_FRAME_OPERATIONS or
                     operation == "leave" and payload.get("closing_game", False))):
                raise ApiError(409, "peer_transport_selected", "the room is using peer negotiation or play")
            if operation == "leave":
                self._leave(room, slot, now, "left")
            elif operation == "inputs":
                self._require_round(room, payload)
                wait_at_boundary = payload.get("wait_at_boundary", False)
                if type(wait_at_boundary) is not bool:
                    raise ApiError(400, "invalid_frame_exchange", "wait_at_boundary must be boolean")
                if wait_at_boundary:
                    known = payload.get("after_control")
                    latest = room.control.sequence if room.control else 0
                    if type(known) is not int or not 0 <= known <= latest:
                        raise ApiError(409, "control_changed", "refresh the input control sequence")
                    if room.control and room.control.action == "resume" and known < latest:
                        payload = {**payload, "frames": []}
                challenge = room.latency.parse(payload["latency"]) if "latency" in payload else None
                if challenge is not None and room.phase in {"waiting", "ended"}:
                    raise ApiError(409, "invalid_phase", "the round is not active")
                trace = None
                if "trace" in payload:
                    if room.mode != "trace-route":
                        raise ApiError(409, "invalid_mode", "draft decisions require Trace Route")
                    trace = room.trace_draft.validate(payload["trace"], slot, room.inputs.next_frame)
                self._recover_stalled_input(room, now)
                accepting = room.phase in {"running", "pausing"}
                boundary = room.control.frame if room.phase in {"pausing", "paused", "resuming"} else None
                if room.phase == "finishing":
                    # A peer can still be fetching the result frame with a
                    # batch in flight. Keep published input available.
                    boundary = min(report[0] for report in room.finish.values())
                batches = room.inputs.exchange(slot, payload, accepting, boundary, wait_at_boundary)
                room.input_activity[slot] = now
                result = {**room.snapshot(slot, now), "inputs": batches}
                if challenge is not None:
                    result["latency"] = room.latency.exchange(slot, now, challenge)
                if trace is not None:
                    result["trace"] = room.trace_draft.exchange(trace)
                return result
            elif operation == "loaded":
                self._loaded(room, slot, payload, now)
            elif operation in {"pause", "resume"}:
                self._request_control(room, slot, operation, payload)
            elif operation == "control-applied":
                self._apply_control(room, slot, payload, now)
            elif operation == "finish":
                self._finish(room, slot, payload)
            else:
                self._lobby_action(room, slot, operation, payload, now)
            return room.snapshot(slot, now)

    def _lobby_action(self, room, slot, operation, payload, now):
        if operation != "ready" and slot != 1:
            raise ApiError(403, "host_required", "only the host can change the room")
        revision = payload.get("revision")
        if type(revision) is not int or revision != room.revision:
            raise ApiError(409, "room_changed", "refresh the room before applying this action")
        if operation == "reset" and room.phase == "ended":
            room.phase = "waiting"
            room.ended = None
            room.peer = None
            room.load_until = 0
            room.ready.clear()
            room.loaded.clear()
            room.recovery_slots.clear()
            room.input_activity.clear()
            room.control = None
            room.finish.clear()
            room.inputs = InputFrames()
            room.latency = PeerLatency()
            room.trace_draft = TraceDraft()
            if room.guest is None:
                self._renew_invite(room, now)
        elif room.phase != "waiting":
            raise ApiError(409, "invalid_phase", "the room is not waiting")
        elif operation == "configure":
            if room.matchmaking:
                raise ApiError(409, "room_changed", "leave the queue to change selection")
            mode, level = _settings(payload)
            for frontend in room.frontends.values():
                _check_frontend(mode, level, frontend)
            room.mode, room.level = mode, level
            room.ready.clear()
            if room.guest is None:
                self._renew_invite(room, now)
        elif operation == "ready":
            ready = payload.get("ready")
            if type(ready) is not bool:
                raise ApiError(400, "invalid_ready", "ready must be a boolean")
            (room.ready.add if ready else room.ready.discard)(slot)
        elif operation == "start":
            if not _joined(room.ready) or not all(room.connected(slot, now) for slot in (1, 2)):
                raise ApiError(409, "players_not_ready", "both players must be connected and ready")
            room.phase = "loading"
            room.round_number += 1
            room.load_until = now + _LOAD_SECONDS
            room.loaded.clear()
            if room.peer_support == {1, 2}:
                accounts = self.devices.peer_ranking_accounts([room.rank_bindings.get(slot) for slot in (1, 2)])
                room.peer = PeerRound(now, accounts)
        else:
            raise ApiError(409, "invalid_phase", "there is no ended round to reset")
        room.revision += 1

    @staticmethod
    def _peer_capability(room, slot, payload):
        frontend = payload.get("frontend")
        if frontend in ("godot", "xbox"):
            room.frontends[slot] = frontend
        if "peer" in payload:
            if payload["peer"] is True:
                room.peer_support.add(slot)
            else:
                room.peer_support.discard(slot)

    @staticmethod
    def _record_rank_binding(room, slot, binding):
        if room.phase == "waiting":
            if binding:
                room.rank_bindings[slot] = binding
            else:
                room.rank_bindings.pop(slot, None)

    def _peer_action(self, room, slot, operation, payload, now):
        self._require_round(room, payload)
        if room.peer is None:
            raise ApiError(409, "peer_unavailable", "both seats must support peer play")
        if operation == "peer-signal":
            if room.phase not in {"loading", "running", "finishing"}:
                raise ApiError(409, "invalid_phase", "the peer round is not active")
            previously = room.peer.transport
            remote = room.peer.signal(slot, payload, now)
            if previously != room.peer.transport:
                room.revision += 1
            if room.peer.transport == "peer" and room.phase == "loading":
                room.phase = "running"
            reply = {**room.snapshot(slot, now), "remote_sdp": remote}
            if room.peer.transport == "peer" and room.peer.rank_tickets:
                reply["ranking_ticket"] = room.peer.rank_tickets[slot]
            return reply
        if room.peer.transport != "peer":
            raise ApiError(409, "peer_unavailable", "this round is not using peer play")
        if room.phase not in {"running", "finishing", "ended"}:
            raise ApiError(409, "invalid_phase", "the peer round is not active")
        if room.phase != "ended" or slot in room.peer.results:
            changed = room.peer.record_result(slot, payload)
            if room.phase != "ended":
                report = room.peer.settled()
                if report is None:
                    room.phase = "finishing"
                else:
                    if report["reason"] == "finished" and room.peer.rank_accounts:
                        bindings = [room.rank_bindings.get(seat) for seat in (1, 2)]
                        if self.devices.peer_ranking_accounts(bindings) == room.peer.rank_accounts:
                            self.devices.save_peer_rank_result(
                                room.room_id, room.round_number, room.mode, room.level,
                                room.compatibility, room.peer.rank_accounts, room.peer.results[1],
                            )
                            report["ranking"] = "pending_review"
                    room.phase, room.ended = "ended", report
                if changed or report is not None:
                    room.revision += 1
        return room.snapshot(slot, now)

    @staticmethod
    def _require_round(room, payload):
        number = payload.get("round")
        if type(number) is not int or number != room.round_number:
            raise ApiError(409, "invalid_round", "the round has changed")

    def _loaded(self, room, slot, payload, now):
        self._require_round(room, payload)
        if room.phase not in {"loading", "running", "ended"}:
            raise ApiError(409, "invalid_round", "there is no matching round to load")
        if _settings(payload) != (room.mode, room.level):
            raise ApiError(409, "load_selection_mismatch", "the title loaded a different mode or level")
        state = _hex(payload, "initial_state")
        recover = payload.get("recover_stale_inputs", False)
        if type(recover) is not bool:
            raise ApiError(400, "invalid_input_recovery", "recover_stale_inputs must be boolean")
        if slot in room.loaded:
            if room.loaded[slot] == state and recover == (slot in room.recovery_slots):
                return
            raise ApiError(409, "load_already_reported", "the initial state was already reported")
        if room.phase != "loading":
            raise ApiError(409, "invalid_phase", "the room is no longer loading")
        room.loaded[slot] = state
        if recover:
            room.recovery_slots.add(slot)
        room.revision += 1
        if _joined(room.loaded) and all(room.connected(member, now) for member in (1, 2)):
            self._complete_loading(room)

    @staticmethod
    def _complete_loading(room):
        if room.loaded[1] == room.loaded[2]:
            room.phase = "running"
        else:
            room.phase = "ended"
            room.ended = {"reason": "initial_state_mismatch"}
        room.revision += 1

    def _request_control(self, room, slot, action, payload):
        self._require_round(room, payload)
        frame = (max(0, room.inputs.next_frame - 1)
                 if action == "pause" and "frame" not in payload else _frame(payload))
        previous = room.control
        known = payload.get("after_control")
        latest = 0 if previous is None else previous.sequence
        if type(known) is not int or not 0 <= known <= latest:
            raise ApiError(409, "control_changed", "refresh the current control before requesting another")
        if previous is not None and known == latest - 1 and previous.action == action:
            # Two peers may request the same transition before seeing each
            # other's request. Both observe the first barrier the server accepted.
            return
        if known != latest:
            raise ApiError(409, "control_changed", "refresh the current control before requesting another")
        if action == "pause" and room.phase == "running":
            first = max(0, room.inputs.next_frame - 1)
            if not first <= frame <= room.inputs.next_frame + LEAD:
                raise ApiError(409, "invalid_pause_frame", "the pause boundary must be at or ahead of the latest frame")
        elif not (action == "resume" and room.phase == "paused" and frame == previous.frame):
            raise ApiError(409, "invalid_phase", "cannot apply this control to the current phase or frame")
        self._set_control(room, action, frame, slot)

    @staticmethod
    def _set_control(room, action, frame, slot, *, recovering=False):
        sequence = room.control.sequence + 1 if room.control else 1
        if action == "pause":
            room.inputs.discard_after(frame)
        room.control = Control(sequence, action, frame, slot, recovering=recovering)
        room.phase = "pausing" if action == "pause" else "resuming"
        room.revision += 1

    def _recover_stalled_input(self, room, now):
        if room.phase != "running" or not _joined(room.recovery_slots) or not room.inputs.next_frame:
            return
        for slot, last_input in room.input_activity.items():
            if now - last_input >= _INPUT_STALL_SECONDS:
                self._set_control(room, "pause", room.inputs.next_frame - 1, slot, recovering=True)
                return

    @staticmethod
    def _advance_resume(room, now):
        if room.phase != "resuming" or not _joined(room.control.applied):
            return
        if room.control.release_at is None:
            if all(room.connected(member, now) for member in (1, 2)):
                room.control.release_at = now + _RESUME_SECONDS
                room.revision += 1
        elif now >= room.control.release_at:
            room.phase = "running"
            room.input_activity = {1: now, 2: now}
            room.revision += 1

    def _apply_control(self, room, slot, payload, now):
        self._require_round(room, payload)
        frame, digest = _frame(payload), _hex(payload, "state_hash")
        control = room.control
        sequence = payload.get("sequence")
        if control is None or type(sequence) is not int or control.sequence != sequence or control.frame != frame:
            raise ApiError(409, "control_changed", "the control has changed")
        if slot in control.applied and control.applied[slot] == digest:
            return
        if room.phase not in {"pausing", "resuming"} or slot in control.applied:
            raise ApiError(409, "invalid_phase", "cannot apply this acknowledgement")
        if frame >= room.inputs.next_frame:
            raise ApiError(409, "frame_pending", "the agreed pause frame has not been exchanged")
        control.applied[slot] = digest
        room.revision += 1
        if not _joined(control.applied):
            return
        if control.applied[1] != control.applied[2]:
            room.phase = "ended"
            room.ended = {"reason": "control_state_mismatch", "frame": frame}
        elif control.action == "pause":
            if control.recovering:
                self._set_control(room, "resume", frame, control.requested_by, recovering=True)
            else:
                room.phase = "paused"
        else:
            self._advance_resume(room, now)

    def _finish(self, room, slot, payload):
        self._require_round(room, payload)
        frame, digest = _frame(payload), _hex(payload, "state_hash")
        winner = payload.get("winner")
        if type(winner) is not int or winner not in (0, 1, 2):
            raise ApiError(400, "invalid_winner", "winner must be 0, 1, or 2")
        report = (frame, winner, digest)
        if room.finish.get(slot) == report:
            return
        can_finish = room.phase in {"running", "finishing"} or (
            room.phase == "pausing" and frame <= room.control.frame)
        if not can_finish or slot in room.finish:
            raise ApiError(409, "invalid_phase", "cannot report a result in this phase")
        if frame >= room.inputs.next_frame:
            raise ApiError(409, "frame_pending", "the result frame has not been exchanged")
        room.finish[slot] = report
        room.phase = "finishing"
        if _joined(room.finish):
            room.phase = "ended"
            room.ended = ({"reason": "finished", "frame": frame, "winner": winner}
                          if room.finish[1] == room.finish[2] else {"reason": "result_mismatch"})
        room.revision += 1
