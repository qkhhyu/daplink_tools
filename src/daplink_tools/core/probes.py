"""Probe identity and discovery records, shared by the worker, the command line and the window.

A probe is identified by ``(backend, probe_type, probe_id)``: the backend that runs the operations, the
driver that backend uses for the probe, and the complete serial number that driver reports. Different
drivers may report the same serial number; those are different probes. Discovery also gives every probe
an opaque ``id`` for the window to keep a selection; it is compared whole and never parsed back.

No Qt, USB or pyOCD imports. Fields and codes are described in docs/probe-api.md.
"""

from __future__ import annotations

from collections.abc import Iterable

from .errors import ToolError

PROBE_SCHEMA = 2  # Discovery format with drivers and typed probes; absent means CMSIS-DAP only.
DEFAULT_BACKEND = "pyocd"
DEFAULT_PROBE_TYPE = "cmsisdap"  # Connections saved before probe types existed were CMSIS-DAP.
BACKENDS = ("pyocd", "openocd")  # openocd: docs/debug-api.md
PROBE_TYPES = ("cmsisdap", "jlink")
TYPE_NAMES = {"cmsisdap": "CMSIS-DAP", "jlink": "J-Link"}
DRIVER_STATES = ("available", "missing_dependency", "load_failed", "unsupported")

DRIVER_UNAVAILABLE = "PROBE_DRIVER_UNAVAILABLE"
NOT_FOUND = "PROBE_NOT_FOUND"
AMBIGUOUS = "PROBE_ID_AMBIGUOUS"
BUSY = "PROBE_BUSY"
TYPE_UNSUPPORTED = "PROBE_TYPE_UNSUPPORTED"
BACKEND_UNSUPPORTED = "BACKEND_UNSUPPORTED"
TARGET_CONNECT_FAILED = "TARGET_CONNECT_FAILED"


def type_name(probe_type: str) -> str:
    return TYPE_NAMES.get(probe_type, str(probe_type))


def probe_key(probe_type: str, serial: str) -> str:
    """The opaque key discovery gives a probe; the serial number stays whole, colons included."""
    return f"{probe_type}:{serial}"


def details(probe_type: str, probe_id: str, backend: str = DEFAULT_BACKEND, **extra) -> dict:
    return {"backend": backend, "probe_type": probe_type, "probe_id": probe_id, **extra}


def identity(data: dict) -> tuple[str, str]:
    """Backend and probe type of a connection request.

    An absent field keeps the original meaning (pyOCD and CMSIS-DAP). A value that is present but not
    supported is refused, never replaced by the default driver.
    """
    backend = data.get("backend")
    probe_type = data.get("probe_type")
    backend = DEFAULT_BACKEND if backend is None else backend
    probe_type = DEFAULT_PROBE_TYPE if probe_type is None else probe_type
    info = details(probe_type, data.get("probe_id", ""), backend)
    if not isinstance(backend, str) or backend not in BACKENDS:
        raise ToolError(f"不支持的后端：{backend}", code=BACKEND_UNSUPPORTED, details=info)
    if not isinstance(probe_type, str) or probe_type not in PROBE_TYPES:
        raise ToolError(f"不支持的探针类型：{probe_type}", code=TYPE_UNSUPPORTED, details=info)
    return backend, probe_type


def require_backend(config, backend: str = DEFAULT_BACKEND) -> None:
    """A backend serves only connections that name it; the worker's router sends each one its own."""
    if config.backend != backend:
        raise ToolError(
            f"不支持的后端：{config.backend}",
            code=BACKEND_UNSUPPORTED,
            details=details(config.probe_type, config.probe_id, config.backend),
        )


def descriptor(
    probe_type: str,
    serial: str,
    description: str = "",
    vendor: str = "",
    *,
    transport: Iterable[str] | None = None,
    simulated: bool = False,
    instances: int = 1,
) -> dict:
    """One discovered probe. ``transport=None`` means not known before connecting, not "none"."""
    data = {
        "id": probe_key(probe_type, serial),
        "backend": DEFAULT_BACKEND,
        "probe_type": probe_type,
        "serial_number": serial,
        "description": description or type_name(probe_type),
        "vendor": vendor,
        "connectable": True,
        "unavailable_code": None,
        "message": "",
        "transport_capabilities": None if transport is None else list(transport),
        "simulated": simulated,
    }
    if instances > 1:
        data.update(
            connectable=False,
            unavailable_code=AMBIGUOUS,
            message=f"发现 {instances} 台完整序列号都是 {serial} 的 {type_name(probe_type)} 探针，"
            "无法确定是哪一台。请只保留一台再刷新。",
            instance_count=instances,
        )
    return data


def descriptors(probe_type: str, found: Iterable[tuple[str, str, str]], **options) -> list[dict]:
    """``(serial, description, vendor)`` of one driver's probes; equal serial numbers merge into one
    entry that cannot be connected, so nothing ever picks "the first" of them."""
    merged: dict[str, list] = {}
    for serial, description, vendor in found:
        entry = merged.setdefault(serial, [description, vendor, 0])
        entry[2] += 1
    return [
        descriptor(probe_type, serial, description, vendor, instances=count, **options)
        for serial, (description, vendor, count) in merged.items()
    ]


def driver_status(probe_type: str, state: str = "available", message: str = "") -> dict:
    return {
        "backend": DEFAULT_BACKEND,
        "probe_type": probe_type,
        "state": state,
        "code": None if state == "available" else DRIVER_UNAVAILABLE,
        "message": message,
    }


def driver_error(status: dict, probe_id: str) -> ToolError:
    probe_type = status["probe_type"]
    message = status.get("message") or f"{type_name(probe_type)} 驱动不可用"
    return ToolError(
        message,
        code=DRIVER_UNAVAILABLE,
        details=details(probe_type, probe_id, driver_state=status.get("state", "unsupported")),
    )


def pick(matches: list, probe_type: str, probe_id: str):
    """The one probe with this complete serial number; none or several is an error, never a guess."""
    info = details(probe_type, probe_id)
    name = type_name(probe_type)
    if not matches:
        raise ToolError(
            f"未找到 {name} 探针 {probe_id}。请确认它已接好，刷新后重试；不会改用其它探针。",
            code=NOT_FOUND,
            details=info,
        )
    if len(matches) > 1:
        raise ToolError(
            f"发现 {len(matches)} 台完整序列号都是 {probe_id} 的 {name} 探针，无法确定连接哪一台。"
            "请只保留一台再刷新。",
            code=AMBIGUOUS,
            details=info,
        )
    return matches[0]
