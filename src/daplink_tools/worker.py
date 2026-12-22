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
from .core.service import OperationService, transport_lost
from .serialport.manager import SerialManager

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
    parser.add_argument("--openocd-scenario", default="normal", help=argparse.SUPPRESS)  # Tests only.
    args = parser.parse_args(argv)
    if args.demo_scenario != "mixed" and not args.demo:
        parser.error("--demo-scenario 只能与 --demo 一起使用")
    if args.openocd_scenario != "normal" and not args.demo:
        parser.error("--openocd-scenario 只能与 --demo 一起使用")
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
    from .backends.openocd_backend import OpenOcdBackend
    from .backends.router import BackendRouter

    if args.demo:
        from .backends.demo import SCENARIOS, DemoBackend
        from .backends.openocd_sim import SCENARIOS as OPENOCD_SCENARIOS

        if args.demo_scenario not in SCENARIOS:
            parser.error(f"未知的模拟场景：{args.demo_scenario}（可用：{'、'.join(SCENARIOS)}）")
        if args.openocd_scenario not in OPENOCD_SCENARIOS:
            parser.error(f"未知的 OpenOCD 模拟场景：{args.openocd_scenario}")
        primary = DemoBackend(args.demo_scenario)
    else:
        from .backends.pyocd_backend import PyOcdBackend

        primary = PyOcdBackend()
    # One backend at a time holds the probe: pyOCD (or demo mode's) or an OpenOCD process of our own.
    openocd = OpenOcdBackend(emit, simulated=args.demo, sim_scenario=args.openocd_scenario)
    backend = BackendRouter(primary, openocd)
    service = OperationService(backend, emit)
    # Serial ports have their own command thread and never wait for the target (docs/serial-api.md#调度).
    serial = SerialManager(emit, simulated=getattr(backend, "uart", None))
    service.serial = serial
    requests: queue.Queue = queue.Queue()
    serial_requests: queue.Queue = queue.Queue()
    cancellations: dict[str, threading.Event] = {}
    cancel_lock = threading.Lock()

    def serial_lane() -> None:
        while True:
            request = serial_requests.get()
            if request is None:
                return
            task_id, command = request["id"], request["command"]
            started = time.monotonic()
            try:
                result = serial.dispatch(command, request.get("params", {}))
                emit(
                    {
                        "event": "result",
                        "id": task_id,
                        "command": command,
                        "result": result,
                        "elapsed": time.monotonic() - started,
                    }
                )
            except Exception as exc:
                if not isinstance(exc, ToolError):
                    traceback.print_exc(file=sys.stderr)
                emit(
                    {
                        "event": "error",
                        "id": task_id,
                        "command": command,
                        "message": str(exc) or type(exc).__name__,
                        "type": type(exc).__name__,
                        "cancelled": False,
                        "code": getattr(exc, "code", None),
                        "details": getattr(exc, "details", None) or {},
                    }
                )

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
                    if str(request.get("command", "")).startswith("serial_"):
                        serial_requests.put(request)
                        continue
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
    lane = threading.Thread(target=serial_lane, name="serial-commands", daemon=True)
    lane.start()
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
                if command == "discover":
                    serial.set_probes(result.get("probes", []))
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
                    if transport_lost(backend, exc):
                        try:
                            service.connection_lost()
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
                serial_requests.put(None)
                lane.join(5.0)
                serial.shutdown()
            finally:
                try:
                    service.shutdown()
                finally:
                    backend.disconnect()
        finally:
            writer.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
