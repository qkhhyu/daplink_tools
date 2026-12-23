"""Port listing, probe matching and opening with pyserial (docs/serial-api.md#端口列表-serial_ports)."""

from __future__ import annotations

import re

from daplink_tools.core.models import ToolError

from . import CONFIG_REJECTED, DRIVER_UNAVAILABLE, IO_ERROR, PORT_BUSY, PORT_NOT_FOUND
from .config import SerialConfig

READ_TIMEOUT = 0.02  # One read waits at most this long, so data that keeps arriving gives ~50 events/s.
PYSERIAL_PARITY = {"none": "N", "even": "E", "odd": "O", "mark": "M", "space": "S"}
DEVICE_FIELDS = ("description", "kind", "vid", "pid", "serial_number", "location")


def driver_status() -> dict:
    try:
        import serial
        import serial.tools.list_ports  # noqa: F401
    except ImportError:
        return {
            "state": "missing_dependency",
            "version": None,
            "code": DRIVER_UNAVAILABLE,
            "message": "缺少 pyserial，串口不可用",
        }
    except Exception as exc:
        return {
            "state": "load_failed",
            "version": None,
            "code": DRIVER_UNAVAILABLE,
            "message": f"pyserial 加载失败：{type(exc).__name__}: {exc}",
        }
    return {"state": "available", "version": getattr(serial, "__version__", ""), "code": None, "message": ""}


def require_driver() -> None:
    status = driver_status()
    if status["state"] != "available":
        raise ToolError(status["message"], code=DRIVER_UNAVAILABLE, details={"message": status["message"]})


def natural_key(name: str) -> tuple:
    """COM3 before COM25: digit runs compare as numbers."""
    return tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part.lower()) for part in re.split(r"(\d+)", name)
    )


def port_entry(info) -> dict:
    """A pyserial ``ListPortInfo`` as a port entry, without ``probe`` and ``open``."""
    device = str(info.device)
    description = str(info.description or "")
    # Windows adds the port name to the description: "USB 串行设备 (COM25)".
    description = re.sub(r"\s*\(" + re.escape(device) + r"\)\s*$", "", description)
    if description in ("n/a", device):
        description = ""
    return {
        "port": device,
        "description": description,
        "manufacturer": info.manufacturer or None,
        "kind": "usb" if info.vid is not None else "other",
        "vid": info.vid,
        "pid": info.pid,
        "serial_number": info.serial_number or None,
        "location": info.location or None,
    }


def system_ports() -> list[dict]:
    from serial.tools import list_ports

    return [port_entry(info) for info in list_ports.comports()]


def match_probe(serial_number: str | None, probes: list[dict]) -> dict | None:
    """The discovered probe whose complete serial number is this port's USB serial number.

    DAPLink's virtual serial port and its probe are one USB device. Only whole serial numbers are
    compared, never prefixes or descriptions.
    """
    if not serial_number:
        return None
    matches = [p for p in probes if p.get("serial_number") == serial_number]
    if len(matches) != 1 or matches[0].get("instance_count", 1) != 1:
        return None
    return {"probe_type": matches[0].get("probe_type"), "probe_id": serial_number}


def device_of(entry: dict | None) -> dict:
    entry = entry or {}
    return {key: entry.get(key) for key in DEVICE_FIELDS} | {"kind": entry.get("kind") or "other"}


def _error_code(exc: Exception) -> int | None:
    """The Windows error code, which pyserial puts into its message as the repr of a WinError
    ("PermissionError(13, '拒绝访问。', None, 5)"), or else errno on POSIX."""
    found = re.search(r", None, (\d+)\)", str(exc))
    if found:
        return int(found.group(1))
    return exc.errno if isinstance(getattr(exc, "errno", None), int) else None


def _rejected_field(config: SerialConfig) -> str:
    # Windows refuses 5 data bits with 2 stop bits, and 1.5 stop bits with 6–8 data bits.
    if (config.bytesize == 5 and config.stopbits == 2) or (config.bytesize != 5 and config.stopbits == 1.5):
        return "stopbits"
    return "baudrate"


def open_error(name: str, config: SerialConfig, exc: Exception, present: bool) -> ToolError:
    """A pyserial open failure as the error codes of docs/serial-api.md#错误码."""
    text = str(exc)
    code = _error_code(exc)
    if isinstance(exc, ValueError) or "configure port" in text.lower() or code == 87:
        field = _rejected_field(config)
        label = "波特率" if field == "baudrate" else "停止位"
        return ToolError(
            f"{name} 不接受{label} {getattr(config, field)}：{text}",
            code=CONFIG_REJECTED,
            details={"port": name, "field": field},
        )
    if not present or code == 2:
        return ToolError(f"找不到串口 {name}", code=PORT_NOT_FOUND, details={"port": name})
    if code in (5, 13, 16):  # Windows ERROR_ACCESS_DENIED; POSIX EACCES, EBUSY
        return ToolError(f"{name} 被其它程序占用或拒绝访问", code=PORT_BUSY, details={"port": name})
    return ToolError(f"打开 {name} 失败：{text}", code=IO_ERROR, details={"port": name})


def open_serial(name: str, config: SerialConfig, present: bool = True):
    """Open a pyserial port (URLs such as ``loop://`` included, for tests) with ``config``."""
    import serial

    try:
        port = serial.serial_for_url(name, do_not_open=True)
        apply(port, config)
        port.timeout = READ_TIMEOUT
        port.open()
    except (serial.SerialException, OSError, ValueError) as exc:
        raise open_error(name, config, exc, present) from exc
    try:
        port.reset_input_buffer()  # Leftovers from before the open are not this session's output.
    except Exception:
        pass
    return port


def apply(port, config: SerialConfig) -> None:
    """Line settings and output lines; before opening, or live on an open port."""
    import serial

    stopbits = {1: serial.STOPBITS_ONE, 1.5: serial.STOPBITS_ONE_POINT_FIVE, 2: serial.STOPBITS_TWO}
    port.apply_settings(
        {
            "baudrate": config.baudrate,
            "bytesize": config.bytesize,
            "parity": PYSERIAL_PARITY[config.parity],
            "stopbits": stopbits[config.stopbits],
            "xonxoff": config.flow_control == "xonxoff",
            "rtscts": config.flow_control == "rtscts",
            "write_timeout": config.write_timeout_ms / 1000,
        }
    )
    port.dtr = config.dtr
    if config.flow_control != "rtscts":
        port.rts = config.rts
