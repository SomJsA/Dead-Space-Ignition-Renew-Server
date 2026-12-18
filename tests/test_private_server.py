"""HTTP and persistence tests for the local compatibility service."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

SERVER_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER_ROOT))

from hleig_private import (  # noqa: E402
    LeaderboardStore,
    PrivateStatsApplication,
    PrivateStatsServer,
    StoreError,
)
from hleig_private.http_server import MAX_REQUEST_BYTES, PrivateStatsHandler  # noqa: E402

XUID_ALPHA = "F000000000000001"
XUID_BETA = "F000000000000002"
XUID_GAMMA = "F000000000000003"


class _QueryGateConnection:
    def __init__(
        self,
        connection,
        reached: threading.Event,
        release: threading.Event,
    ) -> None:
        self._connection = connection
        self._reached = reached
        self._release = release
        self._blocked = False

    def execute(self, sql: str, parameters=()):
        cursor = self._connection.execute(sql, parameters)
        if (
            not self._blocked
            and "FROM stat_values" in sql
            and len(parameters) >= 2
            and parameters[1] == 13
        ):
            self._blocked = True
            self._reached.set()
            if not self._release.wait(timeout=5):
                raise TimeoutError("test reader gate was not released")
        return cursor

    def __getattr__(self, name: str):
        return getattr(self._connection, name)


class _GatedReadStore(LeaderboardStore):
    def __init__(
        self,
        path: Path,
        *,
        reader_thread: threading.Thread,
        reached: threading.Event,
        release: threading.Event,
    ) -> None:
        self._reader_thread = reader_thread
        self._reached = reached
        self._release = release
        super().__init__(path)

    def _connect(self):
        connection = super()._connect()
        if threading.current_thread() is self._reader_thread:
            return _QueryGateConnection(connection, self._reached, self._release)
        return connection


class PrivateServerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "leaderboard.sqlite3"
        self.store = LeaderboardStore(self.db_path)
        self.app = PrivateStatsApplication(self.store)
        self.server = PrivateStatsServer(("127.0.0.1", 0), self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp_dir.cleanup()

    def request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        token: str | None = None,
    ) -> tuple[int, dict]:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path,
            data=body,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        if token is not None:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def write_score(self, xuid: str, gamertag: str, score: float) -> dict:
        status, body = self.request(
            "POST",
            "/v1/stats/write",
            {
                "xuid": xuid,
                "gamertag": gamertag,
                "views": [
                    {
                        "view_id": 13,
                        "board_key": "leaderboard.trace_route",
                        "values": [
                            {"column_id": 2, "value_type": "double", "value": score},
                            {"column_id": 1, "value_type": "integer", "value": 7},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(status, 200, body)
        return body

    def raw_exchange(self, request: bytes) -> bytes:
        host, port = self.server.server_address[:2]
        with socket.create_connection((host, port), timeout=5) as connection:
            connection.sendall(request)
            connection.shutdown(socket.SHUT_WR)
            chunks: list[bytes] = []
            while True:
                try:
                    chunk = connection.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks)

    def read_board(self, max_rows: int = 100, by_rank: bool = False, pivot: int = 0) -> dict:
        status, body = self.request(
            "POST",
            "/v1/xam/read-stats",
            {
                "specs": [{"view_id": 13, "columns": [2, 1]}],
                "max_rows": max_rows,
                "by_rank": by_rank,
                "pivot": pivot,
            },
        )
        self.assertEqual(status, 200, body)
        return body

    def test_info_does_not_claim_live_compatibility(self) -> None:
        status, body = self.request("GET", "/v1/info")
        self.assertEqual(status, 200)
        self.assertFalse(body["live_compatible"])
        self.assertFalse(body["title_reachable"])
        self.assertFalse(body["xbox_live_auth"])
        self.assertEqual(body["title_id"], "58410A7B")
        self.assertEqual(body["xam"]["write_request_size"], 24)
        self.assertEqual(body["rooms"], {
            "enabled": True,
            "modes": ["hardware-crack", "system-override", "trace-route"],
            "frame_media_types": ["application/vnd.hleig.room-frame-v1",
                                  "application/vnd.hleig.room-frame-v2"],
        })

        status, health = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertFalse(health["live_compatible"])

    def test_write_and_read_ranked_rows(self) -> None:
        self.write_score(XUID_ALPHA, "Local Alpha", 42100.0)
        self.write_score(XUID_BETA, "Local Beta", 39550.0)
        first = self.read_board()
        rows = first["views"][0]["rows"]
        self.assertEqual([row["xuid"] for row in rows], [XUID_BETA, XUID_ALPHA])
        self.assertEqual([row["rank"] for row in rows], [1, 2])
        self.assertEqual(rows[0]["values"][0]["column_id"], 2)
        self.assertEqual(rows[0]["values"][1]["value"], 7)

        paged_status, paged = self.request(
            "POST",
            "/v1/stats/read",
            {
                "specs": [{"view_id": 13, "columns": [2]}],
                "by_rank": True,
                "pivot": 2,
                "max_rows": 1,
            },
        )
        self.assertEqual(paged_status, 200)
        self.assertEqual(paged["views"][0]["rows"][0]["rank"], 2)
        self.assertEqual(paged["views"][0]["rows"][0]["xuid"], XUID_ALPHA)

        convenience_status, convenience = self.request(
            "GET", "/v1/leaderboard/13?columns=2&limit=2"
        )
        self.assertEqual(convenience_status, 200)
        self.assertEqual(
            [row["xuid"] for row in convenience["views"][0]["rows"]],
            [XUID_BETA, XUID_ALPHA],
        )

    def test_duplicate_keeps_only_better_numeric_value(self) -> None:
        self.write_score(XUID_ALPHA, "Local Alpha", 100.0)
        self.write_score(XUID_ALPHA, "Local Alpha", 90.0)
        self.write_score(XUID_ALPHA, "Local Alpha", 95.0)
        rows = self.read_board()["views"][0]["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["values"][0]["value"], 90.0)

    def test_gamertag_uses_15_utf8_bytes_plus_nul(self) -> None:
        self.store.write_views(
            XUID_ALPHA,
            "A" * 15,
            [
                {
                    "view_id": 13,
                    "values": [
                        {"column_id": 2, "value_type": "double", "value": 1.0}
                    ],
                }
            ],
        )
        with self.assertRaises(StoreError):
            self.store.write_views(
                XUID_BETA,
                "B" * 16,
                [
                    {
                        "view_id": 13,
                        "values": [
                            {"column_id": 2, "value_type": "double", "value": 2.0}
                        ],
                    }
                ],
            )
        for gamertag in ("é" * 8, "A\x00B"):
            with self.subTest(gamertag=gamertag):
                with self.assertRaises(StoreError):
                    self.store.write_views(
                        XUID_BETA,
                        gamertag,
                        [
                            {
                                "view_id": 13,
                                "values": [
                                    {
                                        "column_id": 2,
                                        "value_type": "double",
                                        "value": 2.0,
                                    }
                                ],
                            }
                        ],
                    )

    def test_xuid_filter_preserves_global_rank(self) -> None:
        self.write_score(XUID_ALPHA, "Local Alpha", 42100.0)
        self.write_score(XUID_BETA, "Local Beta", 39550.0)
        self.write_score(XUID_GAMMA, "Local Gamma", 50000.0)
        status, body = self.request(
            "POST",
            "/v1/xam/read-stats",
            {
                "specs": [{"view_id": 13, "columns": [2]}],
                "xuids": [XUID_ALPHA],
            },
        )
        self.assertEqual(status, 200)
        view = body["views"][0]
        self.assertEqual(view["total_rows"], 3)
        self.assertEqual(view["rows"][0]["xuid"], XUID_ALPHA)
        self.assertEqual(view["rows"][0]["rank"], 2)

    def test_by_xuid_pivot_starts_at_the_selected_global_rank(self) -> None:
        self.write_score(XUID_GAMMA, "Local Gamma", 100.0)
        self.write_score(XUID_BETA, "Local Beta", 200.0)
        self.write_score(XUID_ALPHA, "Local Alpha", 300.0)

        status, body = self.request(
            "POST",
            "/v1/stats/read",
            {
                "specs": [{"view_id": 13, "columns": [2]}],
                "by_rank": False,
                "pivot": int(XUID_BETA, 16),
                "max_rows": 2,
            },
        )
        self.assertEqual(status, 200, body)
        rows = body["views"][0]["rows"]
        self.assertEqual([row["xuid"] for row in rows], [XUID_BETA, XUID_ALPHA])
        self.assertEqual([row["rank"] for row in rows], [2, 3])

        status, empty = self.request(
            "POST",
            "/v1/stats/read",
            {
                "specs": [{"view_id": 13, "columns": [2]}],
                "by_rank": False,
                "pivot": int("F0000000000000FF", 16),
            },
        )
        self.assertEqual(status, 200, empty)
        self.assertEqual(empty["views"][0]["rows"], [])

    def test_rank_pivot_rejects_values_outside_u32(self) -> None:
        status, body = self.request(
            "POST",
            "/v1/stats/read",
            {
                "specs": [{"view_id": 13, "columns": [2]}],
                "by_rank": True,
                "pivot": 0x100000000,
            },
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_payload")

    def test_known_view64_uses_column2_sort_independent_of_column_order(self) -> None:
        for xuid, gamertag, column_one, best_time in (
            (XUID_ALPHA, "Alpha", 9, 30.0),
            (XUID_BETA, "Beta", 8, 20.0),
            (XUID_GAMMA, "Gamma", 7, 10.0),
        ):
            self.store.write_views(
                xuid,
                gamertag,
                [
                    {
                        "view_id": 64,
                        "values": [
                            {
                                "column_id": 1,
                                "value_type": 1,
                                "value": column_one,
                            },
                            {
                                "column_id": 2,
                                "value_type": 3,
                                "value": best_time,
                            },
                        ],
                    }
                ],
            )
        status, body = self.request(
            "POST",
            "/v1/stats/read",
            {
                "specs": [{"view_id": 64, "columns": [1, 2]}],
            },
        )
        self.assertEqual(status, 200, body)
        view = body["views"][0]
        self.assertEqual(view["sort_column_id"], 2)
        self.assertEqual(
            [row["xuid"] for row in view["rows"]],
            [XUID_GAMMA, XUID_BETA, XUID_ALPHA],
        )

    def test_explicit_descending_order_changes_ranking(self) -> None:
        self.write_score(XUID_ALPHA, "Local Alpha", 42100.0)
        self.write_score(XUID_BETA, "Local Beta", 39550.0)
        status, body = self.request(
            "POST",
            "/v1/xam/read-stats",
            {
                "specs": [{"view_id": 13, "columns": [2], "order": "desc"}],
            },
        )
        self.assertEqual(status, 200)
        rows = body["views"][0]["rows"]
        self.assertEqual([row["xuid"] for row in rows], [XUID_ALPHA, XUID_BETA])

    def test_tie_uses_primary_column_submission_time(self) -> None:
        with unittest.mock.patch(
            "hleig_private.db.utc_now",
            side_effect=[
                "2026-11-21T00:00:00.000000Z",
                "2026-11-21T00:00:01.000000Z",
                "2026-11-21T00:00:02.000000Z",
            ],
        ):
            self.store.write_views(
                XUID_BETA,
                "Local Beta",
                [
                    {
                        "view_id": 13,
                        "values": [
                            {"column_id": 1, "value_type": "integer", "value": 7}
                        ],
                    }
                ],
            )
            self.store.write_views(
                XUID_ALPHA,
                "Local Alpha",
                [
                    {
                        "view_id": 13,
                        "values": [
                            {"column_id": 2, "value_type": "double", "value": 100.0},
                            {"column_id": 1, "value_type": "integer", "value": 7},
                        ],
                    }
                ],
            )
            self.store.write_views(
                XUID_BETA,
                "Local Beta",
                [
                    {
                        "view_id": 13,
                        "values": [
                            {"column_id": 2, "value_type": "double", "value": 100.0}
                        ],
                    }
                ],
            )

        rows = self.store.read_stats(
            specs=[{"view_id": 13, "columns": [2, 1]}]
        )["views"][0]["rows"]
        self.assertEqual([row["xuid"] for row in rows], [XUID_ALPHA, XUID_BETA])

    def test_int32_values_sort_signed_but_keep_raw_bits(self) -> None:
        self.store.write_views(
            XUID_ALPHA,
            "Local Alpha",
            [
                {
                    "view_id": 13,
                    "values": [
                        {
                            "column_id": 1,
                            "value_type": "integer",
                            "value_bits": "FFFFFFFF",
                        }
                    ],
                }
            ],
        )
        self.store.write_views(
            XUID_BETA,
            "Local Beta",
            [
                {
                    "view_id": 13,
                    "values": [
                        {"column_id": 1, "value_type": "integer", "value": 0}
                    ],
                }
            ],
        )

        rows = self.store.read_stats(
            specs=[{"view_id": 13, "columns": [1]}]
        )["views"][0]["rows"]
        self.assertEqual([row["xuid"] for row in rows], [XUID_ALPHA, XUID_BETA])
        self.assertEqual(rows[0]["values"][0]["value"], -1)
        self.assertEqual(rows[0]["values"][0]["value_bits"], "00000000FFFFFFFF")

    def test_persistence_survives_store_restart(self) -> None:
        self.write_score(XUID_GAMMA, "Local Gamma", 61000.0)
        restarted = LeaderboardStore(self.db_path)
        result = restarted.read_stats(
            specs=[{"view_id": 13, "columns": [2]}],
            xuids=[XUID_GAMMA],
        )
        self.assertEqual(result["views"][0]["rows"][0]["xuid"], XUID_GAMMA)
        self.assertEqual(result["views"][0]["rows"][0]["values"][0]["value"], 61000.0)

    def test_multi_view_read_uses_one_sqlite_snapshot(self) -> None:
        self.store.write_views(
            XUID_ALPHA,
            "Local Alpha",
            [
                {
                    "view_id": 13,
                    "values": [
                        {"column_id": 2, "value_type": "double", "value": 100.0}
                    ],
                },
                {
                    "view_id": 14,
                    "values": [
                        {"column_id": 2, "value_type": "double", "value": 200.0}
                    ],
                },
            ],
        )
        reached = threading.Event()
        release = threading.Event()
        result_holder: dict[str, dict] = {}
        failure_holder: list[BaseException] = []

        def read_worker() -> None:
            try:
                gated = _GatedReadStore(
                    self.db_path,
                    reader_thread=reader_thread,
                    reached=reached,
                    release=release,
                )
                result_holder["result"] = gated.read_stats(
                    specs=[
                        {"view_id": 13, "columns": [2]},
                        {"view_id": 14, "columns": [2]},
                    ]
                )
            except BaseException as exc:
                failure_holder.append(exc)

        reader_thread = threading.Thread(target=read_worker)
        reader_thread.start()
        try:
            self.assertTrue(reached.wait(timeout=5), "reader never reached the gate")
            writer = LeaderboardStore(self.db_path)
            writer.write_views(
                XUID_ALPHA,
                "Local Alpha",
                [
                    {
                        "view_id": 14,
                        "values": [
                            {"column_id": 2, "value_type": "double", "value": 100.0}
                        ],
                    }
                ],
            )
        finally:
            release.set()
            reader_thread.join(timeout=5)

        self.assertFalse(reader_thread.is_alive())
        if failure_holder:
            raise failure_holder[0]
        views = result_holder["result"]["views"]
        self.assertEqual(views[0]["rows"][0]["values"][0]["value"], 100.0)
        self.assertEqual(views[1]["rows"][0]["values"][0]["value"], 200.0)

    def test_achievements_are_idempotent_and_persistent(self) -> None:
        payload = {
            "xuid": XUID_ALPHA,
            "achievement_id": 42,
            "name": "Local Test Achievement",
        }
        status, first = self.request("POST", "/v1/achievements/unlock", payload)
        self.assertEqual(status, 200)
        self.assertFalse(first["already_unlocked"])
        status, second = self.request("POST", "/v1/achievements/unlock", payload)
        self.assertEqual(status, 200)
        self.assertTrue(second["already_unlocked"])
        status, listing = self.request(
            "GET", f"/v1/achievements?xuid={XUID_ALPHA}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["achievements"]), 1)
        self.assertEqual(listing["achievements"][0]["achievement_id"], 42)

        restarted = LeaderboardStore(self.db_path)
        self.assertEqual(
            len(restarted.list_achievements(XUID_ALPHA)["achievements"]),
            1,
        )

    def test_optional_bearer_token(self) -> None:
        self.server.token = "local-secret"
        status, body = self.request("GET", "/v1/info")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")
        status, body = self.request("GET", "/v1/info", token="local-secret")
        self.assertEqual(status, 200)
        self.assertFalse(body["live_compatible"])

    def test_non_ascii_bearer_token_uses_byte_comparison(self) -> None:
        handler = object.__new__(PrivateStatsHandler)
        handler.server = SimpleNamespace(token="本地-token")
        handler.headers = {"Authorization": "Bearer 本地-token"}
        self.assertTrue(handler._authorized())
        handler.headers = {"Authorization": "Bearer wrong"}
        self.assertFalse(handler._authorized())

        self.server.token = "本地-token"
        status, body = self.request("GET", "/v1/info", token="wrong")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_early_401_415_413_close_persistent_connection(self) -> None:
        host_header = (
            f"Host: {self.server.server_address[0]}:{self.server.server_address[1]}\r\n"
        ).encode("ascii")
        followup = b"GET /healthz HTTP/1.1\r\n" + host_header + b"\r\n"

        self.server.token = "local-secret"
        unauthorized = self.raw_exchange(
            b"POST /v1/stats/write HTTP/1.1\r\n"
            + host_header
            + b"Content-Type: application/json\r\n"
            + b"Content-Length: 5\r\n\r\n"
            + b"HELLO"
            + followup
        )
        self.assertIn(b"401 Unauthorized", unauthorized)
        self.assertIn(b"Connection: close", unauthorized)
        self.assertNotIn(b"200 OK", unauthorized)
        self.server.token = None

        unsupported = self.raw_exchange(
            b"POST /v1/stats/write HTTP/1.1\r\n"
            + host_header
            + b"Content-Type: text/plain\r\n"
            + b"Content-Length: 5\r\n\r\n"
            + b"HELLO"
            + followup
        )
        self.assertIn(b"415 Unsupported Media Type", unsupported)
        self.assertIn(b"Connection: close", unsupported)
        self.assertNotIn(b"200 OK", unsupported)

        too_large = self.raw_exchange(
            b"POST /v1/stats/write HTTP/1.1\r\n"
            + host_header
            + b"Content-Type: application/json\r\n"
            + f"Content-Length: {MAX_REQUEST_BYTES + 1}\r\n\r\n".encode("ascii")
            + followup
        )
        status_line, _, response = too_large.split(b"\r\n", 2)
        self.assertEqual(status_line.split(maxsplit=2)[1], b"413")
        _, _, body = response.partition(b"\r\n\r\n")
        self.assertEqual(json.loads(body)["error"]["code"], "payload_too_large")
        self.assertIn(b"Connection: close", too_large)
        self.assertNotIn(b"200 OK", too_large)

    def test_unconsumed_get_body_closes_auth_and_health_connections(self) -> None:
        host_header = (
            f"Host: {self.server.server_address[0]}:{self.server.server_address[1]}\r\n"
        ).encode("ascii")
        followup = b"GET /healthz HTTP/1.1\r\n" + host_header + b"\r\n"

        self.server.token = "local-secret"
        unauthorized = self.raw_exchange(
            b"GET /v1/info HTTP/1.1\r\n"
            + host_header
            + b"Content-Length: 5\r\n\r\n"
            + b"HELLO"
            + followup
        )
        self.assertIn(b"401 Unauthorized", unauthorized)
        self.assertIn(b"Connection: close", unauthorized)
        self.assertNotIn(b"200 OK", unauthorized)
        self.server.token = None

        health = self.raw_exchange(
            b"GET /healthz HTTP/1.1\r\n"
            + host_header
            + b"Content-Length: 5\r\n\r\n"
            + b"HELLO"
            + followup
        )
        self.assertEqual(health.count(b"HTTP/1.1 200"), 1)
        self.assertIn(b"Connection: close", health)

    def test_flush_is_a_synchronous_persistence_noop(self) -> None:
        status, body = self.request(
            "POST",
            "/v1/xam/flush-stats",
            {"xuid": XUID_ALPHA},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["persisted"])
        self.assertIn("no-op", body["note"])

    def test_rejects_wrong_title_and_unknown_route(self) -> None:
        status, body = self.request(
            "POST",
            "/v1/stats/write",
            {
                "title_id": "00000000",
                "xuid": XUID_ALPHA,
                "views": [
                    {
                        "view_id": 13,
                        "values": [{"column_id": 2, "value_type": "double", "value": 1.0}],
                    }
                ],
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("unsupported title_id", body["error"]["message"])

        status, body = self.request("GET", "/v1/not-found")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")


if __name__ == "__main__":
    unittest.main()
