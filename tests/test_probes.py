import pytest

from daplink_tools.core.models import ConnectionConfig, ToolError
from daplink_tools.core.probes import descriptor, descriptors, identity, pick, probe_key


def test_connections_without_a_probe_type_are_the_original_cmsis_dap():
    assert identity({"probe_id": "A"}) == ("pyocd", "cmsisdap")
    assert identity({"probe_id": "A", "backend": None, "probe_type": None}) == ("pyocd", "cmsisdap")
    config = ConnectionConfig.from_dict({"probe_id": "A", "target": "nrf54l"})
    assert (config.backend, config.probe_type, config.probe_id) == ("pyocd", "cmsisdap", "A")
    # Appended fields keep positional construction and the old dictionary keys meaningful.
    assert ConnectionConfig("A", "nrf54l", 1_000_000).probe_type == "cmsisdap"
    assert ConnectionConfig.from_dict(ConnectionConfig("A").to_dict()) == ConnectionConfig("A")


def test_a_jlink_connection_keeps_its_type_and_complete_serial_number():
    config = ConnectionConfig.from_dict({"probe_id": "12:34", "probe_type": "jlink", "frequency": 4_000_000})
    assert (config.backend, config.probe_type, config.probe_id) == ("pyocd", "jlink", "12:34")
    assert config.to_dict()["probe_type"] == "jlink"


@pytest.mark.parametrize(
    "fields, code",
    [
        ({"backend": "probe-rs"}, "BACKEND_UNSUPPORTED"),
        ({"probe_type": "stlink"}, "PROBE_TYPE_UNSUPPORTED"),
        ({"probe_type": ""}, "PROBE_TYPE_UNSUPPORTED"),
        ({"probe_type": "JLINK"}, "PROBE_TYPE_UNSUPPORTED"),  # No case folding.
        ({"probe_type": ["jlink"]}, "PROBE_TYPE_UNSUPPORTED"),
    ],
)
def test_an_unsupported_backend_or_type_is_refused_not_replaced_by_the_default(fields, code):
    with pytest.raises(ToolError) as error:
        ConnectionConfig.from_dict({"probe_id": "A", **fields})
    assert error.value.code == code
    assert error.value.details["probe_id"] == "A"


def test_the_same_serial_on_two_drivers_is_two_probes_and_keys_keep_colons():
    cmsis = descriptor("cmsisdap", "1:2", "CMSIS-DAP")
    jlink = descriptor("jlink", "1:2", "J-Link")
    assert cmsis["id"] != jlink["id"] == probe_key("jlink", "1:2") == "jlink:1:2"
    assert jlink["serial_number"] == "1:2" and jlink["connectable"] is True
    assert jlink["transport_capabilities"] is None  # Unknown before connecting, not "none".


def test_equal_serial_numbers_of_one_driver_merge_into_one_entry_that_cannot_connect():
    found = descriptors(
        "cmsisdap", [("A", "DAPLink", "ARM"), ("A", "DAPLink", "ARM"), ("B", "DAPLink", "ARM")]
    )
    assert [item["serial_number"] for item in found] == ["A", "B"]
    twins = found[0]
    assert twins["connectable"] is False and twins["unavailable_code"] == "PROBE_ID_AMBIGUOUS"
    assert twins["instance_count"] == 2 and "2 台" in twins["message"]
    assert found[1]["connectable"] is True and "instance_count" not in found[1]


def test_pick_finds_exactly_one_or_explains():
    assert pick(["probe"], "jlink", "1") == "probe"
    with pytest.raises(ToolError) as missing:
        pick([], "jlink", "1")
    assert missing.value.code == "PROBE_NOT_FOUND" and "J-Link" in str(missing.value)
    with pytest.raises(ToolError) as twins:
        pick(["a", "b"], "cmsisdap", "1")
    assert twins.value.code == "PROBE_ID_AMBIGUOUS"
