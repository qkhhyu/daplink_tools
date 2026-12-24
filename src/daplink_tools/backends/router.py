"""The worker's backend: the probe backend (pyOCD, or the simulated one) and OpenOCD, one of them active.

``connect`` picks the backend the request names (docs/debug-api.md#身份与发现): ``backend:"openocd"`` goes
to OpenOCD, anything else to the probe backend, which refuses what it does not handle. Before one of them
opens the probe the other lets go of it. Every other call goes to the backend of the last connection.

Discovery still comes from the probe backend's drivers. The router adds OpenOCD's driver entry, says which
backends can use each probe (``backends``), and marks the probe OpenOCD holds open (``held_by``); a probe
held that way is listed even when the probe driver cannot see it, as Windows lets one process at a time
open a CMSIS-DAP v2 probe. No Qt imports.
"""

from __future__ import annotations

from daplink_tools.core.models import ConnectionConfig, OperationContext
from daplink_tools.core.probes import BUSY, descriptor, probe_key
from daplink_tools.core.recovery import recovery_target

OPENOCD = "openocd"


class BackendRouter:
    def __init__(self, primary, openocd):
        self.primary = primary
        self.openocd = openocd
        self.openocd.probe_discovery = primary.discover
        self.active = primary
        self._descriptions: dict[str, str] = {}  # Probe key → description, from the last discovery

    # Everything the service, RTT, the watch and the diagnostics call goes to the active backend.
    def __getattr__(self, name: str):
        if name in {"primary", "openocd", "active"}:  # Not set yet: never recurse.
            raise AttributeError(name)
        return getattr(self.active, name)

    @property
    def connected(self) -> bool:
        return bool(self.active.connected)

    @property
    def config(self) -> ConnectionConfig | None:
        return self.active.config

    @property
    def uart(self):
        return getattr(self.primary, "uart", None)  # The simulated probe's UART stays with the probe.

    @property
    def gdb_server(self):
        create = getattr(self.active, "gdb_server", None)
        if create is None:
            raise AttributeError("gdb_server")
        return create

    def is_transport_error(self, error: Exception) -> bool:
        return bool(self.active.is_transport_error(error))

    def targets(self) -> list[str]:
        return self.primary.targets()

    # --- discovery ----------------------------------------------------------------------------------

    def discover(self, executable: str = "") -> dict:
        found = self.primary.discover()
        try:
            driver = self.openocd.discover(executable)["drivers"][0]
        except Exception as exc:  # OpenOCD's check never costs the probes of the other drivers.
            driver = {
                "backend": OPENOCD,
                "probe_type": "cmsisdap",
                "state": "load_failed",
                "code": "PROBE_DRIVER_UNAVAILABLE",
                "message": f"无法检查 OpenOCD：{exc}",
                "version": None,
                "executable": executable or "",
            }
        usable = driver.get("state") == "available"
        held = self.openocd.held_probe() if self.openocd.connected else None
        probes = []
        for item in found.get("probes", []):
            probe = dict(item)
            backends = [probe.get("backend") or "pyocd"]
            if usable and probe.get("probe_type") == "cmsisdap" and OPENOCD not in backends:
                backends.append(OPENOCD)
            probe["backends"] = backends
            if held == (probe.get("probe_type"), probe.get("serial_number")):
                probe["held_by"] = OPENOCD
                if probe.get("unavailable_code") == BUSY:  # Busy because the tool's own OpenOCD has it.
                    probe.update(connectable=True, unavailable_code=None, message="")
            probes.append(probe)
        if held and not any((p.get("probe_type"), p.get("serial_number")) == held for p in probes):
            probe_type, serial = held
            description = self._descriptions.get(probe_key(probe_type, serial), "")
            probe = descriptor(probe_type, serial, description, simulated=bool(self.openocd.simulated))
            probe.update(backends=["pyocd", OPENOCD], held_by=OPENOCD)
            probes.append(probe)
        self._descriptions.update({p["id"]: p.get("description", "") for p in probes if p.get("id")})
        return {"probes": probes, "drivers": [*found.get("drivers", []), driver]}

    # --- connection ---------------------------------------------------------------------------------

    def connect(self, config: ConnectionConfig) -> dict:
        target = self.openocd if config.backend == OPENOCD else self.primary
        other = self.primary if target is self.openocd else self.openocd
        if other.connected or other.config is not None:
            other.disconnect()  # Only one of them may hold the probe.
        self.active = target
        if target is self.openocd:
            key = probe_key(config.probe_type, config.probe_id)
            target.probe_description = self._descriptions.get(key, "")
        return target.connect(config)

    def recover(self, config: ConnectionConfig, ctx: OperationContext) -> None:
        recovery_target(config)
        self.disconnect()
        self.active = self.primary
        self.primary.recover(config, ctx)

    def disconnect(self) -> None:
        try:
            self.active.disconnect()
        finally:
            for backend in (self.primary, self.openocd):
                if backend is not self.active and backend.config is not None:
                    backend.disconnect()
