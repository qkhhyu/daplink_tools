from types import SimpleNamespace

import pytest

from daplink_tools.backends.probe_registry import JLinkDriver, ProbeRegistry, PyOcdDriver
from daplink_tools.core.models import ToolError
from daplink_tools.core.probes import driver_status


def probe(unique_id, description="Probe", vendor="Vendor"):
    return SimpleNamespace(unique_id=unique_id, description=description, vendor_name=vendor)


class FakeDriver:
    def __init__(self, probe_type, probes=(), *, state="available", failure=None):
        self.probe_type, self.found, self.state, self.failure = probe_type, list(probes), state, failure

    def status(self):
        return driver_status(self.probe_type, self.state, "" if self.state == "available" else "SDK missing")

    def probes(self):
        if self.failure:
            raise self.failure
        return list(self.found)


def test_one_failing_driver_does_not_hide_the_probes_of_another():
    registry = ProbeRegistry(
        [
            FakeDriver("cmsisdap", [probe("A", "DAPLink", "ARM")]),
            FakeDriver("jlink", failure=OSError("USB stack")),
        ]
    )
    found = registry.discover()
    assert [item["id"] for item in found["probes"]] == ["cmsisdap:A"]
    assert found["probes"][0]["vendor"] == "ARM" and found["probes"][0]["simulated"] is False
    states = {item["probe_type"]: item for item in found["drivers"]}
    assert states["cmsisdap"]["state"] == "available" and states["cmsisdap"]["code"] is None
    assert states["jlink"]["state"] == "load_failed" and "USB stack" in states["jlink"]["message"]
    assert states["jlink"]["code"] == "PROBE_DRIVER_UNAVAILABLE"


def test_a_missing_sdk_is_reported_even_without_probes_and_refuses_connections():
    registry = ProbeRegistry([FakeDriver("cmsisdap"), FakeDriver("jlink", state="missing_dependency")])
    found = registry.discover()
    assert found["probes"] == []
    assert [item["state"] for item in found["drivers"]] == ["available", "missing_dependency"]
    with pytest.raises(ToolError) as error:
        registry.resolve("jlink", "123")
    assert error.value.code == "PROBE_DRIVER_UNAVAILABLE"
    assert error.value.details == {
        "backend": "pyocd",
        "probe_type": "jlink",
        "probe_id": "123",
        "driver_state": "missing_dependency",
    }


def test_resolve_matches_the_type_and_the_whole_serial_number_only():
    cmsis, jlink = probe("123"), probe("123")
    registry = ProbeRegistry([FakeDriver("cmsisdap", [cmsis, probe("1234")]), FakeDriver("jlink", [jlink])])
    assert registry.resolve("jlink", "123") is jlink
    assert registry.resolve("cmsisdap", "123") is cmsis
    for wrong in ("12", "1234 ", "0123"):
        with pytest.raises(ToolError) as error:
            registry.resolve("jlink", wrong)
        assert error.value.code == "PROBE_NOT_FOUND"
    with pytest.raises(ToolError) as error:
        registry.resolve("stlink", "123")
    assert error.value.code == "PROBE_TYPE_UNSUPPORTED"


def test_duplicates_are_listed_once_and_never_connected():
    registry = ProbeRegistry([FakeDriver("cmsisdap", [probe("A"), probe("A")])])
    (entry,) = registry.discover()["probes"]
    assert entry["connectable"] is False and entry["unavailable_code"] == "PROBE_ID_AMBIGUOUS"
    with pytest.raises(ToolError) as error:
        registry.resolve("cmsisdap", "A")  # Checked again when connecting, not trusted from discovery.
    assert error.value.code == "PROBE_ID_AMBIGUOUS"


def test_a_driver_whose_check_raises_is_reported_not_fatal():
    class Broken(FakeDriver):
        def status(self):
            raise RuntimeError("plugin import failed")

    found = ProbeRegistry([Broken("jlink"), FakeDriver("cmsisdap", [probe("A")])]).discover()
    assert (
        found["drivers"][0]["state"] == "load_failed"
        and "plugin import failed" in found["drivers"][0]["message"]
    )
    assert [item["id"] for item in found["probes"]] == ["cmsisdap:A"]


def test_pyocd_drivers_ask_the_plugin_class_not_the_substring_matching_aggregator(monkeypatch):
    from pyocd.probe import aggregator

    class Plugin:
        @staticmethod
        def get_all_connected_probes(unique_id=None, is_explicit=False):
            assert unique_id is None
            return [probe("ABCD")]

    monkeypatch.setitem(aggregator.PROBE_CLASSES, "cmsisdap", Plugin)
    monkeypatch.setattr(
        aggregator.DebugProbeAggregator, "get_all_connected_probes", lambda *args: pytest.fail("aggregator")
    )
    driver = PyOcdDriver("cmsisdap")
    assert driver.status()["state"] == "available"
    assert [item.unique_id for item in driver.probes()] == ["ABCD"]


@pytest.mark.parametrize(
    "library, state, text",
    [
        (TypeError("Expected to be given a valid DLL."), "missing_dependency", "未找到 J-Link 软件库"),
        (OSError("bad image format"), "load_failed", "bad image format"),
        (None, "load_failed", "重启后端"),
    ],
    ids=["no-library", "broken-library", "installed-later"],
)
def test_jlink_driver_explains_why_it_is_unavailable(monkeypatch, library, state, text):
    import pylink
    from pyocd.probe import aggregator

    def jlink():
        if library is not None:
            raise library
        return SimpleNamespace()

    monkeypatch.delitem(aggregator.PROBE_CLASSES, "jlink", raising=False)
    monkeypatch.setattr(pylink, "JLink", jlink)  # The real library is never loaded here.
    status = JLinkDriver().status()
    assert status["state"] == state and text in status["message"]
    assert status["code"] == "PROBE_DRIVER_UNAVAILABLE"
