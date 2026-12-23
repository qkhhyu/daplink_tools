"""The worker's side of a flow (docs/flow-api.md#运行-flow_run): FlowHost on the worker's own modules.

Programming goes through prepare and execute (the same plan checks and read-back as the programming page),
a reset through control, RTT through the RTT capture, serial sources through the serial sessions and the
failure snapshot through core_snapshot. Text reaches the runner through taps on the RTT capture (called on
this thread while it polls) and on the serial sessions (called from their reader threads). No Qt imports.
"""

from __future__ import annotations

import base64
import queue
import time
from pathlib import Path

from daplink_tools import __version__
from daplink_tools.core.fault import save_snapshot
from daplink_tools.core.models import OperationContext, ToolError
from daplink_tools.serialport.ports import match_probe

from .runner import Chunk

UNAVAILABLE = "FLOW_SOURCE_UNAVAILABLE"
RTT_FIELDS = (
    "address",
    "elf",
    "scan_start",
    "scan_size",
    "up_channels",
    "search_timeout_ms",
    "poll_interval_ms",
    "encoding",
)
SERIAL_FIELDS = (
    "baudrate",
    "bytesize",
    "parity",
    "stopbits",
    "flow_control",
    "dtr",
    "rts",
    "encoding",
    "newline",
)


def native(path) -> str:
    return str(Path(path)) if path else path


class WorkerFlowHost:
    """``service`` is the worker's OperationService; ``ports`` replaces serial port names by source."""

    def __init__(self, service, ctx: OperationContext, transport_lost, ports: dict | None = None):
        self.service = service
        self.backend = service.backend
        self._connection = self.backend.config
        self.ctx = ctx
        self._transport_lost = transport_lost
        self.ports = dict(ports or {})
        self._chunks: queue.Queue[Chunk] = queue.Queue()
        self._rtt: tuple[str, bool, object] | None = None  # (source, started by the flow, tap)
        self._rtt_address: int | None = None  # Where the control block was last found, for the report.
        self._serial: dict[str, tuple[object, bool, object]] = {}  # source: (session, opened, tap)

    # --- the runner's clock, cancellation and errors -------------------------------------------------

    @staticmethod
    def monotonic() -> float:
        return time.monotonic()  # The clock of the RTT capture and the serial sessions as well.

    def check_cancel(self) -> None:
        self.ctx.check_cancel()
        self._check_connection()

    def _check_connection(self) -> None:
        # Background sampling can consume a transport exception and RTT can reattach.
        # A single verification report must never span two target sessions.
        if not self.backend.connected or self.backend.config is not self._connection:
            raise ConnectionError(self.service.rtt.error or "验证期间目标会话已断开或更换")

    def is_transport_error(self, error: BaseException) -> bool:
        return isinstance(error, Exception) and self._transport_lost(self.backend, error)

    def environment(self) -> dict:
        info = self.backend.info()
        config = self.backend.config
        return {
            "tool_version": __version__,
            "backend": info.get("backend"),
            "backend_id": info.get("backend_id"),
            "probe": {
                "backend": config.backend,
                "probe_type": info.get("probe_type") or config.probe_type,
                "probe_id": info.get("probe_id") or config.probe_id,
            },
            "target": info.get("target"),
            "frequency": config.frequency,
            "connect_mode": config.connect_mode,
            "reset_type": config.reset_type,
        }

    # --- sources -------------------------------------------------------------------------------

    def open_sources(self, sources: dict, record_dir: str | None) -> dict:
        """Start or reuse every source. The runner calls close_sources afterwards, also when this fails."""
        infos = {}
        for name, source in sources.items():
            if source["kind"] == "rtt":
                infos[name] = self._open_rtt(name, source, record_dir)
            else:
                infos[name] = self._open_serial(name, source, record_dir)
        return infos

    def _open_rtt(self, name: str, source: dict, record_dir: str | None) -> dict:
        rtt = self.service.rtt

        def tap(event: dict) -> None:
            if event.get("text"):
                self._chunks.put(Chunk(name, event.get("channel"), event["text"], event["monotonic"]))

        started = not rtt.enabled
        if started:  # A capture already running is used as it is; its own log settings apply.
            params = {key: source[key] for key in RTT_FIELDS if source.get(key) is not None}
            if record_dir:
                params.update(record_dir=record_dir, record_text=True, record_raw=False, record_keep=True)
            try:
                rtt.start(params)
            except ToolError as exc:
                raise ToolError(
                    f"RTT 来源 {name} 无法开始采集：{exc}",
                    code=UNAVAILABLE,
                    details={"source": name, "error": {"code": exc.code, "message": str(exc)}},
                ) from exc
        rtt.taps.append(tap)
        self._rtt = (name, started, tap)
        status = rtt.status()
        config = status.get("config") or {}
        return {
            "kind": "rtt",
            "started_by_flow": started,
            "address": status.get("address"),
            "config": {key: config.get(key) for key in RTT_FIELDS},
            "record_files": [native(path) for path in status.get("record_files") or []] if started else [],
        }

    def _probe_port(self, name: str) -> str:
        """The connected probe's virtual serial port: the port whose USB serial number is the probe's."""
        probe_id = self.backend.config.probe_id if self.backend.config else ""
        probes = self.service.serial.probes
        # USB serial descriptors carry no probe type. If discovery knows of multiple
        # candidates, require an explicit port even when there is only one COM device.
        if any(p.get("serial_number") == probe_id for p in probes):
            match = match_probe(probe_id, probes)
            if not match or match["probe_type"] != self.backend.config.probe_type:
                raise ToolError(
                    f"串口来源 {name}：无法按序列号 {probe_id} 唯一确定当前探针，请明确指定串口。",
                    code=UNAVAILABLE,
                    details={"source": name, "port": "probe", "probe_id": probe_id},
                )
        try:
            ports = self.service.serial.ports().get("ports") or []
        except ToolError as exc:
            raise ToolError(
                f"串口来源 {name}：{exc}", code=UNAVAILABLE, details={"source": name, "port": "probe"}
            ) from exc
        found = [entry["port"] for entry in ports if probe_id and entry.get("serial_number") == probe_id]
        if len(found) != 1:
            reason = "没有找到它的虚拟串口" if not found else f"有多个端口匹配（{'、'.join(found)}）"
            raise ToolError(
                f"串口来源 {name}：当前探针 {probe_id or '（未知）'} {reason}",
                code=UNAVAILABLE,
                details={"source": name, "port": "probe", "probe_id": probe_id, "matches": found},
            )
        return found[0]

    def _open_serial(self, name: str, source: dict, record_dir: str | None) -> dict:
        manager = self.service.serial
        if manager is None:
            raise ToolError(f"串口来源 {name}：这个进程没有串口", code=UNAVAILABLE, details={"source": name})
        port, port_from = source["port"], "flow"
        if name in self.ports:
            port, port_from = self.ports[name], "ports"
        if port == "probe":
            port, port_from = self._probe_port(name), "probe"
        settings = {key: source[key] for key in SERIAL_FIELDS if key in source}
        if record_dir:
            settings.update(record_dir=record_dir, record_text=True, record_raw=False, record_keep=True)

        def tap(event: dict) -> None:
            if event.get("direction", "rx") == "rx" and event.get("text"):
                self._chunks.put(Chunk(name, None, event["text"], event["monotonic"]))

        try:
            session, opened = manager.use(port, settings)
        except ToolError as exc:
            raise ToolError(
                f"串口来源 {name}（{port}）无法使用：{exc}",
                code=UNAVAILABLE,
                details={"source": name, "port": port, "error": {"code": exc.code, "message": str(exc)}},
            ) from exc
        session.taps.append(tap)
        self._serial[name] = (session, opened, tap)
        snapshot = session.snapshot()
        config = snapshot.get("config") or {}
        return {
            "kind": "serial",
            "opened_by_flow": opened,
            "port": port,
            "port_from": port_from,
            "config": {key: config.get(key) for key in SERIAL_FIELDS},
            "device": {
                key: value for key, value in (snapshot.get("device") or {}).items() if value is not None
            },
            "record_files": [native(path) for path in snapshot.get("record_files") or []] if opened else [],
        }

    def close_sources(self) -> dict:
        """Stop the capture and close the ports the flow started; later log volumes go into the report."""
        infos: dict = {}
        if self._rtt is not None:
            name, started, tap = self._rtt
            self._rtt = None
            rtt = self.service.rtt
            if tap in rtt.taps:
                rtt.taps.remove(tap)
            info = {"address": rtt.address if rtt.address is not None else self._rtt_address}
            if started:
                stopped = rtt.stop("flow")
                info["record_files"] = [native(path) for path in stopped.get("record_files") or []]
            infos[name] = info
        serial, self._serial = self._serial, {}
        # Several source names may resolve to one port. Release the opening reference
        # last so its close request runs only after all aliases have let go.
        for name, (session, opened, tap) in reversed(serial.items()):
            if tap in session.taps:
                session.taps.remove(tap)
            self.service.serial.release(session, close=opened)
            if opened:
                infos[name] = {
                    "record_files": [native(path) for path in session.snapshot().get("record_files") or []]
                }
        return infos

    def source_error(self, source: str) -> str | None:
        if self._rtt is not None and self._rtt[0] == source:
            rtt = self.service.rtt
            if rtt.state == "error":
                return rtt.error or "RTT 采集出错"
            if not rtt.enabled:
                return "RTT 采集已停止"
            return None
        if source in self._serial:
            session = self._serial[source][0]
            if session.state == "error":
                return session.error or f"{session.port} 出错"
            if session.state == "closed":
                return f"{session.port} 已关闭"
        return None

    def poll(self, timeout: float) -> list[Chunk]:
        """Text that arrived, waiting at most ``timeout``; the RTT capture and the watch are polled here."""
        deadline = time.monotonic() + max(0.0, timeout)
        chunks: list[Chunk] = []
        while True:
            self._check_connection()
            due = self.service.wait_timeout()
            if due is not None and due <= 0:
                self.service.poll()
                self._check_connection()
                due = self.service.wait_timeout()
                if self._rtt is not None and self.service.rtt.address is not None:
                    self._rtt_address = self.service.rtt.address
            while True:
                try:
                    chunks.append(self._chunks.get_nowait())
                except queue.Empty:
                    break
            remaining = deadline - time.monotonic()
            if chunks or remaining <= 0:
                return chunks
            wait = remaining if due is None else min(remaining, max(due, 0.001))
            try:
                chunks.append(self._chunks.get(timeout=wait))
            except queue.Empty:
                pass

    # --- steps ---------------------------------------------------------------------------------

    def program(self, images: list[dict], preserve: bool, reset_before: bool, run_after: bool) -> dict:
        params = {
            "kind": "program",
            "images": images,
            "preserve": preserve,
            "reset_before": reset_before,
            "run_after": run_after,
        }
        plan = self.service.dispatch("prepare", params, self.ctx)
        result = self.service.dispatch("execute", {"token": plan["token"], "require_reset": True}, self.ctx)
        return {
            "files": [
                {"size": image["size"], "sha256": image["sha256"]} for image in plan.get("images") or []
            ],
            "bytes": sum(segment["length"] for segment in plan.get("segments") or []),
            "verified": bool(result.get("verified")),
            "state": str(result.get("state") or ""),
        }

    def reset(self, halt: bool) -> dict:
        result = self.service.dispatch("control", {"action": "reset_halt" if halt else "reset"}, self.ctx)
        return {"reset_type": self.backend.config.reset_type, "state": str(result.get("state") or "")}

    def send(self, source: str, channel: int | None, data: bytes) -> dict:
        if self._rtt is not None and self._rtt[0] == source:
            payload = {"channel": channel or 0, "data_b64": base64.b64encode(data).decode("ascii")}
            result = self.service.rtt.send(payload)
        elif source in self._serial:
            result = self._serial[source][0].send(data)
        else:
            raise ToolError(f"来源 {source} 没有打开", code=UNAVAILABLE, details={"source": source})
        return {"bytes": int(result.get("written") or 0), "complete": bool(result.get("complete"))}

    def snapshot(self, keep_halted: bool, path: str) -> dict:
        """The F4 snapshot file, which the diagnostics page opens."""
        taken = self.service.dispatch("core_snapshot", {"keep_halted": keep_halted}, self.ctx)
        written = save_snapshot(path, taken)
        kept = bool(keep_halted and taken.get("halted") and taken.get("state_after") == "HALTED")
        return {"path": native(written), "error": taken.get("warning"), "kept_halted": kept}
