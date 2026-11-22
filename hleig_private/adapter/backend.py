"""Strict local HTTP backend for the test-only XAM adapter."""

from __future__ import annotations

import json
import math
import socket
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from .models import BackendError, BackendFailureKind

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"private stats backend redirect refused: {newurl}",
            headers,
            fp,
        )


class HttpStatsBackend:
    """Call the loopback private stats service without pretending to be LIVE."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout_seconds: float = 1.0,
        allow_non_loopback: bool = False,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme.lower() != "http":
            raise ValueError("private stats backend supports plain HTTP loopback only")
        if not parsed.hostname:
            raise ValueError("private stats backend URL needs a host")
        if not allow_non_loopback and parsed.hostname.lower() not in LOOPBACK_HOSTS:
            raise ValueError("non-loopback private stats backend requires explicit opt-in")
        if parsed.username or parsed.password:
            raise ValueError("credentials in the URL are not supported")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout_seconds = float(timeout_seconds)
        self.allow_non_loopback = allow_non_loopback
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def read_stats(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/v1/xam/read-stats", payload)

    def write_stats(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/v1/xam/write-stats", payload)

    def flush_stats(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/v1/xam/flush-stats", payload)

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")

        try:
            with self._opener.open(request, timeout=self.timeout_seconds) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                status = response.status
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise BackendError(
                    BackendFailureKind.TIMEOUT,
                    "private stats backend timed out",
                ) from exc
            raise BackendError(
                BackendFailureKind.UNREACHABLE,
                f"private stats backend is unreachable: {reason}",
            ) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise BackendError(
                BackendFailureKind.TIMEOUT,
                "private stats backend timed out",
            ) from exc
        except (ConnectionError, OSError) as exc:
            raise BackendError(
                BackendFailureKind.UNREACHABLE,
                f"private stats backend connection failed: {exc}",
            ) from exc

        if len(raw) > MAX_RESPONSE_BYTES:
            raise BackendError(
                BackendFailureKind.PROTOCOL,
                f"private stats backend response exceeds {MAX_RESPONSE_BYTES} bytes",
            )
        if status < 200 or status >= 300:
            raise BackendError(
                BackendFailureKind.REJECTED,
                f"private stats backend returned HTTP {status}",
            )
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BackendError(
                BackendFailureKind.PROTOCOL,
                "private stats backend returned invalid JSON",
            ) from exc
        if not isinstance(decoded, dict):
            raise BackendError(
                BackendFailureKind.PROTOCOL,
                "private stats backend response root must be an object",
            )
        if "error" in decoded:
            raise BackendError(
                BackendFailureKind.REJECTED,
                "private stats backend returned an error object with HTTP 2xx",
            )
        return decoded

    @staticmethod
    def _http_error(exc: urllib.error.HTTPError) -> BackendError:
        detail = ""
        try:
            raw = exc.read(64 * 1024).decode("utf-8", errors="replace")
            decoded = json.loads(raw)
            if isinstance(decoded, dict):
                error = decoded.get("error")
                if isinstance(error, dict) and isinstance(error.get("message"), str):
                    detail = f": {error['message']}"
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass

        if exc.code in (401, 403):
            kind = BackendFailureKind.UNAUTHORIZED
        elif exc.code in (408, 504):
            kind = BackendFailureKind.TIMEOUT
        elif exc.code in (429, 502, 503):
            kind = BackendFailureKind.UNREACHABLE
        else:
            kind = BackendFailureKind.REJECTED
        return BackendError(kind, f"private stats backend returned HTTP {exc.code}{detail}")
