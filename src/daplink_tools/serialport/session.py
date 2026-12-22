"""One open serial port: reader thread, decoding, recording, reopening and sending (docs/serial-api.md)."""

from __future__ import annotations

import base64
import codecs
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Callable

from daplink_tools.core.models import ToolError
from daplink_tools.rtt.recording import RenameError, RotatingCapture
from daplink_tools.rtt.textlog import sent_text

from . import IO_ERROR, NOT_OPEN
from .config import SerialConfig
from .ports import apply
from .textlog import SerialTextLog, format_serial_header

READ_SIZE = 4096
WRITE_CHUNK = 1024
MAX_SEND = 65536
NOTICE_INTERVAL = 5.0  # Seconds between serial_record events while the files grow.

log = logging.getLogger(__name__)


def safe_name(port: str) -> str:
    """The port name as part of a file name: characters Windows does not allow become ``_``."""
    return re.sub(r'[\\/:*?"<>|\s]', "_", port) or "_"


def timestamp() -> str:
    """UTC with milliseconds, as RTT writes it (``+00:00``: Python 3.10 cannot read a ``Z``)."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def configure(port, config: SerialConfig) -> None:
    custom = getattr(port, "apply_config", None)
    if custom:
        custom(config)
    else:
        apply(port, config)


class SerialSession:
    """Owned by the manager. The reader thread is the only reader of the port; ``send`` may be called
    from the serial command thread and the flow thread. ``_lock`` guards state, decoder and record."""

    def __init__(
        self,
        port: str,
        config: SerialConfig,
        device: dict,
        *,
        emit: Callable[[dict], None],
        opener: Callable,
        lister: Callable[[], list[dict]],
        clock: Callable[[], float] = time.monotonic,
    ):
        self.port, self.config, self.device = port, config, device
        self.emit, self._opener, self._lister, self.clock = emit, opener, lister, clock
        self.state, self.reason, self.error = "closed", "", ""
        self.stream_id = uuid.uuid4().hex
        self.generation = self.sequence = self.rx_bytes = self.tx_bytes = 0
        self.opened_at = ""
        self.in_use = 0  # Flows using the port; serial_close waits for them (SERIAL_IN_USE).
        self.taps: list[Callable[[dict], None]] = []
        self._port = None
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._decoder = self._new_decoder()
        self._record: RotatingCapture | None = None
        self._record_error = ""
        self._notice_at = 0.0
        self._notice_bytes = 0
        self._notifying = False
        self._reopen_error = ""

    def _new_decoder(self):
        return codecs.getincrementaldecoder(self.config.encoding)(errors="replace")

    # --- snapshot and events ----------------------------------------------------------------------

    def _signals(self) -> dict:
        port = self._port
        signals = {}
        for name in ("cts", "dsr", "ri", "cd"):
            try:
                signals[name] = bool(getattr(port, name)) if port is not None else None
            except Exception:
                signals[name] = None
        signals["dtr"] = self.config.dtr
        signals["rts"] = self.config.rts if self.config.flow_control != "rtscts" else None
        return signals

    def snapshot(self) -> dict:
        record = self._record
        return {
            "port": self.port,
            "state": self.state,
            "reason": self.reason,
            "error": self.error,
            "stream_id": self.stream_id,
            "generation": self.generation,
            "sequence": self.sequence,
            "config": self.config.to_dict(),
            "device": dict(self.device),
            "rx_bytes": self.rx_bytes,
            "tx_bytes": self.tx_bytes,
            "signals": self._signals(),
            "opened_at": self.opened_at,
            "recording": bool(record and record.active),
            "record_path": str(record.directory) if record else "",
            "record_keep": record.keep if record else self.config.record_keep,
            "record_text": self.config.record_text,
            "record_raw": self.config.record_raw,
            "record_bytes": record.bytes if record else 0,
            "record_files": [str(path) for path in record.files] if record else [],
            "record_error": self._record_error,
            "time": timestamp(),
        }

    def _publish(self, event: dict) -> None:
        self._store(event)
        self.emit(event)
        self._record_notice()

    def _set_state(self, state: str, reason: str, error: str = "") -> None:
        self.state, self.reason, self.error = state, reason, error
        self._publish({"event": "serial_state", **self.snapshot()})

    def _warning(self, code: str, message: str) -> None:
        self._publish(
            {
                "event": "serial_warning",
                "port": self.port,
                "stream_id": self.stream_id,
                "code": code,
                "message": message,
            }
        )

    # --- recording (the rules of RTT: rtt/controller.py) ------------------------------------------

    def _start_record(self) -> None:
        config = self.config
        if not config.record_dir:
            return
        prefix = f"serial-{safe_name(self.port)}"
        RotatingCapture.clean_stale(config.record_dir, prefix)
        self._record = RotatingCapture(
            config.record_dir,
            self.stream_id,
            config.record_max_bytes,
            config.record_max_files,
            keep=config.record_keep,
            text=config.record_text,
            raw=config.record_raw,
            min_free_bytes=config.record_min_free_bytes,
            config=config.to_dict(),
            prefix=prefix,
            header_event="serial_record_header",
            header_version=1,
            header_fields={"port": self.port, "device": dict(self.device)},
            textlog=SerialTextLog(config.newline),
            text_header=format_serial_header,
            label=f"串口 {self.port}",
        )
        self._notice_at, self._notice_bytes = self.clock(), 0

    def _store(self, event: dict) -> bool:
        record = self._record
        if record and record.active:
            try:
                record.write(event)
                return True
            except OSError as exc:
                self._record_failed(exc)
            except Exception as exc:
                self._record_failed(OSError(f"后端日志处理错误：{type(exc).__name__}: {exc}"))
        return False

    def _record_failed(self, exc: OSError) -> None:
        self._record_error = str(exc)
        record = self._record
        if record:
            record.error = self._record_error
            try:
                record.close(flush=False)
            except OSError as close_error:
                self._record_error += f"；{close_error}"
            finally:
                record.active = False
        self._warning("record_failed", f"串口 {self.port} 日志记录已停止：{self._record_error}")
        self._record_notice(force=True)

    def _record_notice(self, force: bool = False, closing: bool = False) -> None:
        record = self._record
        if not record or self._notifying:
            return
        now = self.clock()
        periodic = now >= self._notice_at + NOTICE_INTERVAL and record.bytes != self._notice_bytes
        if not (force or record.changed or (record.active and periodic)):
            return
        self._notifying = True
        try:
            event = {"event": "serial_record", **self.snapshot()}
            if closing:
                event["recording"] = False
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
                event.update(self.snapshot(), recording=False)
            self.emit(event)
            record.changed = False
            self._notice_at, self._notice_bytes = now, record.bytes
        finally:
            self._notifying = False

    def _close_record(self) -> None:
        record = self._record
        if record:
            self._record_notice(force=True, closing=True)
            if any(path.name.endswith(".part") == record.keep for path in record.files):
                self._set_keep(record.keep, at_close=True)

    def _set_keep(self, keep: bool, *, at_close: bool = False) -> None:
        try:
            self._record.set_keep(keep)
            self._record_error = self._record.error
        except RenameError as exc:
            self._record_error = str(exc)
            self._rename_warning(exc, at_close)
        except OSError as exc:
            self._record_failed(exc)
            self._rename_warning(exc, at_close)
        self._record_notice(force=True)

    def _rename_warning(self, exc: OSError, at_close: bool) -> None:
        files = "\n".join(str(path) for path in self._record.files)
        when = "关闭时" if at_close else ""
        self._warning(
            "record_rename_failed",
            f"串口 {self.port} 日志{when}改名失败，原文件未删除。请释放文件占用后再次切换保存。\n原因：{exc}\n文件位置：\n{files}",
        )

    def record_keep(self, keep: bool) -> dict:
        with self._lock:
            if not self._record or not self._record.files:
                raise ToolError("本次打开没有记录文件，请设置 record_dir 后重新打开")
            if any(not path.exists() for path in self._record.files):
                raise ToolError("本次打开的记录文件已被清理")
            self._set_keep(keep)
            return self.snapshot()

    def cleanup_record(self) -> None:
        """Remove files not kept; called when the same port opens again and at worker exit."""
        record, self._record = self._record, None
        if not record:
            return
        try:
            record.cleanup()
        except OSError as exc:
            files = "\n".join(str(path) for path in record.files)
            self.emit(
                {
                    "event": "serial_warning",
                    "port": self.port,
                    "stream_id": self.stream_id,
                    "code": "record_cleanup_failed",
                    "message": f"上次串口记录暂无法清理，原文件保留。\n原因：{exc}\n文件位置：\n{files}",
                }
            )
        finally:
            record.release()

    # --- open, read, reopen, close ----------------------------------------------------------------

    def open(self) -> dict:
        """Open the port (``ToolError`` with the codes of docs/serial-api.md on failure) and start reading."""
        port = self._opener(self.port, self.config)
        try:
            self._start_record()
        except OSError as exc:
            port.close()
            raise ToolError(f"无法创建串口日志（{self.config.record_dir}）：{exc}") from exc
        with self._lock:
            self._port = port
            self.opened_at = timestamp()
            self.generation = 1
            self._set_state("open", "user")
            if self._record and self._record.error:  # Too little disk space: the port stays open.
                self._record_failed(OSError(self._record.error))
            snapshot = self.snapshot()
        self._thread = threading.Thread(target=self._run, name=f"serial-{self.port}", daemon=True)
        self._thread.start()
        return snapshot

    def _run(self) -> None:
        while not self._stop.is_set():
            port = self._port
            if port is None:
                if self._stop.wait(1.0):
                    break
                self._try_reopen()
                with self._lock:
                    self._idle()
                continue
            try:
                data = port.read(READ_SIZE)
            except Exception as exc:  # pyserial raises SerialException, OSError or TypeError on a lost port.
                if self._stop.is_set():
                    break
                self._lost(exc, port)
                continue
            with self._lock:
                if data and port is self._port:
                    self._received(data)
                self._idle()

    def _received(self, data: bytes) -> None:
        self.sequence += 1
        self.rx_bytes += len(data)
        text = self._decoder.decode(data)
        event = {
            "event": "serial_data",
            "port": self.port,
            "stream_id": self.stream_id,
            "generation": self.generation,
            "sequence": self.sequence,
            "direction": "rx",
            "received_at": timestamp(),
            "monotonic": self.clock(),
            "data_b64": base64.b64encode(data).decode("ascii"),
            "text": text,
        }
        self._tap(event)
        self._publish(event)

    def _tap(self, event: dict) -> None:
        for tap in list(self.taps):
            try:
                tap(event)
            except Exception:
                log.exception("serial tap failed")

    def _flush_decoder(self) -> None:
        text = self._decoder.decode(b"", final=True)
        self._decoder = self._new_decoder()
        if text:
            self.sequence += 1
            event = {
                "event": "serial_data",
                "port": self.port,
                "stream_id": self.stream_id,
                "generation": self.generation,
                "sequence": self.sequence,
                "direction": "rx",
                "received_at": timestamp(),
                "monotonic": self.clock(),
                "data_b64": "",
                "text": text,
                "decoder_flush": True,
            }
            self._tap(event)
            self._publish(event)

    def _idle(self) -> None:
        record = self._record
        if record and record.active:
            try:
                record.idle(self.clock())
            except OSError as exc:
                self._record_failed(exc)
            self._record_notice()

    def _present(self) -> dict | None:
        try:
            return next((entry for entry in self._lister() if entry["port"] == self.port), None)
        except Exception:
            return None

    def _lost(self, exc: Exception, port) -> None:
        """``port`` failed: reading or writing. Only the first report of a port counts."""
        present = self._present()
        with self._lock:
            if port is not self._port or self._stop.is_set():
                return
            self._port = None
            try:
                port.close()
            except Exception:
                pass
            self._flush_decoder()
            self._reopen_error = ""
            if present is None:
                reason = "unplugged"
                error = f"端口已消失：{self.port}"
            else:
                reason = "io_error"
                error = f"端口读写出错：{exc}"
            waiting = (
                "，等待重新打开" if self.config.auto_reopen else "；未开启自动重新打开，可关闭后重新打开"
            )
            self._set_state("disconnected", reason, error + waiting)

    def _try_reopen(self) -> None:
        with self._lock:
            if self.state != "disconnected" or not self.config.auto_reopen:
                return
            config = self.config
        present = self._present()
        if present is None:
            return
        if self.device.get("kind") == "usb" and present.get("serial_number") != self.device.get(
            "serial_number"
        ):
            self._reopen_failed(
                f"{self.port} 已出现，但 USB 序列号不同（{present.get('serial_number')}），不重新打开"
            )
            return
        try:
            port = self._opener(self.port, config)
        except ToolError as exc:
            self._reopen_failed(f"重新打开失败：{exc}")
            return
        with self._lock:
            if self._stop.is_set() or self.state != "disconnected":
                port.close()
                return
            if config is not self.config:  # Settings changed while opening.
                configure(port, self.config)
            self._port = port
            self.generation += 1
            self._decoder = self._new_decoder()
            self._set_state("open", "reopened")

    def _reopen_failed(self, error: str) -> None:
        with self._lock:
            if error != self._reopen_error and self.state == "disconnected":
                self._reopen_error = error
                self._set_state("disconnected", self.reason, error)

    def close(self, reason: str = "user") -> dict:
        self._stop.set()
        port, self._port = self._port, None
        if port is not None:
            try:
                port.close()  # Ends a read in progress.
            except Exception:
                pass
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(3.0)
        with self._lock:
            if self.state != "closed":
                self._flush_decoder()
                self._set_state("closed", reason)
                self._close_record()
            return self.snapshot()

    # --- sending and settings ---------------------------------------------------------------------

    def send(self, raw: bytes) -> dict:
        if not raw or len(raw) > MAX_SEND:
            raise ToolError(f"一次发送应为 1 到 {MAX_SEND} 字节")
        with self._send_lock:
            port = self._port
            if self.state != "open" or port is None:
                raise ToolError(
                    f"{self.port} 没有打开", code=NOT_OPEN, details={"port": self.port, "state": self.state}
                )
            written = uncertain = 0
            for offset in range(0, len(raw), WRITE_CHUNK):
                chunk = raw[offset : offset + WRITE_CHUNK]
                try:
                    count = port.write(chunk)
                except Exception as exc:
                    if type(exc).__name__ == "SerialTimeoutException":
                        uncertain = len(chunk)  # Part of it may have gone out; the driver does not say.
                        break
                    self._lost(exc, port)
                    raise ToolError(
                        f"{self.port} 发送出错：{exc}", code=IO_ERROR, details={"port": self.port}
                    ) from exc
                if count is not None and count != len(chunk):
                    uncertain = len(chunk)
                    break
                written += len(chunk)
                self._sent(chunk)
            return {
                "port": self.port,
                "written": written,
                "requested": len(raw),
                "complete": written == len(raw),
                "remaining_b64": base64.b64encode(raw[written:]).decode("ascii"),
                "uncertain_bytes": uncertain,
            }

    def _sent(self, chunk: bytes) -> None:
        with self._lock:
            self.tx_bytes += len(chunk)
            text, binary = sent_text(chunk, self.config.encoding)
            event = {
                "event": "serial_data",
                "port": self.port,
                "stream_id": self.stream_id,
                "generation": self.generation,
                "direction": "tx",
                "received_at": timestamp(),
                "monotonic": self.clock(),
                "data_b64": base64.b64encode(chunk).decode("ascii"),
                "text": text,
            }
            if binary:
                event["binary"] = True
            self._store(event)  # Not shown again: the window echoes what it sent.
            self._record_notice()

    def encode(self, text: str) -> bytes:
        try:
            return text.encode(self.config.encoding)
        except UnicodeError as exc:
            raise ToolError(f"发送内容无法用 {self.config.encoding} 编码：{exc}") from exc

    def change(self, params: dict) -> dict:
        with self._lock:
            config = self.config.changed(params)
            port = self._port
            if port is not None:
                try:
                    configure(port, config)
                except Exception as exc:
                    try:
                        configure(port, self.config)
                    except Exception:
                        pass
                    field = next(iter(params), "")
                    raise ToolError(
                        f"{self.port} 不接受新的设置：{exc}",
                        code="SERIAL_CONFIG_REJECTED",
                        details={"port": self.port, "field": field},
                    ) from exc
            text_changed = config.encoding != self.config.encoding or config.newline != self.config.newline
            if text_changed:  # Unfinished lines and the decoder's tail belong to the old settings.
                self._flush_decoder()
                if self._record:
                    try:
                        self._record.flush_text()
                    except OSError as exc:
                        self._record_failed(exc)
            self.config = config
            if text_changed:
                self._decoder = self._new_decoder()
                if self._record:
                    self._record.textlog.newline = config.newline
            self._set_state(self.state, "settings", self.error)
            return self.snapshot()
