from __future__ import annotations

import base64
import codecs
import time
import traceback
import uuid
from datetime import datetime, timezone
from typing import Callable

from daplink_tools.backends.base import Backend
from daplink_tools.core.models import ConnectionConfig, ToolError

from .config import RttConfig, bounded
from .memory import CHUNK_SIZE, ControlBlockSearch, InvalidControlBlock, RttMemory
from .recording import RenameError, RotatingCapture
from .textlog import sent_text


class RttController:
    """Persistent acquisition, driven only by the worker's single hardware thread.

    A pause concerns acquisition, not CPU execution. Only explicitly requested target commands
    may change CPU state. Reconnect always reuses the same complete probe identity (backend, probe
    type and serial number) in attach mode; a missing probe is waited for, never replaced by another.
    """

    def __init__(
        self,
        backend: Backend,
        emit: Callable[[dict], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.backend, self.emit, self.clock = backend, emit or (lambda event: None), clock
        self.memory = RttMemory(backend)
        self.config: RttConfig | None = None
        self.connection: ConnectionConfig | None = None
        self.enabled, self.state = False, "stopped"
        self.stream_id, self.reason, self.error = "", "", ""
        self.address: int | None = None
        self.up, self.down = [], []
        self.generation = self.sequence = self.rx_bytes = self.tx_bytes = 0
        self._decoders: dict = {}
        self._record: RotatingCapture | None = None
        self._record_error = ""
        self._record_notice_at = 0.0
        self._record_notice_bytes = 0
        self._notifying_record = False
        self._next = 0.0
        self._search_started = 0.0
        self._scan: ControlBlockSearch | None = None
        self._fixed: int | None = None
        self._refresh_at = 0.0
        self._cursor = 0
        self._phase = ""
        self._last_fault: dict | None = None
        self.taps: list[Callable[[dict], None]] = []  # Readers of the received text (flow/host.py).

    def status(self) -> dict:
        return {
            "state": self.state,
            "enabled": self.enabled,
            "stream_id": self.stream_id,
            "generation": self.generation,
            "sequence": self.sequence,
            "address": self.address,
            "reason": self.reason,
            "error": self.error,
            "last_fault": self._last_fault,
            "connected": self.backend.connected,
            "rx_bytes": self.rx_bytes,
            "tx_bytes": self.tx_bytes,
            "up_channels": [c.to_dict() for c in self.up],
            "down_channels": [c.to_dict() for c in self.down],
            "recording": bool(self._record and self._record.active),
            "record_error": self._record_error,
            "record_files": [str(p) for p in self._record.files] if self._record else [],
            "record_path": str(self._record.directory) if self._record else "",
            "record_keep": self._record.keep
            if self._record
            else (self.config.record_keep if self.config else True),
            "record_text": self.config.record_text if self.config else True,
            "record_raw": self.config.record_raw if self.config else True,
            "record_bytes": self._record.bytes if self._record else 0,
            "config": self.config.to_dict() if self.config else None,
        }

    def _state(self, state: str, reason: str = "", error: str = "", **extra):
        self.state, self.reason, self.error = state, reason, error
        self._publish({"event": "rtt_state", **self.status(), **extra})

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    def _publish(self, event: dict):
        if event["event"] != "rtt_data":
            event.setdefault("time", self._timestamp())
        self._store(event)
        if "recording" in event and event["recording"] != self.status()["recording"]:
            event.update(self.status())  # A recording failure while saving this state must not mask itself.
        self.emit(event)
        self._record_notice()

    def _store(self, event: dict):
        if self._record and self._record.active:
            try:
                self._record.write(event)
                return True
            except OSError as exc:
                self._record_failed(exc)
            except Exception as exc:
                self._remember_fault(exc, "internal", phase="record_write")
                self._record_failed(OSError(f"后端日志处理错误：{type(exc).__name__}: {exc}"))
        return False

    def _warning(self, message: str, **details):
        self._publish({"event": "rtt_warning", "stream_id": self.stream_id, "message": message, **details})

    def _record_failed(self, exc: OSError):
        self._record_error = str(exc)
        if self._record:
            self._record.error = self._record_error
            try:
                self._record.close(flush=False)
            except OSError as close_error:
                self._record_error += f"；{close_error}"
            finally:
                self._record.active = False
        self._warning(f"RTT 日志记录已停止：{self._record_error}")
        self._record_notice(force=True)

    def _record_notice(self, force: bool = False, closing: bool = False):
        record = self._record
        if not record or self._notifying_record:
            return
        now = self.clock()
        periodic = now >= self._record_notice_at + 5 and record.bytes != self._record_notice_bytes
        if not (force or record.changed or (record.active and periodic)):
            return
        self._notifying_record = True
        try:
            event = {"event": "rtt_record", **self.status(), "time": self._timestamp()}
            if closing:
                event["recording"] = False
            # Include the notification in raw history before closing. Its byte count describes
            # the snapshot just before this event; rtt_status always gives the exact total.
            was_active = record.active
            stored = self._store(event)
            close_failed = False
            if closing:
                try:
                    record.close()
                except OSError as exc:
                    close_failed = True
                    self._record_failed(exc)
            if (was_active and not stored) or close_failed:
                event.update(self.status())
            self.emit(event)
            record.changed = False
            self._record_notice_at, self._record_notice_bytes = now, record.bytes
        finally:
            self._notifying_record = False

    def _configure_search(self):
        config = self.config
        self._fixed = config.address if config.address is not None else config.symbol_address()
        if self._fixed is not None:
            if self._fixed % 4:
                raise ToolError("RTT 控制块地址必须按 4 字节对齐")
            self.memory.region(self._fixed, 24)
            self._scan = None
        else:
            if config.scan_start is not None:
                self.memory.region(config.scan_start, config.scan_size)
                ranges = [(config.scan_start, config.scan_size)]
            else:
                ranges = [
                    (r.start, r.length)
                    for r in self.backend.regions()
                    if r.kind == "ram" and r.readable and r.writable and r.length >= 24
                ]
            if not ranges or sum(length for _, length in ranges) > 16 * 1024 * 1024:
                raise ToolError("RTT 搜索范围为空或超过 16 MiB，请显式指定 RAM 搜索范围")
            self._scan = ControlBlockSearch(self.memory, ranges)
        self._search_started = self.clock()
        self._next = 0.0

    def start(self, params: dict) -> dict:
        if not self.backend.connected:
            raise ToolError("请先连接目标；采集连接应使用 attach 模式，避免额外复位或暂停")
        if self.enabled:
            raise ToolError("RTT 已启动，请先停止或使用暂停/恢复命令")
        config = RttConfig.from_dict(params)
        previous_config = self.config
        self.config = config
        try:
            self._configure_search()  # Validate before discarding the previous stopped capture.
        finally:
            self.config = previous_config
        self._cleanup_record()
        self.config = config
        if config.record_dir:
            RotatingCapture.clean_stale(config.record_dir)
        self.connection = self.backend.config
        self.stream_id = uuid.uuid4().hex
        self.sequence = self.generation = self.rx_bytes = self.tx_bytes = 0
        self._last_fault = None
        self._record_error = ""
        self._record = (
            RotatingCapture(
                config.record_dir,
                self.stream_id,
                config.record_max_bytes,
                config.record_max_files,
                keep=config.record_keep,
                text=config.record_text,
                raw=config.record_raw,
                min_free_bytes=config.record_min_free_bytes,
                config=config.to_dict(),
                connection=self.connection.to_dict(),
            )
            if config.record_dir
            else None
        )
        self.enabled = True
        self.address, self.up, self.down = None, [], []
        self._decoders = {}
        self._record_notice_at, self._record_notice_bytes = self.clock(), 0
        self._state("searching", "start")
        if self._record and self._record.error:
            self._record_failed(OSError(self._record.error))
        return self.status()

    def stop(self, reason: str = "user") -> dict:
        self._flush_decoders()
        was_enabled, self.enabled = self.enabled, False
        self.address, self.up, self.down, self._scan = None, [], [], None
        if was_enabled or self.state != "stopped":
            self._state("stopped", reason)
        self._close_record()
        return self.status()

    def _close_record(self):
        record = self._record
        if record:
            self._record_notice(force=True, closing=True)
            if any(path.name.endswith(".part") == record.keep for path in record.files):
                self._set_record_keep(record.keep, at_stop=True)

    def record(self, params: dict) -> dict:
        if set(params) != {"keep"} or not isinstance(params["keep"], bool):
            raise ToolError("rtt_record 需要布尔参数 keep")
        if not self._record or not self._record.files:
            raise ToolError("本次采集没有可保留的记录文件，请先设置 record_dir 开始采集")
        if any(not path.exists() for path in self._record.files):
            raise ToolError("本次采集的记录文件已被清理")
        self._set_record_keep(params["keep"])
        return self.status()

    def _set_record_keep(self, keep: bool, *, at_stop: bool = False):
        try:
            self._record.set_keep(keep)
            self._record_error = self._record.error
        except RenameError as exc:
            self._record_error = str(exc)
            self._rename_warning(exc, at_stop=at_stop)
        except OSError as exc:
            self._record_failed(exc)
            self._rename_warning(exc, at_stop=at_stop)
        self._record_notice(force=True)

    def _rename_warning(self, exc: OSError, *, at_stop: bool):
        files = [str(path) for path in self._record.files]
        if at_stop:
            message = "RTT 日志停止时重试改名仍失败，原文件未删除。"
        elif not self.enabled:
            message = "RTT 日志改名失败（采集已停止），原文件未删除。"
        else:
            message = "RTT 日志改名失败，将在停止时重试；当前继续写入原文件。"
        if at_stop or not self.enabled:
            message += "请释放文件占用后再次切换保存；已选择保留的 .part 文件将在下次启动时继续尝试改名。"
        self._warning(
            message + f"\n原因：{exc}\n文件位置：\n" + "\n".join(files),
            code="record_rename_failed",
            stage="stop" if at_stop else "record",
            files=files,
        )

    def _cleanup_record(self):
        record = self._record
        if record:
            try:
                record.cleanup()
            except OSError as exc:
                self._record_error = str(exc)
                files = [str(path) for path in record.files]
                self._warning(
                    f"上次 RTT 记录暂无法清理，原文件保留，本次采集可继续。请释放占用后重试清理。\n"
                    f"原因：{exc}\n文件位置：\n" + "\n".join(files),
                    code="record_cleanup_failed",
                    files=files,
                )
            self._record_notice(force=True)
            record.release()
            self._record = None

    def shutdown(self):
        try:
            self.stop("shutdown")
            self._cleanup_record()
        finally:
            if self._record:
                self._record.release()

    def pause(self, reason: str = "user") -> dict:
        if not self.enabled:
            raise ToolError("RTT 尚未启动")
        self._state("paused", reason)
        return self.status()

    def resume(self, reason: str = "user") -> dict:
        if not self.enabled:
            raise ToolError("RTT 尚未启动")
        self._flush_decoders()
        self.address, self.up, self.down = None, [], []
        if self.backend.connected:
            self._configure_search()
            self._state("searching", reason)
        else:
            self._next = 0
            self._state("disconnected", reason)
        return self.status()

    def suspend_operation(self) -> bool:
        if self.enabled and self.state not in {"paused", "error"}:
            self.pause("operation")
            return True
        return False

    def operation_finished(self, suspended: bool, success: bool) -> None:
        if not suspended:
            return
        if success:
            try:
                self.resume("operation_complete")
            except Exception as exc:
                self._state("paused", "resume_failed", str(exc))
        else:
            self._state("paused", "operation_failed", "任务失败或被取消，RTT 保持暂停；不会自动恢复 CPU 运行")

    def wait_timeout(self) -> float | None:
        due = []
        if self.enabled and self.state not in {"paused", "error"}:
            due.append(self._next)
        if self._record and self._record.active:
            due.extend(line.last + 1 for line in self._record.textlog.pending.values() if line.text)
            if self._record.bytes != self._record_notice_bytes:
                due.append(self._record_notice_at + 5)
        return max(0.0, min(due) - self.clock()) if due else None

    def _data(self, channel: int, raw: bytes, text: str, direction: str = "up", **extra):
        if direction == "up":
            self.sequence += 1
        event = {
            "event": "rtt_data",
            "stream_id": self.stream_id,
            "generation": self.generation,
            "channel": channel,
            "direction": direction,
            "received_at": self._timestamp(),
            "monotonic": self.clock(),
            "data_b64": base64.b64encode(raw).decode("ascii"),
            "text": text,
            **extra,
        }
        if direction == "up":
            event["sequence"] = self.sequence
            for tap in list(self.taps):
                tap(event)
            self._publish(event)
        else:
            self._store(event)
            self._record_notice()

    def _flush_decoders(self):
        for channel, decoder in self._decoders.items():
            try:
                text = decoder.decode(b"", final=True)
            except UnicodeError:
                text = "\ufffd"
            if text:
                self._data(channel, b"", text, decoder_flush=True)
        self._decoders = {}

    def _bind(self, address: int):
        up, down = self.memory.channels(address)
        if self.config.up_channels and any(index >= len(up) for index in self.config.up_channels):
            raise ToolError("所选 RTT 上行通道超出固件声明的通道数量")
        self._flush_decoders()
        self.address, self.up, self.down = address, up, down
        self.generation += 1
        self._cursor = 0
        self._refresh_at = self.clock() + 0.5
        self._decoders = {
            c.index: codecs.getincrementaldecoder(self.config.encoding)(errors="replace")
            for c in up
            if self.config.up_channels is None or c.index in self.config.up_channels
        }
        self._state("running", "control_block_found")
        self._publish({"event": "rtt_channels", **self.status()})

    def _search(self):
        if (
            self.config.search_timeout_ms
            and (self.clock() - self._search_started) * 1000 >= self.config.search_timeout_ms
        ):
            self._state(
                "error",
                "search_timeout",
                "未找到有效 RTT 控制块；请确认固件已启用 RTT、目标在运行及 RAM 范围正确",
            )
            return
        address = None
        if self._fixed is not None:
            try:
                self.memory.channels(self._fixed)
                address = self._fixed
            except InvalidControlBlock:
                pass
        else:
            address = self._scan.step()
            if address is None and self._scan.complete:
                self._scan.reset()
                self._next = self.clock() + 0.5
        if address is not None:
            self._bind(address)

    def _capture(self):
        self._phase = "validate_control_block"
        counts = self.memory.header(self.address)
        if counts != (len(self.up), len(self.down)):
            raise InvalidControlBlock("RTT 通道数量已改变")
        if self.clock() >= self._refresh_at:
            self._phase = "refresh_channels"
            up, down = self.memory.channels(self.address)
            if up != self.up or down != self.down:
                self._bind(self.address)
            self._refresh_at = self.clock() + 0.5
        channels = [c for c in self.up if c.index in self._decoders]
        # At most 16 KiB in one turn, with round-robin fairness between channels.
        for offset in range(min(4, len(channels))):
            channel = channels[(self._cursor + offset) % len(channels)]
            self._phase = f"read_up_channel_{channel.index}"
            raw = self.memory.read_up(channel, CHUNK_SIZE)
            if raw:
                self.rx_bytes += len(raw)
                try:
                    text = self._decoders[channel.index].decode(raw)
                except UnicodeError as exc:
                    # Preserve raw capture even for stateful codecs that reject a missing BOM.
                    self._data(channel.index, raw, "", decode_error=str(exc))
                    del self._decoders[channel.index]
                    raise ToolError(f"RTT 文本解码失败，请检查编码设置：{exc}") from exc
                self._data(channel.index, raw, text)
        if channels:
            self._cursor = (self._cursor + min(4, len(channels))) % len(channels)

    def _is_transport_error(self, exc: Exception) -> bool:
        classifier = getattr(self.backend, "is_transport_error", None)
        return bool(classifier and classifier(exc))

    def _remember_fault(self, exc: Exception, category: str, *, phase: str | None = None):
        self._last_fault = {
            "time": self._timestamp(),
            "category": category,
            "exception_type": f"{type(exc).__module__}.{type(exc).__qualname__}",
            "message": str(exc),
            "phase": phase or self._phase,
            "memory_access": self.memory.last_access if phase is None else None,
            "frequency": self.connection.frequency if self.connection else None,
            "traceback": traceback.format_exc()[-8192:],
        }

    def _internal_error(self, exc: Exception):
        self._remember_fault(exc, "internal")
        self._state("error", "internal_error", f"RTT 后端内部错误：{type(exc).__name__}: {exc}")

    def poll(self):
        if self._record and self._record.active:
            try:
                self._record.idle(self.clock())
            except OSError as exc:
                self._record_failed(exc)
            except Exception as exc:
                self._remember_fault(exc, "internal", phase="record_flush")
                self._record_failed(OSError(f"后端日志处理错误：{type(exc).__name__}: {exc}"))
            self._record_notice()
        if not self.enabled or self.state in {"paused", "error"} or self.clock() < self._next:
            return
        self._next = self.clock() + self.config.poll_interval_ms / 1000
        if not self.backend.connected:
            self._next = self.clock() + 1.0
            if self.config.auto_reconnect and self.connection:
                self._phase, self.memory.last_access = "reconnect", None
                try:
                    config = ConnectionConfig.from_dict(
                        {**self.connection.to_dict(), "connect_mode": "attach"}
                    )
                    info = self.backend.connect(config)
                except Exception as exc:
                    if not isinstance(exc, ToolError) and not self._is_transport_error(exc):
                        self._internal_error(exc)
                        return
                    self._remember_fault(exc, "connection")
                    if self.state != "disconnected" or not self.error:
                        self._state("disconnected", "waiting_for_same_probe", str(exc))
                else:
                    try:
                        self.resume("reconnected")
                    except ToolError as exc:
                        self._state("error", "configuration", str(exc))
                    except Exception as exc:
                        self._internal_error(exc)
                    self._publish(
                        {
                            "event": "rtt_connection",
                            "stream_id": self.stream_id,
                            "connected": True,
                            "device": info,
                        }
                    )
            return
        try:
            self.memory.last_access = None
            self._phase = "poll"
            tick = getattr(self.backend, "rtt_tick", None)
            if tick:
                tick()
            if self.state in {"searching", "disconnected"}:
                self._phase = "search_control_block"
                self._search()
            elif self.state == "running":
                self._capture()
        except InvalidControlBlock as exc:
            self._flush_decoders()
            self.address, self.up, self.down = None, [], []
            try:
                self._configure_search()
                self._state("searching", "control_block_changed", str(exc))
            except ToolError as config_error:
                self._state("error", "configuration", str(config_error))
        except ToolError as exc:
            self._state("error", "configuration", str(exc))
        except Exception as exc:
            if not self._is_transport_error(exc):
                # A parser/logic bug must remain visible as a software error, rather than being
                # blamed on the cable or forcing an otherwise healthy hardware session to reopen.
                self._internal_error(exc)
                return
            self._remember_fault(exc, "transport")
            # Transfer faults during a reset can be temporary. Reopen only this exact probe.
            try:
                self.backend.disconnect()
            except Exception:
                pass
            self._flush_decoders()
            self._next = self.clock() + 1.0
            self._state("disconnected", "transport_lost", str(exc))
            self._publish({"event": "rtt_connection", "stream_id": self.stream_id, "connected": False})

    def send(self, params: dict) -> dict:
        if self.state != "running":
            raise ToolError("RTT 尚未就绪或已暂停，不能发送")
        index = bounded(params.get("channel", 0), "下行通道", 0, 15)
        if index >= len(self.down):
            raise ToolError("所选下行通道不存在")
        if "text" in params and "data_b64" in params:
            raise ToolError("发送数据只能选择 text 或 data_b64 之一")
        try:
            if "data_b64" in params:
                value = params["data_b64"]
                if not isinstance(value, str) or len(value) > 90000:
                    raise ValueError("invalid base64 payload")
                raw = base64.b64decode(value, validate=True)
            else:
                value = params.get("text", "")
                if not isinstance(value, str) or len(value) > 65536:
                    raise ValueError("invalid text payload")
                raw = value.encode(self.config.encoding)
        except (ValueError, UnicodeError) as exc:
            raise ToolError(f"RTT 发送数据无效：{exc}") from exc
        if not raw or len(raw) > 65536:
            raise ToolError("一次发送应为 1 到 65536 字节")
        self.memory.header(self.address)
        count = self.memory.write_down(self.down[index], raw)
        self.tx_bytes += count
        if count:
            text, binary = sent_text(raw[:count], self.config.encoding)
            self._data(index, raw[:count], text, direction="down", binary=binary)
        return {
            "channel": index,
            "written": count,
            "requested": len(raw),
            "complete": count == len(raw),
            "remaining_b64": base64.b64encode(raw[count:]).decode("ascii"),
        }
