"""Discovery results and probe identity for the window, without Qt.

A worker with probe types sends the discovery of docs/probe-api.md (``probe_schema`` 2): typed probes
and the state of every driver. An older worker sends plain ``{id, description}`` entries, which are
CMSIS-DAP probes. Both become ``Probe`` records here.

A connection is identified by ``(backend, probe_type, probe_id)``. The opaque ``key`` of a probe only
tracks the selection in the list; connection settings are never derived from it or from display text.
A probe found by one backend's driver may be connected through another one it lists in ``backends``
(OpenOCD for a CMSIS-DAP, docs/debug-api.md#身份与发现); the backend is then chosen in the settings.
"""

from __future__ import annotations

from dataclasses import dataclass

from daplink_tools.core.models import ToolError
from daplink_tools.core.probes import (
    AMBIGUOUS,
    BACKENDS,
    DEFAULT_BACKEND,
    DEFAULT_PROBE_TYPE,
    PROBE_TYPES,
    probe_key,
    type_name,
)

Identity = tuple[str, str, str]  # (backend, probe_type, probe_id)
OPENOCD = "openocd"
BACKEND_NAMES = {"pyocd": "pyOCD", "openocd": "OpenOCD"}
DRIVER_STATES = {
    "missing_dependency": "未安装",
    "load_failed": "加载失败",
    "unsupported": "不支持",
}


@dataclass(frozen=True)
class Probe:
    key: str
    backend: str
    probe_type: str
    serial: str
    description: str
    vendor: str = ""
    connectable: bool = True
    code: str | None = None
    message: str = ""
    transport: tuple[str, ...] | None = None
    simulated: bool = False
    backends: tuple[str, ...] = ()  # The backends that can connect it; empty means only ``backend``.
    held_by: str = ""  # "openocd" while the worker's own OpenOCD has it open.

    @property
    def identity(self) -> Identity:
        return self.backend, self.probe_type, self.serial

    def offers(self, backend: str) -> bool:
        return backend == self.backend or backend in self.backends

    @property
    def type_name(self) -> str:
        return type_name(self.probe_type)


@dataclass(frozen=True)
class Driver:
    probe_type: str
    state: str
    message: str = ""
    backend: str = DEFAULT_BACKEND
    version: str = ""
    executable: str = ""
    simulated: bool = False

    @property
    def available(self) -> bool:
        return self.state == "available"

    @property
    def name(self) -> str:
        return BACKEND_NAMES[OPENOCD] if self.backend == OPENOCD else type_name(self.probe_type)

    def text(self) -> str:
        """For instance "J-Link 未安装：未找到 J-Link 软件库…"."""
        state = DRIVER_STATES.get(self.state, "不可用")
        return f"{self.name} {state}" + (f"：{self.message}" if self.message else "")


@dataclass(frozen=True)
class Discovery:
    typed: bool = False  # The worker knows probe types; without them only CMSIS-DAP may be requested.
    probes: tuple[Probe, ...] = ()
    drivers: tuple[Driver, ...] = ()
    targets: tuple[str, ...] = ()

    def find(self, identity: Identity | None) -> Probe | None:
        """The probe of a connection: the same type and serial number, offered to that backend."""
        exact = next((probe for probe in self.probes if probe.identity == identity), None)
        if exact is not None or identity is None:
            return exact
        backend, probe_type, serial = identity
        return next(
            (
                probe
                for probe in self.probes
                if probe.probe_type == probe_type and probe.serial == serial and probe.offers(backend)
            ),
            None,
        )

    def by_key(self, key: str | None) -> Probe | None:
        return next((probe for probe in self.probes if probe.key == key), None)

    def driver(self, probe_type: str) -> Driver | None:
        """The probe driver of a type (OpenOCD's entry is not one: see ``openocd``)."""
        return next(
            (
                driver
                for driver in self.drivers
                if driver.probe_type == probe_type and driver.backend != OPENOCD
            ),
            None,
        )

    @property
    def openocd(self) -> Driver | None:
        """OpenOCD's entry: whether the program was found and which version; None from an older worker."""
        return next((driver for driver in self.drivers if driver.backend == OPENOCD), None)

    def problems(self) -> list[Driver]:
        """Probe drivers that do not work. OpenOCD's state is shown where the backend is chosen."""
        return [driver for driver in self.drivers if not driver.available and driver.backend != OPENOCD]

    def supports(self, identity: Identity) -> bool:
        backend, probe_type, _ = identity
        if backend == OPENOCD:
            return self.openocd is not None and probe_type == "cmsisdap"
        return backend in BACKENDS and probe_type in PROBE_TYPES and (self.typed or probe_type == "cmsisdap")

    def summary(self) -> str:
        """ "2 个探针（CMSIS-DAP 1、J-Link 1）", counted by type in the order they were found."""
        counts: dict[str, int] = {}
        for probe in self.probes:
            counts[probe.type_name] = counts.get(probe.type_name, 0) + 1
        parts = "、".join(f"{name} {count}" for name, count in counts.items())
        return f"{len(self.probes)} 个探针" + (f"（{parts}）" if self.typed and parts else "")


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _typed_probe(item) -> Probe | None:
    if not isinstance(item, dict):
        return None
    backend, probe_type, serial = item.get("backend"), item.get("probe_type"), item.get("serial_number")
    if not all(isinstance(value, str) and value for value in (backend, probe_type, serial)):
        return None  # Without a complete identity the probe could not be connected or remembered.
    key = (
        item.get("id")
        if isinstance(item.get("id"), str) and item.get("id")
        else probe_key(probe_type, serial)
    )
    connectable = item.get("connectable") is not False
    code = item.get("unavailable_code") if isinstance(item.get("unavailable_code"), str) else None
    message = _text(item.get("message"))
    if backend not in BACKENDS or probe_type not in PROBE_TYPES:
        connectable, message = False, message or f"本版本不支持 {type_name(probe_type)} 探针"
    transport = item.get("transport_capabilities")
    backends = item.get("backends")
    held_by = item.get("held_by")
    return Probe(
        key,
        backend,
        probe_type,
        serial,
        _text(item.get("description")) or type_name(probe_type),
        _text(item.get("vendor")),
        connectable,
        code if not connectable else None,
        message,
        tuple(value for value in transport if isinstance(value, str))
        if isinstance(transport, list)
        else None,
        item.get("simulated") is True,
        tuple(value for value in backends if value in BACKENDS) if isinstance(backends, list) else (),
        held_by if isinstance(held_by, str) else "",
    )


def _driver(item) -> Driver | None:
    if not isinstance(item, dict) or not isinstance(item.get("probe_type"), str):
        return None
    if not isinstance(item.get("state"), str):
        return None
    backend = item.get("backend")
    return Driver(
        item["probe_type"],
        item["state"],
        _text(item.get("message")),
        backend if isinstance(backend, str) and backend else DEFAULT_BACKEND,
        _text(item.get("version")),
        _text(item.get("executable")),
        item.get("simulated") is True,
    )


def parse_discovery(data) -> Discovery:
    """Typed (``probe_schema`` 2 or later, fields only ever added) or the older CMSIS-DAP list."""
    data = data if isinstance(data, dict) else {}
    targets = tuple(item for item in data.get("targets") or () if isinstance(item, str))
    entries = data.get("probes") if isinstance(data.get("probes"), list) else []
    schema = data.get("probe_schema")
    if isinstance(schema, int) and not isinstance(schema, bool) and schema >= 2:
        probes = [probe for probe in map(_typed_probe, entries) if probe is not None]
        drivers = [driver for driver in map(_driver, data.get("drivers") or ()) if driver is not None]
        keys: set[str] = set()  # A worker bug must not make two entries share one selection key.
        unique = [probe for probe in probes if not (probe.key in keys or keys.add(probe.key))]
        return Discovery(True, tuple(unique), tuple(drivers), targets)
    probes = []
    for item in entries:
        serial = item.get("id") if isinstance(item, dict) else None
        if isinstance(serial, str) and serial and all(probe.serial != serial for probe in probes):
            description = _text(item.get("description")) or "CMSIS-DAP"
            probes.append(
                Probe(probe_key("cmsisdap", serial), DEFAULT_BACKEND, "cmsisdap", serial, description)
            )
    return Discovery(False, tuple(probes), (), targets)


def identity_of(data) -> Identity | None:
    """The probe a saved connection names; absent backend and type mean the original CMSIS-DAP.

    Values this version does not support are kept as they are, so the window can say so instead of
    picking another probe.
    """
    data = data if isinstance(data, dict) else {}
    serial = data.get("probe_id")
    if not isinstance(serial, str) or not serial:
        return None
    backend = data.get("backend", DEFAULT_BACKEND)
    probe_type = data.get("probe_type", DEFAULT_PROBE_TYPE)
    return (
        backend if isinstance(backend, str) and backend else DEFAULT_BACKEND,
        probe_type if isinstance(probe_type, str) and probe_type else DEFAULT_PROBE_TYPE,
        serial,
    )


def identity_text(identity: Identity) -> str:
    backend, probe_type, serial = identity
    prefix = "" if backend == DEFAULT_BACKEND else f"{BACKEND_NAMES.get(backend, backend)} · "
    return f"{prefix}{type_name(probe_type)} {serial}"


def unavailable_reason(identity: Identity, discovery: Discovery) -> str:
    """Why a probe that discovery did not offer cannot be used, for the connection bar."""
    backend, probe_type, _ = identity
    if backend not in BACKENDS:
        return f"本版本不支持 {backend} 后端。"
    if probe_type not in PROBE_TYPES:
        return f"本版本不支持 {type_name(probe_type)} 探针。"
    if backend == OPENOCD:
        if probe_type != "cmsisdap":
            return f"OpenOCD 后端只支持 CMSIS-DAP 探针，不能连接 {type_name(probe_type)}；请改用 pyOCD 后端。"
        openocd = discovery.openocd
        if openocd is None:
            return "当前后端不提供 OpenOCD。请更新或重启后端。"
        if not openocd.available:
            return openocd.text()
        return ""
    if not discovery.typed and probe_type != "cmsisdap":
        return f"当前后端只支持 CMSIS-DAP，不能连接 {type_name(probe_type)}。请更新或重启后端。"
    driver = discovery.driver(probe_type)
    if driver is not None and not driver.available:
        return driver.text()
    return ""


def refusal(probe: Probe) -> str:
    """Why discovery offers the probe but will not connect it, in one sentence for the operator."""
    reason = probe.message or ("同一驱动下有多台探针序列号相同。" if probe.code == AMBIGUOUS else "")
    return f"{probe.type_name} 探针 {probe.serial} 当前不能连接。{reason}".rstrip()


def connect_request(probe: Probe, settings: dict, discovery: Discovery) -> dict:
    """Connection parameters for the selected probe, built from its fields, never from its key.

    A worker without probe types gets the older request without them; it would ignore the fields and
    open a CMSIS-DAP that happens to have the same serial number, so other types are refused here.
    """
    if not probe.connectable:
        raise ToolError(refusal(probe))
    backend = settings.get("backend") if isinstance(settings.get("backend"), str) else probe.backend
    identity = (backend or probe.backend, probe.probe_type, probe.serial)
    reason = unavailable_reason(identity, discovery)
    if not discovery.supports(identity) or (backend == OPENOCD and reason) or not probe.offers(identity[0]):
        raise ToolError(
            reason or f"不能通过 {BACKEND_NAMES.get(identity[0], identity[0])} 连接 {probe.type_name} 探针。"
        )
    request = {**settings, "probe_id": probe.serial}
    if identity[0] != OPENOCD:
        request.pop(OPENOCD, None)
    if discovery.typed:
        request.update(backend=identity[0], probe_type=probe.probe_type)
    else:
        request.pop("backend", None)
        request.pop("probe_type", None)
    return request
