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
            try:
                return self.post("bind", self.CODE, device, "windows" if device % 2 else "android")
            except HTTPError as error:
                self.assertEqual(error.code, 409)
                return json.load(error)["error"]

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = dict(zip(range(1, 7), pool.map(bind, range(1, 7))))
        self.assertEqual(sum(item.get("status") == "bound" for item in results.values()), 5)
        rejected, = [device for device, item in results.items() if item.get("code") == "device_limit"]
        removed = next(device for device in results if device != rejected)
        platform = "windows" if removed % 2 else "android"
        self.assertEqual(bind(removed)["device_count"], 5)
        self.post("unbind", {}, removed, platform)
        self.assertEqual(bind(rejected)["device_count"], 5)
        with self.assertRaises(HTTPError) as error:
            self.post("write-stats", self.score(5), removed, platform)
        self.assertEqual(error.exception.code, 403)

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
