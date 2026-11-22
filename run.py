#!/usr/bin/env python3
"""Start the local Dead Space Ignition compatibility server."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from hleig_private import (
    DEFAULT_LOCAL_XUID,
    TITLE_ID,
    JsonLeaderboardStore,
    LeaderboardStore,
    StoreError,
    load_or_create_local_xuid,
)
from hleig_private.app import PrivateStatsApplication
from hleig_private.http_server import PrivateStatsServer


def parse_args() -> argparse.Namespace:
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="Local stats/achievement compatibility service for Dead Space Ignition."
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--storage",
        choices=("sqlite", "json"),
        default="sqlite",
        help="sqlite (default) or in-memory storage with atomic JSON persistence",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="persistence path; defaults to data/leaderboard.sqlite3 or .json",
    )
    authentication = parser.add_mutually_exclusive_group()
    authentication.add_argument(
        "--token",
        help="optional local bearer token; defaults to HLEIG_PRIVATE_SERVER_TOKEN",
    )
    authentication.add_argument(
        "--token-file",
        type=Path,
        help="read the bearer token from a file containing a single ASCII token",
    )
    parser.add_argument(
        "--local-xuid",
        default=None,
        help=f"explicit synthetic XUID; defaults to {DEFAULT_LOCAL_XUID}",
    )
    parser.add_argument(
        "--identity-file",
        type=Path,
        default=None,
        help="load or create a local synthetic XUID JSON file",
    )
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="explicitly allow binding beyond loopback; use a token and trusted network",
    )
    args = parser.parse_args()
    if args.token_file is not None:
        try:
            args.token = args.token_file.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            parser.error("cannot read an ASCII bearer token from --token-file")
        if not args.token or any(not 33 <= ord(char) <= 126 for char in args.token):
            parser.error("--token-file must contain one nonempty bearer token")
    elif args.token is None:
        args.token = os.environ.get("HLEIG_PRIVATE_SERVER_TOKEN")
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}
    if args.host not in loopback_hosts and not args.allow_non_loopback:
        parser.error(
            "non-loopback --host requires --allow-non-loopback; "
            "prefer SSH forwarding or a trusted tunnel"
        )
    if args.db is None:
        filename = "leaderboard.sqlite3" if args.storage == "sqlite" else "leaderboard.json"
        args.db = root / "data" / filename
    if args.local_xuid is not None and args.identity_file is not None:
        parser.error("--local-xuid and --identity-file are mutually exclusive")
    if args.identity_file is not None:
        try:
            args.local_xuid = load_or_create_local_xuid(args.identity_file)
        except StoreError as exc:
            parser.error(str(exc))
    elif args.local_xuid is None:
        args.local_xuid = DEFAULT_LOCAL_XUID
    return args


def main() -> int:
    args = parse_args()
    store_type = LeaderboardStore if args.storage == "sqlite" else JsonLeaderboardStore
    store = store_type(args.db, title_id=TITLE_ID, local_xuid=args.local_xuid)
    app = PrivateStatsApplication(store)
    server = PrivateStatsServer((args.host, args.port), app, token=args.token)
    host, port = server.server_address[:2]
    print(f"HLEIG private stats compatibility service: http://{host}:{port}")
    print("Live-compatible: false. Title reachability: false without an XAM adapter.")
    print(f"Storage: {args.storage} ({args.db.resolve()})")
    if args.token:
        print("Bearer authentication: enabled")
    else:
        print("Bearer authentication: disabled (local development mode)")
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        print(
            "SECURITY WARNING: the service is reachable beyond loopback. "
            "It has no Xbox LIVE authentication or TLS; use a trusted network/tunnel."
        )
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
