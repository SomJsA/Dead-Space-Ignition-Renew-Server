"""Explicit capture sinks for same-process adapter validation."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .models import CaptureEvent


def capture_event_payload(event: CaptureEvent) -> dict[str, Any]:
    payload = asdict(event)
    payload["result"]["status"] = event.result.status.value
    return payload


class MemoryCaptureSink:
    def __init__(self) -> None:
        self.events: list[CaptureEvent] = []

    def record(self, event: CaptureEvent) -> None:
        self.events.append(event)


class JsonlCaptureSink:
    """Append opt-in capture events as one JSON object per line.

    The capture contains guest data and should only be enabled in a test build.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record(self, event: CaptureEvent) -> None:
        encoded = json.dumps(
            capture_event_payload(event),
            ensure_ascii=True,
            separators=(",", ":"),
        )
        with self._lock:
            with self.path.open("a", encoding="utf-8", newline="\n") as output:
                output.write(encoded)
                output.write("\n")
