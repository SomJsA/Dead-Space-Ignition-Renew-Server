"""Bounded exchange of ordered controller samples for a two-player round."""

import re

from .app import ApiError

HISTORY = 512
LEAD = 240
BATCH = 16
LAST_FRAME = 0x7FFFFFFF
_PAD = re.compile(r"[0-9a-f]{24}")
_NONCE = re.compile(r"[0-9a-f]{32}")
PROBE_LIMIT = 8
PROBE_TTL = 4.0


class PeerLatency:
    """Relay bounded challenges through the same authenticated requests as inputs."""

    def __init__(self):
        self.inflight = ({}, {})

    @staticmethod
    def parse(payload):
        if not isinstance(payload, dict):
            raise ApiError(400, "invalid_latency", "latency must be an object")
        nonce = payload.get("probe")
        echoes = payload.get("echo", [])
        if (nonce is not None and (not isinstance(nonce, str) or not _NONCE.fullmatch(nonce))) or (
            not isinstance(echoes, list) or len(echoes) > PROBE_LIMIT or
            any(not isinstance(item, str) or not _NONCE.fullmatch(item) for item in echoes)
        ):
            raise ApiError(400, "invalid_latency", "use at most eight 128-bit echo nonces and one probe nonce")
        return nonce, echoes

    def exchange(self, slot, now, challenge):
        nonce, echoes = challenge
        own, peer = self.inflight[slot - 1], self.inflight[2 - slot]
        for records in (own, peer):
            for key, (sent, _) in list(records.items()):
                if now - sent >= PROBE_TTL:
                    del records[key]
        if nonce is not None and nonce not in own:
            if len(own) == PROBE_LIMIT:
                del own[next(iter(own))]
            own[nonce] = (now, False)
        for key in echoes:
            if key in peer:
                peer[key] = (peer[key][0], True)
        return {"to_echo": [key for key, (_, echoed) in peer.items() if not echoed],
                "echoed": [key for key, (_, echoed) in own.items() if echoed]}


class TraceDraft:
    """One host-authored pair of original tailwind decisions per simulated frame."""

    def __init__(self):
        self.next_frame = 0
        self.history = {}

    def validate(self, request, slot, paired):
        if not isinstance(request, dict):
            raise ApiError(400, "invalid_trace", "trace must be an object")
        after, reports = request.get("after"), request.get("draft", [])
        oldest = max(0, self.next_frame - HISTORY)
        if type(after) is not int or not -1 <= after < self.next_frame:
            raise ApiError(400, "invalid_trace_cursor", "trace.after must name a frame already received, or -1")
        if after + 1 < oldest:
            raise ApiError(409, "trace_history_lost", "the requested draft decisions are no longer available")
        if not isinstance(reports, list) or len(reports) > BATCH:
            raise ApiError(400, "invalid_trace", "invalid number of draft decisions")
        if reports and slot != 1:
            raise ApiError(403, "host_required", "only the host can publish draft decisions")
        proposed = {}
        for report in reports:
            if not isinstance(report, dict):
                raise ApiError(400, "invalid_trace", "each draft decision must be an object")
            frame, bits = report.get("frame"), report.get("bits")
            if (type(frame) is not int or not oldest <= frame < paired or
                    type(bits) is not int or not 0 <= bits <= 10 or (bits & 3) == 3):
                raise ApiError(400, "invalid_trace", "invalid frame or draft decision")
            if frame < self.next_frame:
                previous = self.history[frame]
            else:
                previous = proposed.get(frame)
            if previous is not None:
                if previous != bits:
                    raise ApiError(409, "trace_changed", "a published draft decision cannot change")
                continue
            if frame != self.next_frame + len(proposed):
                raise ApiError(409, "trace_gap", "draft decisions must be contiguous")
            proposed[frame] = bits
        return after, proposed

    def exchange(self, plan):
        after, proposed = plan
        first = after + 1
        end = min(self.next_frame + len(proposed), first + BATCH)
        window = [{"frame": f, "bits": self.history[f] if f < self.next_frame else proposed[f]}
                  for f in range(first, end)]
        for frame, bits in proposed.items():
            self.history[frame] = bits
            self.history.pop(frame - HISTORY, None)
        self.next_frame += len(proposed)
        return {"next_frame": self.next_frame, "draft": window}


class InputFrames:
    def __init__(self):
        self.next_frame = 0
        self.pending = [{}, {}]
        self.history = {}

    def discard_after(self, frame):
        for pending in self.pending:
            for future in tuple(pending):
                if future > frame:
                    del pending[future]

    def exchange(self, slot, payload, accepting, boundary, wait_at_boundary=False):
        after, samples = payload.get("after"), payload.get("frames")
        oldest = max(0, self.next_frame - HISTORY)
        if type(after) is not int or not -1 <= after < self.next_frame:
            raise ApiError(400, "invalid_cursor", "after must name a frame already received, or -1")
        if after + 1 < oldest:
            raise ApiError(409, "frame_history_lost", "the requested frame is no longer available")
        if not isinstance(samples, list) or len(samples) > BATCH:
            raise ApiError(400, "invalid_frames", f"frames must contain at most {BATCH} samples")

        published = {
            frame: self.history[frame]
            for frame in range(after + 1, min(self.next_frame, after + BATCH + 1))
        }
        current = self.pending[slot - 1]
        additions = {}
        for item in samples:
            if not isinstance(item, dict):
                raise ApiError(400, "invalid_input", "each controller sample must be an object")
            frame, pad = item.get("frame"), item.get("pad")
            if type(frame) is not int or not 0 <= frame <= LAST_FRAME or not isinstance(pad, str) or not _PAD.fullmatch(pad):
                raise ApiError(400, "invalid_input", "controller samples require a frame and 12 bytes of pad state")
            if not oldest <= frame <= self.next_frame + LEAD:
                raise ApiError(409, "frame_out_of_range", "controller sample is outside the accepted window")
            if frame < self.next_frame:
                previous = self.history[frame][slot - 1]
            else:
                previous = additions.get(frame, current.get(frame))
            if previous is not None:
                if previous != pad:
                    raise ApiError(409, "frame_changed", "a controller sample cannot change after submission")
                continue
            if not accepting or (boundary is not None and frame > boundary):
                if boundary is not None and wait_at_boundary:
                    continue
                raise ApiError(409, "inputs_paused", "the round is not accepting that frame")
            additions[frame] = pad

        current.update(additions)
        while accepting and (boundary is None or self.next_frame <= boundary) and all(
            self.next_frame in player for player in self.pending
        ):
            frame = self.next_frame
            self.history[frame] = tuple(player.pop(frame) for player in self.pending)
            self.next_frame += 1
            self.history.pop(frame - HISTORY, None)
        result = []
        for frame in range(after + 1, min(self.next_frame, after + BATCH + 1)):
            left, right = published[frame] if frame in published else self.history[frame]
            result.append({"frame": frame, "p1": left, "p2": right})
        return result
