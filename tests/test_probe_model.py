"""Discovery results and probe identity as the window sees them, without Qt or a worker."""

import pytest

from daplink_tools.core.models import ConnectionConfig, ToolError
from daplink_tools.ui.probe_model import (
    Discovery,
    connect_request,
    identity_of,
    identity_text,
    parse_discovery,
    refusal,
    unavailable_reason,
)

SETTINGS = {
    "backend": "pyocd",
    "probe_type": "cmsisdap",
    "probe_id": "",
    "target": "nrf54l",
    "frequency": 4_000_000,
    "connect_mode": "attach",
    "reset_type": "default",
    "pack": "",
}


def entry(probe_type: str, serial: str, **extra) -> dict:
    return {
        "id": f"{probe_type}:{serial}",
        "backend": "pyocd",
        "probe_type": probe_type,
        "serial_number": serial,
        "description": f"{probe_type} probe",
        "vendor": "Vendor",
        "connectable": True,
        "unavailable_code": None,
        "message": "",
        "transport_capabilities": ["swd", "jtag"],
        "simulated": False,
        **extra,
    }


def typed(*probes, drivers=None, targets=("nrf54l",)) -> dict:
    return {
        "probe_schema": 2,
        "backend": "pyocd",
        "probes": list(probes),
        "drivers": drivers
        if drivers is not None
        else [
            {"backend": "pyocd", "probe_type": "cmsisdap", "state": "available", "code": None, "message": ""},
            {"backend": "pyocd", "probe_type": "jlink", "state": "available", "code": None, "message": ""},
        ],
        "targets": list(targets),
    }


MISSING_JLINK = [
    {"backend": "pyocd", "probe_type": "cmsisdap", "state": "available", "code": None, "message": ""},
    {
        "backend": "pyocd",
        "probe_type": "jlink",
        "state": "missing_dependency",
        "code": "PROBE_DRIVER_UNAVAILABLE",
        "message": "未找到 J-Link 软件库。",
    },
]


def test_typed_discovery_keeps_type_serial_and_drivers_apart():
    discovery = parse_discovery(typed(entry("cmsisdap", "0240000032044e45"), entry("jlink", "801000001")))
    assert discovery.typed and discovery.targets == ("nrf54l",)
    cmsis, jlink = discovery.probes
    assert cmsis.identity == ("pyocd", "cmsisdap", "0240000032044e45") and cmsis.type_name == "CMSIS-DAP"
    assert jlink.identity == ("pyocd", "jlink", "801000001") and jlink.type_name == "J-Link"
    assert jlink.key == "jlink:801000001" and jlink.vendor == "Vendor"
    assert jlink.transport == ("swd", "jtag") and jlink.connectable and not jlink.simulated
    assert discovery.summary() == "2 个探针（CMSIS-DAP 1、J-Link 1）"
    assert discovery.problems() == [] and discovery.driver("jlink").available
    assert discovery.find(("pyocd", "jlink", "801000001")) is jlink
    assert discovery.by_key("jlink:801000001") is jlink


def test_one_serial_on_two_drivers_is_two_probes():
    discovery = parse_discovery(typed(entry("cmsisdap", "123456789"), entry("jlink", "123456789")))
    assert [probe.key for probe in discovery.probes] == ["cmsisdap:123456789", "jlink:123456789"]
    assert discovery.find(("pyocd", "jlink", "123456789")).probe_type == "jlink"
    assert discovery.find(("pyocd", "cmsisdap", "123456789")).probe_type == "cmsisdap"


def test_malformed_unknown_and_repeated_entries_never_become_connectable():
    data = typed(
        entry("cmsisdap", "A"),
        {"id": "cmsisdap:", "backend": "pyocd", "probe_type": "cmsisdap", "serial_number": ""},
        {"backend": "pyocd", "serial_number": "NO-TYPE"},
        "not a probe",
        entry("stlink", "S1"),
        {**entry("jlink", "B"), "id": "cmsisdap:A"},  # A worker bug: the key of another entry.
        {**entry("jlink", "C"), "id": None},
    )
    discovery = parse_discovery(data)
    assert [probe.key for probe in discovery.probes] == ["cmsisdap:A", "stlink:S1", "jlink:C"]
    stlink = discovery.by_key("stlink:S1")
    assert not stlink.connectable and "不支持" in stlink.message
    assert discovery.summary() == "3 个探针（CMSIS-DAP 1、stlink 1、J-Link 1）"


def test_a_probe_discovery_refuses_keeps_its_reason():
    discovery = parse_discovery(
        typed(
            entry(
                "cmsisdap",
                "DUP",
                connectable=False,
                unavailable_code="PROBE_ID_AMBIGUOUS",
                instance_count=2,
                message="发现 2 台完整序列号都是 DUP 的 CMSIS-DAP 探针。",
            )
        )
    )
    probe = discovery.probes[0]
    assert not probe.connectable and probe.code == "PROBE_ID_AMBIGUOUS"
    assert (
        refusal(probe) == "CMSIS-DAP 探针 DUP 当前不能连接。发现 2 台完整序列号都是 DUP 的 CMSIS-DAP 探针。"
    )
    with pytest.raises(ToolError, match="当前不能连接"):
        connect_request(probe, SETTINGS, discovery)
    silent = parse_discovery(
        typed(entry("cmsisdap", "DUP", connectable=False, unavailable_code="PROBE_ID_AMBIGUOUS"))
    )
    assert "序列号相同" in refusal(silent.probes[0])


def test_driver_problems_explain_a_missing_type():
    discovery = parse_discovery(typed(entry("cmsisdap", "A"), drivers=MISSING_JLINK))
    assert [driver.text() for driver in discovery.problems()] == ["J-Link 未安装：未找到 J-Link 软件库。"]
    assert (
        unavailable_reason(("pyocd", "jlink", "801000001"), discovery)
        == "J-Link 未安装：未找到 J-Link 软件库。"
    )
    assert unavailable_reason(("pyocd", "cmsisdap", "GONE"), discovery) == ""  # Only not plugged in.
    assert unavailable_reason(("probe-rs", "cmsisdap", "A"), discovery) == "本版本不支持 probe-rs 后端。"
    assert unavailable_reason(("pyocd", "stlink", "A"), discovery) == "本版本不支持 stlink 探针。"


def test_older_discovery_is_a_list_of_cmsis_dap_probes():
    discovery = parse_discovery(
        {
            "probes": [
                {"id": "0240000032044e45", "description": "DAPLink CMSIS-DAP"},
                {"id": "0240000032044e45", "description": "repeated"},
                {"id": "", "description": "no id"},
                {"description": "no id either"},
            ],
            "targets": ["nrf54l"],
        }
    )
    assert not discovery.typed and discovery.drivers == ()
    (probe,) = discovery.probes
    assert probe.identity == ("pyocd", "cmsisdap", "0240000032044e45")
    assert probe.description == "DAPLink CMSIS-DAP" and probe.key == "cmsisdap:0240000032044e45"
    assert discovery.summary() == "1 个探针"
    assert not parse_discovery({"probe_schema": True, "probes": []}).typed  # Not a schema number.
    assert parse_discovery(None) == Discovery()


def test_saved_settings_without_a_type_name_a_cmsis_dap():
    assert identity_of({"probe_id": "0240000032044e45"}) == ("pyocd", "cmsisdap", "0240000032044e45")
    assert identity_of({"probe_id": "1", "backend": None, "probe_type": ""}) == ("pyocd", "cmsisdap", "1")
    assert identity_of({"probe_id": "801000001", "probe_type": "jlink"}) == ("pyocd", "jlink", "801000001")
    # Kept as saved: the window says it cannot use them rather than picking another probe.
    assert identity_of({"probe_id": "S1", "probe_type": "stlink"}) == ("pyocd", "stlink", "S1")
    assert identity_of({"probe_id": ""}) is None and identity_of({}) is None and identity_of(None) is None
    assert identity_text(("pyocd", "jlink", "801000001")) == "J-Link 801000001"
    assert identity_text(("openocd", "cmsisdap", "A")) == "OpenOCD · CMSIS-DAP A"
    assert identity_text(("probe-rs", "cmsisdap", "A")) == "probe-rs · CMSIS-DAP A"


def test_a_typed_worker_gets_the_full_identity_from_the_probe_fields():
    discovery = parse_discovery(typed(entry("jlink", "123456789", id="opaque-key-7")))
    probe = discovery.probes[0]
    request = connect_request(probe, {**SETTINGS, "probe_id": "stale"}, discovery)
    assert (request["backend"], request["probe_type"], request["probe_id"]) == ("pyocd", "jlink", "123456789")
    assert request["target"] == "nrf54l" and request["frequency"] == 4_000_000
    config = ConnectionConfig.from_dict(request)
    assert (config.backend, config.probe_type, config.probe_id) == ("pyocd", "jlink", "123456789")


def test_an_older_worker_gets_the_older_request_and_never_a_j_link():
    legacy = parse_discovery({"probes": [{"id": "0240000032044e45", "description": "DAPLink"}]})
    request = connect_request(legacy.probes[0], SETTINGS, legacy)
    assert "backend" not in request and "probe_type" not in request
    assert request["probe_id"] == "0240000032044e45"
    # A J-Link remembered from a newer worker: the older one would open a CMSIS-DAP with that serial.
    jlink = parse_discovery(typed(entry("jlink", "801000001"))).probes[0]
    with pytest.raises(ToolError, match="当前后端只支持 CMSIS-DAP"):
        connect_request(jlink, SETTINGS, legacy)


def test_a_type_this_version_does_not_know_is_listed_but_never_requested():
    discovery = parse_discovery(typed(entry("stlink", "S1")))
    with pytest.raises(ToolError, match="本版本不支持 stlink 探针"):
        connect_request(discovery.probes[0], SETTINGS, discovery)


# --- the OpenOCD backend (docs/debug-api.md#身份与发现) -----------------------------------------------

OPENOCD_FOUND = {
    "backend": "openocd",
    "probe_type": "cmsisdap",
    "state": "available",
    "code": None,
    "message": "",
    "version": "0.12.0",
    "executable": "C:/OpenOCD/bin/openocd.exe",
}
OPENOCD_MISSING = {
    **OPENOCD_FOUND,
    "state": "missing_dependency",
    "message": "找不到 OpenOCD 程序",
    "version": None,
}


def with_openocd(driver: dict, held: bool = False) -> Discovery:
    extra = {"held_by": "openocd"} if held else {}
    return parse_discovery(
        typed(
            entry("cmsisdap", "A", backends=["pyocd", "openocd"], **extra),
            entry("jlink", "801000001", backends=["pyocd"]),
            drivers=[*typed()["drivers"], driver],
        )
    )


def test_openocd_is_offered_for_cmsis_dap_and_its_state_kept_apart_from_the_probe_drivers():
    discovery = with_openocd(OPENOCD_MISSING, held=True)
    cmsis, jlink = discovery.probes
    assert cmsis.backends == ("pyocd", "openocd") and cmsis.offers("openocd") and cmsis.held_by == "openocd"
    assert not jlink.offers("openocd") and jlink.offers("pyocd")
    assert discovery.problems() == []  # OpenOCD's state shows where the backend is chosen.
    assert discovery.openocd.text() == "OpenOCD 未安装：找不到 OpenOCD 程序"
    assert discovery.driver("cmsisdap").backend == "pyocd"
    # A connection saved with OpenOCD finds the probe that pyOCD's driver listed.
    assert discovery.find(("openocd", "cmsisdap", "A")) is cmsis
    assert discovery.find(("openocd", "jlink", "801000001")) is None


def test_an_openocd_request_names_the_backend_and_needs_the_program():
    found = with_openocd(OPENOCD_FOUND)
    cmsis, jlink = found.probes
    settings = {**SETTINGS, "backend": "openocd", "openocd": {"interface": "interface/cmsis-dap.cfg"}}
    request = connect_request(cmsis, settings, found)
    assert (request["backend"], request["probe_type"], request["probe_id"]) == ("openocd", "cmsisdap", "A")
    assert ConnectionConfig.from_dict(request).openocd == {"interface": "interface/cmsis-dap.cfg"}
    with pytest.raises(ToolError, match="OpenOCD 后端只支持 CMSIS-DAP"):
        connect_request(jlink, settings, found)
    with pytest.raises(ToolError, match="OpenOCD 未安装"):
        connect_request(with_openocd(OPENOCD_MISSING).probes[0], settings, with_openocd(OPENOCD_MISSING))
    plain = connect_request(cmsis, {**SETTINGS, "openocd": {"interface": "x.cfg"}}, found)
    assert plain["backend"] == "pyocd" and "openocd" not in plain  # pyOCD ignores it; do not send it.
    older = parse_discovery(typed(entry("cmsisdap", "A")))  # A worker without the OpenOCD backend.
    with pytest.raises(ToolError, match="当前后端不提供 OpenOCD"):
        connect_request(older.probes[0], settings, older)
