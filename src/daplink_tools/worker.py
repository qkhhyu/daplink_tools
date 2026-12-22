"""JSON-lines worker. stdout is exclusively protocol; hardware lives in this process."""

from __future__ import annotations

import argparse
import json
import logging
import queue
import sys
import threading
import time
import traceback

from .core.events import EventWriter
from .core.models import Cancelled, OperationContext, ToolError
from .core.service import OperationService

# pyOCD warns "... is not in a secure state" when an nRF54L is *unlocked*, the normal development
# state. Shown in the log it reads like a fault, so it is dropped (flash_daplink.bat did the same).
LOG_NOISE = ("not in a secure state",)


def main(argv: list[str] | None = None) -> int:
    # The window decodes stderr as UTF-8 (ui/client.py), whatever the console code page is; argparse
    # errors and tracebacks carry Chinese text, so set it before anything can be written.
    if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(prog="daplink-tools --worker")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--demo-scenario", default="mixed", help="模拟探针场景，只与 --demo 一起使用")
    args = parser.parse_args(argv)
    if args.demo_scenario != "mixed" and not args.demo:
        parser.error("--demo-scenario 只能与 --demo 一起使用")
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    output = sys.stdout
    sys.stdout = sys.stderr
    writer = EventWriter(output)
    emit = writer.emit

    class EventLogHandler(logging.Handler):
        def emit(self, record):
            message = record.getMessage()
            if not any(noise in message for noise in LOG_NOISE):
                emit({"event": "log", "level": record.levelname, "message": message})

    logging.basicConfig(level=logging.WARNING, handlers=[EventLogHandler()], force=True)
    if args.demo:
        from .backends.demo import SCENARIOS, DemoBackend

        if args.demo_scenario not in SCENARIOS:
            parser.error(f"未知的模拟场景：{args.demo_scenario}（可用：{'、'.join(SCENARIOS)}）")
        backend = DemoBackend(args.demo_scenario)
    else:
        from .backends.pyocd_backend import PyOcdBackend

        backend = PyOcdBackend()
    service = OperationService(backend, emit)
    requests: queue.Queue = queue.Queue()
    cancellations: dict[str, threading.Event] = {}
    cancel_lock = threading.Lock()

    def receive() -> None:
        try:
            for line in sys.stdin:
                try:
                    request = json.loads(line)
                    if not isinstance(request, dict):
                        raise ValueError("request must be an object")
                    if request.get("command") == "cancel":
                        with cancel_lock:
                            event = cancellations.get(request.get("target_id"))
                            if event:
                                event.set()
                        continue
                    task_id = request.get("id")
                    if not isinstance(task_id, str):
                        raise ValueError("request id missing")
                    cancel = threading.Event()
                    with cancel_lock:
                        cancellations[task_id] = cancel
                    requests.put((request, cancel))
                except (ValueError, TypeError) as exc:
                    emit({"event": "log", "level": "ERROR", "message": f"无效工作进程请求：{exc}"})
        finally:
            with cancel_lock:
                for event in cancellations.values():
                    event.set()
            requests.put(({"id": "eof", "command": "shutdown"}, threading.Event()))

    emit({"event": "ready", "protocol": 1, "demo": args.demo})
    threading.Thread(target=receive, name="request-reader", daemon=True).start()
    try:
        while True:
            # Background capture, the variable watch and foreground operations share this owner thread.
            # No second pyOCD session, polling thread, or simultaneous USB operation is created for them.
            try:
                request, cancel = requests.get(timeout=service.wait_timeout())
            except queue.Empty:
                service.poll()
                continue
            task_id, command = request["id"], request.get("command")
            if command == "shutdown":
                break
            started = time.monotonic()
            context = OperationContext(cancel, lambda event: emit({"id": task_id, **event}))
            try:
                context.check_cancel()
                result = service.dispatch(command, request.get("params", {}), context)
                emit(
                    {
                        "event": "result",
                        "id": task_id,
                        "command": command,
                        "result": result,
                        "connected": backend.connected,
                        "elapsed": time.monotonic() - started,
                    }
                )
            except Exception as exc:
                if not isinstance(exc, ToolError):
                    traceback.print_exc(file=sys.stderr)
                    # Transport loss invalidates the session. Algorithm/verification errors
                    # retain a halted session so the operator can inspect or retry.
                    try:
                        from pyocd.core.exceptions import ProbeError, TransferError

                        if isinstance(exc, (ProbeError, TransferError)):
                            backend.disconnect()
                    except Exception:
                        pass
                emit(
                    {
                        "event": "error",
                        "id": task_id,
                        "command": command,
                        "message": str(exc) or type(exc).__name__,
                        "type": type(exc).__name__,
                        "cancelled": isinstance(exc, Cancelled),
                        "connected": backend.connected,
                        # For programs; the message stays what people read. See docs/probe-api.md.
                        "code": getattr(exc, "code", None),
                        "details": getattr(exc, "details", None) or {},
                    }
                )
            finally:
                with cancel_lock:
                    cancellations.pop(task_id, None)
    finally:
        try:
            try:
                service.shutdown()
            finally:
                backend.disconnect()
        finally:
            writer.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
