"""Exchange authenticated WebRTC setup and results without relaying inputs."""

import re
import secrets
from hmac import compare_digest

from .app import ApiError
from .input_frames import LAST_FRAME


class PeerRound:
    def __init__(self, now, rank_accounts=None):
        self.transport = "negotiating"
        self.deadline = now + 12
        self.descriptions = {}
        self.connected = set()
        self.results = {}
        self.rank_accounts = rank_accounts
        self.rank_tickets = {slot: secrets.token_hex(32) for slot in (1, 2)} if rank_accounts else {}

    def expire_negotiation(self, now):
        if self.transport == "negotiating" and now >= self.deadline:
            self._select("http")

    def _select(self, transport):
        self.transport = transport
        self.descriptions.clear()

    def signal(self, slot, payload, now):
        self.expire_negotiation(now)
        sdp = payload.get("sdp")
        direct = payload.get("direct")
        if "direct" in payload and type(direct) is not bool:
            raise ApiError(400, "invalid_peer_vote", "direct must be a boolean")
        if sdp is not None and (not isinstance(sdp, str) or len(sdp) > 12000 or not sdp.startswith("v=0")):
            raise ApiError(400, "invalid_peer_description", "a bounded WebRTC description is required")
        if self.transport == "negotiating":
            if sdp is not None:
                if slot == 2 and 1 not in self.descriptions:
                    raise ApiError(409, "peer_offer_pending", "wait for the host description")
                if self.descriptions.setdefault(slot, sdp) != sdp:
                    raise ApiError(409, "peer_description_changed", "the peer description is already set")
            if direct is False:
                self._select("http")
            elif direct is True:
                if len(self.descriptions) != 2:
                    raise ApiError(409, "peer_descriptions_pending", "wait for both peer descriptions")
                self.connected.add(slot)
                if self.connected == {1, 2}:
                    self._select("peer")
        return self.descriptions.get(3 - slot)

    def record_result(self, slot, payload):
        if payload.get("abandoned") is True:
            report = None
        else:
            if self.rank_tickets:
                token = payload.get("ranking_ticket")
                if (not isinstance(token, str) or not token.isascii() or
                        not compare_digest(self.rank_tickets[slot], token)):
                    raise ApiError(403, "ranking_ticket_required", "use the ranking ticket issued to this seat")
            frame, winner, digest = (payload.get(key) for key in ("frame", "winner", "state_hash"))
            if (type(frame) is not int or not 0 <= frame <= LAST_FRAME or
                    type(winner) is not int or winner not in (0, 1, 2) or
                    not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise ApiError(400, "invalid_peer_result", "a frame, winner and state digest are required")
            report = (frame, winner, digest)
        if slot in self.results:
            if self.results[slot] != report:
                raise ApiError(409, "peer_result_changed", "the seat already reported its result")
            return False
        self.results[slot] = report
        return True

    def settled(self):
        for slot, report in self.results.items():
            if report is None:
                return {"reason": "left", "slot": slot}
        if len(self.results) != 2:
            return None
        if self.results[1] != self.results[2]:
            return {"reason": "result_mismatch"}
        frame, winner, _ = self.results[1]
        return {"reason": "finished", "frame": frame, "winner": winner, "ranking": "unranked"}
