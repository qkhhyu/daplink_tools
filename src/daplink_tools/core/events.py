"""Bounded asynchronous protocol delivery, so a stalled reader cannot block probe operations."""

from __future__ import annotations

import json
import threading
from collections import deque


class EventWriter:
    def __init__(self, stream, max_data_events: int = 256):
        self.stream, self.max_data_events = stream, max_data_events
        self._queue = deque()
        self._condition = threading.Condition()
        self._data_count = 0
        self._drops: dict[str, tuple[int, int]] = {}
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="protocol-writer", daemon=True)
        self._thread.start()

    def emit(self, event: dict) -> None:
        is_data = event.get("event") == "rtt_data"
        with self._condition:
            if self._closed:
                return
            if is_data and self._data_count >= self.max_data_events:
                stream = event["stream_id"]
                chunks, size = self._drops.get(stream, (0, 0))
                payload = event.get("data_b64", "")
                self._drops[stream] = chunks + 1, size + len(payload) * 3 // 4 - payload.count("=")
                return
            self._queue.append(event)
            self._data_count += is_data
            self._condition.notify()

    def _write(self, event):
        self.stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        self.stream.flush()

    def _run(self):
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: self._queue or self._drops or self._closed)
                    drops, self._drops = self._drops, {}
                    event = self._queue.popleft() if self._queue else None
                    if event and event.get("event") == "rtt_data":
                        self._data_count -= 1
                    if event is None and not drops and self._closed:
                        return
                # Only the writer accesses stdout. Control responses are never dropped.
                for stream, (chunks, size) in drops.items():
                    self._write(
                        {
                            "event": "rtt_gap",
                            "stream_id": stream,
                            "reason": "consumer_slow",
                            "dropped_events": chunks,
                            "dropped_bytes": size,
                        }
                    )
                if event is not None:
                    self._write(event)
        except (OSError, ValueError):
            # Parent closed the pipe. Hardware cleanup is left to the operation thread.
            with self._condition:
                self._closed = True
                self._queue.clear()

    def close(self, timeout: float = 2.0) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify()
        self._thread.join(timeout)
