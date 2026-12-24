"""Probe drivers of the pyOCD backend: driver state, enumeration and exact identity resolution.

Each driver is asked on its own, so one that is missing or fails never hides the probes of another.
Nothing here opens a probe, connects a target, resets, or recovers. Only the worker thread calls this.
"""

from __future__ import annotations

from typing import Protocol

from daplink_tools.core.models import ToolError
from daplink_tools.core.probes import (
    DRIVER_UNAVAILABLE,
    TYPE_UNSUPPORTED,
    descriptors,
    details,
    driver_error,
    driver_status,
    pick,
    type_name,
)


class Driver(Protocol):
    probe_type: str

    def status(self) -> dict: ...
    def probes(self) -> list: ...  # pyOCD DebugProbe objects, not opened


def _text(probe, name: str) -> str:
    try:
        return str(getattr(probe, name) or "")
    except Exception:  # Some probes read these from USB descriptors; never fail discovery for a label.
        return ""


class PyOcdDriver:
    """A pyOCD probe plugin, such as ``cmsisdap``; pyOCD registers plugins when it is imported."""

    def __init__(self, probe_type: str, plugin: str | None = None):
        self.probe_type = probe_type
        self.plugin = plugin or probe_type

    def _probe_class(self):
        from pyocd.probe.aggregator import PROBE_CLASSES

        return PROBE_CLASSES.get(self.plugin)

    def status(self) -> dict:
        if self._probe_class() is not None:
            return driver_status(self.probe_type)
        return self._missing()

    def _missing(self) -> dict:
        return driver_status(
            self.probe_type, "load_failed", f"pyOCD 没有加载 {type_name(self.probe_type)} 驱动"
        )

    def probes(self) -> list:
        # The class itself, not DebugProbeAggregator: the aggregator also matches IDs by substring.
        return list(self._probe_class().get_all_connected_probes())


class JLinkDriver(PyOcdDriver):
    """pyOCD registers J-Link only when the SEGGER library loads; tell the operator why it did not."""

    def __init__(self):
        super().__init__("jlink")

    def _missing(self) -> dict:
        try:
            import pylink
        except ImportError as exc:
            return driver_status(
                "jlink", "missing_dependency", f"缺少 J-Link 的 Python 接口 pylink-square：{exc}"
            )
        try:
            pylink.JLink()  # Loads the library only; raises TypeError when it cannot be found.
        except TypeError:
            return driver_status(
                "jlink",
                "missing_dependency",
                "未找到 J-Link 软件库。请安装 SEGGER J-Link Software and Documentation Pack"
                "（https://www.segger.com/downloads/jlink/），然后重启后端。",
            )
        except Exception as exc:
            return driver_status("jlink", "load_failed", f"J-Link 软件库无法加载：{exc}")
        return driver_status("jlink", "load_failed", "J-Link 软件库在后端启动后才可用，请重启后端。")


class ProbeRegistry:
    def __init__(self, drivers: list[Driver]):
        self.drivers = {driver.probe_type: driver for driver in drivers}

    @classmethod
    def default(cls) -> ProbeRegistry:
        return cls([PyOcdDriver("cmsisdap"), JLinkDriver()])

    def _status(self, driver: Driver) -> dict:
        try:
            return driver.status()
        except Exception as exc:
            return driver_status(
                driver.probe_type, "load_failed", f"{type_name(driver.probe_type)} 驱动检查失败：{exc}"
            )

    def discover(self) -> dict:
        """Every driver's state, even with no probes, and the probes of the drivers that work."""
        drivers, probes = [], []
        for probe_type, driver in self.drivers.items():
            status = self._status(driver)
            if status["state"] == "available":
                try:
                    found = driver.probes()
                except Exception as exc:
                    status = driver_status(
                        probe_type, "load_failed", f"查找 {type_name(probe_type)} 探针失败：{exc}"
                    )
                else:
                    probes += descriptors(
                        probe_type,
                        (
                            (
                                _text(probe, "unique_id"),
                                _text(probe, "description"),
                                _text(probe, "vendor_name"),
                            )
                            for probe in found
                        ),
                    )
            drivers.append(status)
        return {"probes": probes, "drivers": drivers}

    def resolve(self, probe_type: str, probe_id: str):
        """The one probe of this type with this complete serial number, found again right now."""
        driver = self.drivers.get(probe_type)
        if driver is None:
            raise ToolError(
                f"不支持的探针类型：{probe_type}",
                code=TYPE_UNSUPPORTED,
                details=details(probe_type, probe_id),
            )
        status = self._status(driver)
        if status["state"] != "available":
            raise driver_error(status, probe_id)
        try:
            found = driver.probes()
        except Exception as exc:
            raise ToolError(
                f"查找 {type_name(probe_type)} 探针失败：{exc}",
                code=DRIVER_UNAVAILABLE,
                details=details(probe_type, probe_id, driver_state="load_failed"),
            ) from exc
        return pick([probe for probe in found if _text(probe, "unique_id") == probe_id], probe_type, probe_id)
