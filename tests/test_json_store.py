"""Tests for the in-memory store with atomic JSON persistence."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import unittest.mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER_ROOT))

from hleig_private import (  # noqa: E402
    JsonLeaderboardStore,
    PrivateStatsApplication,
    PrivateStatsServer,
    StoreError,
)

XUID_ALPHA = "F000000000000101"


class JsonStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "leaderboard.json"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_score(
        self,
        store: JsonLeaderboardStore,
        xuid: str,
        score: float,
    ) -> dict:
        return store.write_views(
            xuid=xuid,
            gamertag=f"Player {xuid[-2:]}",
            views=[
                {
                    "view_id": 13,
                    "board_key": "leaderboard.trace_route",
                    "values": [
                        {
                            "column_id": 2,
                            "value_type": "double",
                            "value": score,
                        }
                    ],
                }
            ],
        )

    def test_restart_reloads_stats_and_achievements(self) -> None:
        store = JsonLeaderboardStore(self.path)
        self.write_score(store, XUID_ALPHA, 39550.0)
        store.unlock_achievement(XUID_ALPHA, 42, "Local Achievement")

        restarted = JsonLeaderboardStore(self.path)
        result = restarted.read_stats(
            specs=[{"view_id": 13, "columns": [2]}],
            xuids=[XUID_ALPHA],
        )
        self.assertEqual(result["views"][0]["rows"][0]["xuid"], XUID_ALPHA)
        self.assertEqual(result["views"][0]["rows"][0]["values"][0]["value"], 39550.0)
        self.assertEqual(
            restarted.list_achievements(XUID_ALPHA)["achievements"][0]["achievement_id"],
            42,
        )

    def test_file_is_valid_json_without_temporary_leftovers(self) -> None:
        store = JsonLeaderboardStore(self.path)
        self.write_score(store, XUID_ALPHA, 42100.0)
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["stat_values"][0]["xuid"], XUID_ALPHA)
        leftovers = list(self.path.parent.glob(f".{self.path.name}.*.tmp"))
        self.assertEqual(leftovers, [])

    def test_concurrent_writers_are_serialized_and_persisted(self) -> None:
        store = JsonLeaderboardStore(self.path)

        def write(index: int) -> None:
            self.write_score(store, f"F000000000000{index:03X}", float(1000 + index))

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(write, range(1, 65)))

        restarted = JsonLeaderboardStore(self.path)
        self.assertEqual(restarted.summary()["stat_value_rows"], 64)
        json.loads(self.path.read_text(encoding="utf-8"))

    def test_write_larger_than_load_limit_does_not_replace_previous_snapshot(self) -> None:
        store = JsonLeaderboardStore(self.path)
        previous = self.path.read_bytes()
        limit = len(previous) + 16

        with unittest.mock.patch("hleig_private.json_store.MAX_STORE_BYTES", limit):
            with self.assertRaises(StoreError):
                self.write_score(store, XUID_ALPHA, 39550.0)
            self.assertEqual(self.path.read_bytes(), previous)
            restarted = JsonLeaderboardStore(self.path)
            self.assertEqual(restarted.summary()["stat_value_rows"], 0)

    def test_rest_leaderboard_submit_and_list_use_json_store(self) -> None:
        store = JsonLeaderboardStore(self.path)
        app = PrivateStatsApplication(store)
        server = PrivateStatsServer(("127.0.0.1", 0), app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address[:2]
        base_url = f"http://{host}:{port}"
        try:
            import urllib.request

            body = json.dumps(
                {
                    "xuid": XUID_ALPHA,
                    "gamertag": "JSON Local",
                    "score": 39550.0,
                }
            ).encode("utf-8")
            request = urllib.request.Request(
                base_url + "/v1/leaderboard/13/submit",
                data=body,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                submitted = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 200)
            self.assertEqual(submitted["view_id"], 13)
            self.assertEqual(submitted["improved_columns"], 1)

            with urllib.request.urlopen(
                base_url + "/v1/leaderboard/13?columns=2",
                timeout=5,
            ) as response:
                listed = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 200)
            self.assertEqual(listed["views"][0]["rows"][0]["xuid"], XUID_ALPHA)

            with urllib.request.urlopen(base_url + "/v1/info", timeout=5) as response:
                info = json.loads(response.read().decode("utf-8"))
            self.assertEqual(info["persistence"], "json")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_tie_uses_primary_column_submission_time(self) -> None:
        store = JsonLeaderboardStore(self.path)
        with unittest.mock.patch(
            "hleig_private.json_store.utc_now",
            side_effect=[
                "2026-11-21T00:00:00.000000Z",
                "2026-11-21T00:00:01.000000Z",
                "2026-11-21T00:00:02.000000Z",
            ],
        ):
            store.write_views(
                "F000000000000002",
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
            store.write_views(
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
            store.write_views(
                "F000000000000002",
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

        rows = store.read_stats(
            specs=[{"view_id": 13, "columns": [2, 1]}]
        )["views"][0]["rows"]
        self.assertEqual(
            [row["xuid"] for row in rows],
            [XUID_ALPHA, "F000000000000002"],
        )

    def test_by_xuid_pivot_uses_global_rank(self) -> None:
        store = JsonLeaderboardStore(self.path)
        self.write_score(store, "F000000000000003", 10.0)
        self.write_score(store, "F000000000000002", 20.0)
        self.write_score(store, "F000000000000001", 30.0)

        result = store.read_stats(
            specs=[{"view_id": 13, "columns": [2]}],
            by_rank=False,
            pivot=int("F000000000000002", 16),
            max_rows=2,
        )
        rows = result["views"][0]["rows"]
        self.assertEqual(
            [row["xuid"] for row in rows],
            ["F000000000000002", "F000000000000001"],
        )
        self.assertEqual([row["rank"] for row in rows], [2, 3])

        missing = store.read_stats(
            specs=[{"view_id": 13, "columns": [2]}],
            by_rank=False,
            pivot=int("F0000000000000FF", 16),
        )
        self.assertEqual(missing["views"][0]["rows"], [])

    def test_view64_known_sort_column_is_independent_of_column_order(self) -> None:
        store = JsonLeaderboardStore(self.path)
        for index, (column_one, best_time) in enumerate(
            ((9, 30.0), (8, 20.0), (7, 10.0)),
            start=1,
        ):
            store.write_views(
                f"F00000000000000{index}",
                f"P{index}",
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
        result = store.read_stats(
            specs=[
                {
                    "view_id": 64,
                    "columns": [1, 2],
                    "sort_column_id": 2,
                }
            ]
        )
        self.assertEqual(result["views"][0]["sort_column_id"], 2)
        self.assertEqual(
            [row["xuid"] for row in result["views"][0]["rows"]],
            [
                "F000000000000003",
                "F000000000000002",
                "F000000000000001",
            ],
        )

    def test_int32_raw_bits_round_trip_as_signed_value(self) -> None:
        store = JsonLeaderboardStore(self.path)
        store.write_views(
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
        restarted = JsonLeaderboardStore(self.path)
        value = restarted.read_stats(
            specs=[{"view_id": 13, "columns": [1]}]
        )["views"][0]["rows"][0]["values"][0]
        self.assertEqual(value["value"], -1)
        self.assertEqual(value["value_bits"], "00000000FFFFFFFF")


if __name__ == "__main__":
    unittest.main()
