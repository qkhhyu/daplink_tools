"""Bounded asynchronous protocol delivery, so a stalled reader cannot block probe operations."""

from __future__ import annotations

import json
import threading
from collections import deque

# Display copies of stream data that may be dropped when the window reads too slowly, each kind with its
# own bound, and the gap event that reports the drops (fields identifying the stream first).
DATA_EVENTS = {
    "rtt_data": ("rtt_gap", ("stream_id",)),
    "serial_data": ("serial_gap", ("port", "stream_id")),  # docs/serial-api.md#数据-serial_data
}


class EventWriter:
    def __init__(self, stream, max_data_events: int = 256):
        self.stream, self.max_data_events = stream, max_data_events
        self._queue = deque()
        self._condition = threading.Condition()
        self._data_count = dict.fromkeys(DATA_EVENTS, 0)
        self._drops: dict[tuple, tuple[int, int]] = {}
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="protocol-writer", daemon=True)
        self._thread.start()

    def emit(self, event: dict) -> None:
        kind = event.get("event")
        is_data = kind in DATA_EVENTS
        with self._condition:
            if self._closed:
                return
            if is_data and self._data_count[kind] >= self.max_data_events:
                gap, fields = DATA_EVENTS[kind]
                key = gap, tuple((field, event.get(field)) for field in fields)
                chunks, size = self._drops.get(key, (0, 0))
                payload = event.get("data_b64", "")
                self._drops[key] = chunks + 1, size + len(payload) * 3 // 4 - payload.count("=")
                return
            self._queue.append(event)
            if is_data:
                self._data_count[kind] += 1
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
                    if event and event.get("event") in DATA_EVENTS:
                        self._data_count[event["event"]] -= 1
                    if event is None and not drops and self._closed:
                        return
                # Only the writer accesses stdout. Control responses are never dropped.
                for (gap, fields), (chunks, size) in drops.items():
                    self._write(
                        {
                            "event": gap,
                            **dict(fields),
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
