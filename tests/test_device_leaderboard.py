from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from hleig_private.app import PrivateStatsApplication
from hleig_private.db import LOCAL_XUID, LeaderboardStore
from hleig_private.http_server import PrivateStatsServer


class DeviceLeaderboardTest(unittest.TestCase):
    CODE = {"code_key": "ab" * 32, "masked_code": "001***890"}
    SPECS = {"specs": [{"view_id": 13, "columns": [2]}]}

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / "scores.sqlite3"
        self.server = None
        self.addCleanup(self.stop_server)
        self.start_server()

    def start_server(self):
        app = PrivateStatsApplication(LeaderboardStore(self.database))
        self.server = PrivateStatsServer(("127.0.0.1", 0), app, "test-only")
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop_server(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
            self.server = None

    def post(self, operation, body, device=1, platform="windows", version=2, token="test-only"):
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token,
                   "X-HLEIG-Platform": platform}
        if device is not None:
            headers["X-HLEIG-Device"] = f"{device:064x}"
        request = Request(
            f"http://127.0.0.1:{self.server.server_port}/v{version}/xam/{operation}",
            data=json.dumps(body).encode(), headers=headers,
        )
        with urlopen(request, timeout=8) as response:
            return json.load(response)

    @staticmethod
    def score(value, view=13, xuid=LOCAL_XUID):
        return {"xuid": xuid, "views": [
            {"view_id": view, "values": [{"column_id": 2, "value_type": "double", "value": value}]}
        ]}

    def test_separate_platforms_shared_scores_and_restart(self):
        self.post("bind", self.CODE, 1)
        self.post("bind", self.CODE, 2)
        self.post("bind", self.CODE, 3, "android")
        first = self.post("write-stats", self.score(10), 1)["xuid"]
        self.assertEqual(self.post("write-stats", self.score(5), 2)["xuid"], first)
        android = self.post("write-stats", self.score(20), 3, "android")["xuid"]
        self.assertNotEqual(first, android)
        self.assertTrue(self.post("flush-stats", {}, 2)["persisted"])
        self.stop_server()
        self.start_server()
        pc_board = self.post("read-stats", self.SPECS, 1)["views"][0]
        android_board = self.post("read-stats", self.SPECS, 3, "android")["views"][0]
        self.assertEqual(pc_board["view_id"], android_board["view_id"])
        self.assertEqual(pc_board["total_rows"], 1)
        self.assertEqual((pc_board["rows"][0]["xuid"], pc_board["rows"][0]["gamertag"]),
                         (first, "001***890"))
        self.assertEqual([row["xuid"] for row in android_board["rows"]], [android])
        mine = self.post("read-stats", {**self.SPECS, "by_rank": False,
                         "pivot": int(LOCAL_XUID, 16), "xuids": [LOCAL_XUID]}, 2)
        self.assertEqual(mine["owner_xuid"], first)
        self.assertEqual(mine["views"][0]["rows"], pc_board["rows"])
        for fake in (self.score(1, xuid=first), self.score(1, view=0x1000D)):
            with self.assertRaises(HTTPError) as error:
                self.post("write-stats", fake, version=1)
            self.assertEqual(error.exception.code, 403)

    def test_five_devices_across_platforms_and_unbind(self):
        def bind(device):
            return self.post("bind", self.CODE, device, "windows" if device % 2 else "android")

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = dict(zip(range(1, 7), pool.map(bind, range(1, 7))))
        self.assertEqual(sum(item.get("status") == "bound" for item in results.values()), 5)
        rejected, = [device for device, item in results.items() if item.get("status") == "replace_required"]
        removed = next(device for device in results if device != rejected)
        platform = "windows" if removed % 2 else "android"
        self.assertEqual(bind(removed)["device_count"], 5)
        self.post("unbind", {}, removed, platform)
        self.assertEqual(bind(rejected)["device_count"], 5)
        with self.assertRaises(HTTPError) as error:
            self.post("write-stats", self.score(5), removed, platform)
        self.assertEqual(error.exception.code, 403)

    def test_replacement_warns_and_clears_only_the_least_recent_devices_scores(self):
        for device in (1, 2, 4, 5):
            self.post("bind", self.CODE, device)
        self.post("bind", self.CODE, 3, "android")
        self.post("write-stats", self.score(1), 1)
        self.post("write-stats", self.score(2), 2)
        self.post("write-stats", self.score(3), 3, "android")
        self.post("write-stats", self.score(9, view=14), 4)
        warning = self.post("bind", self.CODE, 6)
        self.assertEqual(warning["status"], "replace_required")
        self.assertEqual(warning["scores_to_clear"], 1)
        before = self.post("read-stats", self.SPECS, 2)["views"][0]["rows"]
        self.assertEqual(before[0]["values"][0]["value"], 1)
        self.assertEqual(self.post("bind", {**self.CODE, "replacement_ticket":
            warning["replacement_ticket"]}, 6)["device_count"], 5)
        after = self.post("read-stats", self.SPECS, 2)["views"][0]["rows"]
        self.assertEqual(after[0]["values"][0]["value"], 2)
        self.assertEqual(self.post("read-stats", self.SPECS, 3, "android")["views"][0]
                         ["rows"][0]["values"][0]["value"], 3)
        self.assertEqual(self.post("read-stats", {"specs": [{"view_id": 14, "columns": [2]}]}, 4)
                         ["views"][0]["rows"][0]["values"][0]["value"], 9)
        with self.assertRaises(HTTPError) as error:
            self.post("login", {}, 1)
        self.assertEqual(error.exception.code, 403)

    def test_stale_warning_requires_confirmation_for_the_new_oldest_device(self):
        for device in range(1, 6):
            self.post("bind", self.CODE, device)
        initial = self.post("bind", self.CODE, 6)["replacement_ticket"]
        self.post("login", {}, 1)
        refreshed = self.post("bind", {**self.CODE, "replacement_ticket": initial}, 6)
        self.assertEqual(refreshed["status"], "replace_required")
        self.assertNotEqual(initial, refreshed["replacement_ticket"])
        self.assertEqual(self.post("login", {}, 1)["status"], "logged_in")
        self.assertEqual(self.post("login", {}, 2)["status"], "logged_in")

    def test_full_code_and_missing_credentials_rejected(self):
        with self.assertRaises(HTTPError) as error:
            self.post("bind", {**self.CODE, "masked_code": "001234890"})
        self.assertEqual(error.exception.code, 400)
        with self.assertRaises(HTTPError) as error:
            self.post("read-stats", {}, device=None)
        self.assertEqual(error.exception.code, 400)
        with self.assertRaises(HTTPError) as error:
            self.post("read-stats", {}, token="incorrect")
        self.assertEqual(error.exception.code, 401)
