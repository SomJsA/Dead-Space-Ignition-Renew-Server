"""Local synthetic identity creation without any Xbox LIVE dependency."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path

from .db import StoreError, normalize_xuid

IDENTITY_SCHEMA_VERSION = 1
IDENTITY_KIND = "local-synthetic-xuid"
IDENTITY_LOCK_TIMEOUT_SECONDS = 5.0
IDENTITY_STALE_LOCK_SECONDS = 30.0


def load_local_synthetic_xuid(identity_path: str | Path) -> str:
    """Load a local identity only when it is explicitly marked synthetic."""

    path = Path(identity_path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StoreError(f"cannot load local identity {path}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != IDENTITY_SCHEMA_VERSION:
        raise StoreError("local identity has an unsupported schema")
    if payload.get("kind") != IDENTITY_KIND:
        raise StoreError("local identity is not marked as a synthetic XUID")
    return normalize_xuid(payload.get("xuid"))


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _acquire_identity_lock(identity_path: Path, lock_path: Path) -> int | None:
    deadline = time.monotonic() + IDENTITY_LOCK_TIMEOUT_SECONDS
    while True:
        if identity_path.exists():
            return None
        try:
            descriptor = os.open(
                lock_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
        except PermissionError:
            # Windows may report access denied while the winning worker removes
            # its lock. The identity is already atomically available at that point.
            if os.name == "nt" and identity_path.is_file():
                return None
            raise
        except FileExistsError:
            if identity_path.exists():
                return None
            try:
                if time.time() - lock_path.stat().st_mtime > IDENTITY_STALE_LOCK_SECONDS:
                    _safe_unlink(lock_path)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise StoreError("timed out waiting for the local identity lock")
            time.sleep(0.01)
        else:
            try:
                os.write(
                    descriptor,
                    f"{os.getpid()}:{threading.get_ident()}\n".encode("ascii"),
                )
            except OSError:
                try:
                    os.close(descriptor)
                finally:
                    _safe_unlink(lock_path)
                raise
            return descriptor


def load_or_create_local_xuid(path: str | Path) -> str:
    """Load a local XUID or atomically create a non-zero random synthetic ID."""

    identity_path = Path(path)
    if identity_path.exists():
        return load_local_synthetic_xuid(identity_path)

    identity_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = identity_path.with_name(f".{identity_path.name}.lock")
    lock_descriptor: int | None = None
    temporary: Path | None = None
    try:
        lock_descriptor = _acquire_identity_lock(identity_path, lock_path)
        if lock_descriptor is None:
            return load_local_synthetic_xuid(identity_path)
        if identity_path.exists():
            return load_local_synthetic_xuid(identity_path)

        xuid = f"{secrets.randbits(64) or 1:016X}"
        temporary = identity_path.with_name(
            f".{identity_path.name}.{os.getpid()}."
            f"{threading.get_ident()}.{secrets.token_hex(8)}.tmp"
        )
        descriptor = os.open(
            temporary,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
            json.dump(
                {
                    "schema_version": IDENTITY_SCHEMA_VERSION,
                    "kind": IDENTITY_KIND,
                    "xuid": xuid,
                },
                output,
                sort_keys=True,
                separators=(",", ":"),
            )
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, identity_path)
        temporary = None
        if os.name != "nt":
            directory_fd = os.open(identity_path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        return xuid
    finally:
        if temporary is not None:
            _safe_unlink(temporary)
        if lock_descriptor is not None:
            try:
                os.close(lock_descriptor)
            except OSError:
                pass
            _safe_unlink(lock_path)
