"""Tests for local synthetic identity creation."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

SERVER_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER_ROOT))

from hleig_private import (  # noqa: E402
    StoreError,
    load_local_synthetic_xuid,
    load_or_create_local_xuid,
)


class LocalIdentityTests(unittest.TestCase):
    def test_identity_is_local_random_and_stable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "identity.json"
            first = load_or_create_local_xuid(path)
            second = load_or_create_local_xuid(path)
            self.assertEqual(first, second)
            self.assertEqual(len(first), 16)
            self.assertNotEqual(first, "0000000000000000")
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["kind"], "local-synthetic-xuid")
            self.assertEqual(payload["xuid"], first)

    def test_identity_loader_rejects_unmarked_xuid_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "identity.json"
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "kind": "xbox-live-account",
                        "xuid": "F000000000000001",
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(StoreError, "not marked as a synthetic XUID"):
                load_local_synthetic_xuid(path)

    def test_concurrent_first_start_creates_one_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "identity.json"
            barrier = threading.Barrier(16)

            def load(_: int) -> str:
                barrier.wait(timeout=5)
                return load_or_create_local_xuid(path)

            with ThreadPoolExecutor(max_workers=16) as executor:
                identities = list(executor.map(load, range(16)))

            self.assertEqual(len(set(identities)), 1)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["xuid"], identities[0])
            self.assertEqual(list(path.parent.glob("*.lock")), [])
            self.assertEqual(list(path.parent.glob("*.tmp")), [])
            self.assertEqual(list(path.parent.glob(".*.tmp")), [])

    @unittest.skipUnless(os.name == "nt", "Windows identity lock deletion")
    def test_published_identity_survives_access_denied_on_lock_creation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "identity.json"
            expected = "F000000000000001"

            def publish_then_deny(*args):
                path.write_text(json.dumps({"schema_version": 1, "kind": "local-synthetic-xuid",
                                            "xuid": expected}), encoding="utf-8")
                raise PermissionError(13, "Access denied")

            with patch("hleig_private.identity.os.open", side_effect=publish_then_deny):
                self.assertEqual(load_or_create_local_xuid(path), expected)


if __name__ == "__main__":
    unittest.main()
