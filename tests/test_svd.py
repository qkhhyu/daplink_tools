"""SVD parsing for the register viewer (docs/fault-api.md#外设寄存器svd): the sample device, pyOCD's own
nrf54l15.svd and small built cases for the CMSIS-SVD features the viewer relies on."""

import json
from pathlib import Path

import pytest

from daplink_tools.core import svd
from daplink_tools.core.models import ToolError
from daplink_tools.core.svd import builtin_zip, enum_name, field_value, load_builtin, load_svd, parse_svd

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = json.loads((ROOT / "examples" / "fault-api.json").read_text(encoding="utf-8"))["svd"]


def device(peripherals: str) -> svd.SvdDevice:
    return parse_svd(
        f"""<?xml version="1.0" encoding="utf-8"?>
<device schemaVersion="1.3">
  <name>T</name>
  <width>32</width>
  <size>32</size>
  <access>read-write</access>
  <resetValue>0</resetValue>
  <peripherals>{peripherals}</peripherals>
</device>""".encode(),
        "built.svd",
    )


def registers(peripheral: str, name: str = "P") -> list[dict]:
    return device(peripheral).peripheral(name)["registers"]


def invalid(call) -> ToolError:
    with pytest.raises(ToolError) as caught:
        call()
    assert caught.value.code == "SVD_INVALID"
    return caught.value


# --- the sample device ------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sample():
    return load_svd(ROOT / EXAMPLE["file"])


def test_the_sample_device_matches_the_example(sample):
    assert sample.summary() == EXAMPLE["device"]
    for name, expected in EXAMPLE["peripherals"].items():
        assert sample.peripheral(name) == expected, name


def test_the_peripheral_list_resolves_derived_peripherals(sample):
    listed = {p["name"]: p for p in sample.peripherals()}
    assert list(listed) == EXAMPLE["device"]["peripherals"]
    assert listed["TIMER1"] == {
        "name": "TIMER1",
        "base": 0x40011000,
        "group": "TIMER",  # From TIMER0
        "description": "Timer or counter",
        "derived_from": "TIMER0",
    }
    assert listed["FICR"]["group"] is None and listed["FICR"]["derived_from"] is None


def test_field_values_and_enumerated_names(sample):
    part = sample.peripheral("FICR")["registers"][2]["fields"][0]
    assert enum_name(part, 0x00054B15) == "N54L15"
    assert enum_name(part, 0x1234) == "Unspecified"  # isDefault
    status = sample.peripheral("TIMER1")["registers"][5]
    assert [field_value(0x0301, field) for field in status["fields"]] == [1, 3]
    assert enum_name(status["fields"][0], 1) is None  # No enumerated values


def test_a_read_side_effect_and_write_only_registers_are_marked(sample):
    rxdata = sample.peripheral("UART0")["registers"][-1]
    assert (rxdata["path"], rxdata["read_action"], rxdata["size"]) == ("UART0.RXDATA", "clear", 8)
    tasks = sample.peripheral("TIMER1")["registers"][0]
    assert (tasks["access"], tasks["readable"]) == ("write-only", False)


# --- pyOCD's built-in SVD ---------------------------------------------------------------------------------


@pytest.mark.skipif(builtin_zip() is None, reason="pyOCD's svd_data.zip is not installed")
def test_pyocd_ships_the_nrf54l15_svd():
    nrf = load_builtin("nrf54l15.svd")
    assert (nrf.name, nrf.cpu, nrf.width, len(nrf.peripheral_names)) == (
        "nrf54l15_application",
        "CM33",
        32,
        183,
    )
    listed = {p["name"]: p for p in nrf.peripherals()}
    assert listed["GLOBAL_TIMER00_S"]["derived_from"] == "GLOBAL_TIMER00_NS"

    timer = nrf.peripheral("GLOBAL_TIMER00_S")
    assert (timer["base"], timer["group"], len(timer["registers"])) == (0x50055000, "TIMER", 65)
    by_path = {r["path"]: r for r in timer["registers"]}
    mode = by_path["GLOBAL_TIMER00_S.MODE"]
    assert (mode["address"], mode["readable"]) == (0x50055504, True)
    assert enum_name(mode["fields"][0], 0) == "Timer"
    assert by_path["GLOBAL_TIMER00_S.TASKS_START"]["readable"] is False
    assert by_path["GLOBAL_TIMER00_S.PRESCALER"]["reset"] == 4

    ficr = {r["path"]: r for r in nrf.peripheral("GLOBAL_FICR_NS")["registers"]}
    assert ficr["GLOBAL_FICR_NS.INFO.PART"]["address"] == 0x00FFC31C
    assert ficr["GLOBAL_FICR_NS.INFO.DEVICEID[1]"]["address"] == 0x00FFC308


@pytest.mark.skipif(builtin_zip() is None, reason="pyOCD's svd_data.zip is not installed")
def test_an_svd_pyocd_does_not_ship():
    error = invalid(lambda: load_builtin("no-such-device.svd"))
    assert error.details == {"path": "pyocd:no-such-device.svd"}


# --- errors -----------------------------------------------------------------------------------------------


def test_broken_xml_names_the_line():
    error = invalid(lambda: parse_svd(b"<device>\n<name>T</name>\n<peripherals>\n</device>\n", "broken.svd"))
    assert error.details == {"path": "broken.svd", "line": 4}


def test_a_file_that_is_not_an_svd():
    invalid(lambda: parse_svd(b"<html><body/></html>", "page.html"))
    invalid(lambda: parse_svd(b"<device><name>T</name></device>", "empty.svd"))  # No peripherals


def test_files_that_cannot_be_read(tmp_path, monkeypatch):
    missing = tmp_path / "missing.svd"
    assert invalid(lambda: load_svd(missing)).details == {"path": str(missing)}
    big = tmp_path / "big.svd"
    big.write_bytes(b"<device/>" * 4)
    monkeypatch.setattr(svd, "MAX_SVD_SIZE", 16)
    assert "64 MiB" in str(invalid(lambda: load_svd(big)))


def test_a_peripheral_derived_from_a_missing_one():
    broken = device("<peripheral derivedFrom='NOPE'><name>P</name><baseAddress>0</baseAddress></peripheral>")
    invalid(broken.peripherals)
    invalid(lambda: broken.peripheral("P"))
    invalid(lambda: broken.peripheral("NOT_THERE"))


def test_peripherals_derived_from_each_other():
    looped = device(
        "<peripheral derivedFrom='B'><name>A</name></peripheral>"
        "<peripheral derivedFrom='A'><name>B</name></peripheral>"
    )
    invalid(lambda: looped.peripheral("A"))


def test_a_register_derived_from_a_missing_one():
    invalid(
        lambda: registers(
            "<peripheral><name>P</name><baseAddress>0</baseAddress><registers>"
            "<register derivedFrom='NOPE'><name>R</name><addressOffset>0</addressOffset></register>"
            "</registers></peripheral>"
        )
    )


def test_a_field_without_a_position():
    invalid(
        lambda: registers(
            "<peripheral><name>P</name><baseAddress>0</baseAddress><registers>"
            "<register><name>R</name><addressOffset>0</addressOffset>"
            "<fields><field><name>F</name></field></fields></register>"
            "</registers></peripheral>"
        )
    )


def test_a_number_that_is_not_one():
    invalid(
        lambda: registers(
            "<peripheral><name>P</name><baseAddress>0</baseAddress><registers>"
            "<register><name>R</name><addressOffset>0x1G</addressOffset></register>"
            "</registers></peripheral>"
        )
    )


# --- built cases ------------------------------------------------------------------------------------------


def test_numbers_in_every_svd_notation():
    found = registers(
        "<peripheral><name>P</name><baseAddress>0x1000</baseAddress><registers>"
        "<register><name>A</name><addressOffset>16</addressOffset><resetValue>#101</resetValue></register>"
        "<register><name>B</name><addressOffset>0X20</addressOffset><resetValue>0b11</resetValue></register>"
        "</registers></peripheral>"
    )
    assert [(r["address"], r["reset"]) for r in found] == [(0x1010, 5), (0x1020, 3)]


def test_dim_index_lists_ranges_and_letters():
    found = registers(
        "<peripheral><name>P</name><baseAddress>0</baseAddress><registers>"
        "<register><dim>3</dim><dimIncrement>4</dimIncrement><dimIndex>TX,RX,ERR</dimIndex>"
        "<name>EVENTS_%s</name><addressOffset>0x100</addressOffset></register>"
        "<register><dim>2</dim><dimIncrement>4</dimIncrement><dimIndex>A-B</dimIndex>"
        "<name>PORT%s</name><addressOffset>0x200</addressOffset></register>"
        "<register><dim>2</dim><dimIncrement>8</dimIncrement><dimIndex>3-4</dimIndex>"
        "<name>CH%s</name><addressOffset>0x300</addressOffset></register>"
        "</registers></peripheral>"
    )
    assert [(r["path"], r["address"]) for r in found] == [
        ("P.EVENTS_TX", 0x100),
        ("P.EVENTS_RX", 0x104),
        ("P.EVENTS_ERR", 0x108),
        ("P.PORTA", 0x200),
        ("P.PORTB", 0x204),
        ("P.CH3", 0x300),
        ("P.CH4", 0x308),
    ]


def test_cluster_arrays_nest_and_inherit():
    found = registers(
        "<peripheral><name>P</name><baseAddress>0x4000</baseAddress><registers>"
        "<cluster><dim>2</dim><dimIncrement>0x10</dimIncrement><name>SEQ[%s]</name>"
        "<addressOffset>0x20</addressOffset><size>16</size><access>read-only</access>"
        "<register><name>PTR</name><addressOffset>0</addressOffset></register>"
        "<register><name>CNT</name><addressOffset>4</addressOffset><size>8</size></register>"
        "</cluster></registers></peripheral>"
    )
    assert [(r["path"], r["address"], r["size"], r["access"]) for r in found] == [
        ("P.SEQ[0].PTR", 0x4020, 16, "read-only"),
        ("P.SEQ[0].CNT", 0x4024, 8, "read-only"),
        ("P.SEQ[1].PTR", 0x4030, 16, "read-only"),
        ("P.SEQ[1].CNT", 0x4034, 8, "read-only"),
    ]


def test_field_arrays_and_the_three_ways_to_place_bits():
    (found,) = registers(
        "<peripheral><name>P</name><baseAddress>0</baseAddress><registers>"
        "<register><name>R</name><addressOffset>0</addressOffset><fields>"
        "<field><dim>2</dim><dimIncrement>1</dimIncrement><name>PIN%s</name><bitOffset>4</bitOffset></field>"
        "<field><name>LOW</name><lsb>8</lsb><msb>11</msb></field>"
        "<field><name>HIGH</name><bitRange>[31:16]</bitRange></field>"
        "</fields></register></registers></peripheral>"
    )
    assert found["fields"] == [
        {"name": "PIN0", "lsb": 4, "width": 1},
        {"name": "PIN1", "lsb": 5, "width": 1},
        {"name": "LOW", "lsb": 8, "width": 4},
        {"name": "HIGH", "lsb": 16, "width": 16},
    ]


def test_registers_and_fields_derived_from_siblings_and_paths():
    found = device(
        "<peripheral><name>A</name><baseAddress>0x100</baseAddress><registers>"
        "<register><name>CFG</name><addressOffset>0</addressOffset><resetValue>7</resetValue><fields>"
        "<field><name>EN</name><bitOffset>0</bitOffset></field>"
        "<field derivedFrom='EN'><name>RUN</name><bitOffset>1</bitOffset></field>"
        "</fields></register>"
        "<register derivedFrom='CFG'><name>CFG2</name><addressOffset>4</addressOffset></register>"
        "</registers></peripheral>"
        "<peripheral><name>B</name><baseAddress>0x200</baseAddress><registers>"
        "<register derivedFrom='A.CFG'><name>COPY</name><addressOffset>8</addressOffset></register>"
        "</registers></peripheral>"
    )
    own = found.peripheral("A")["registers"]
    assert [(r["path"], r["address"], r["reset"]) for r in own] == [("A.CFG", 0x100, 7), ("A.CFG2", 0x104, 7)]
    assert [(f["name"], f["lsb"]) for f in own[1]["fields"]] == [("EN", 0), ("RUN", 1)]
    (other,) = found.peripheral("B")["registers"]
    assert (other["path"], other["address"], other["reset"], len(other["fields"])) == ("B.COPY", 0x208, 7, 2)


def test_write_only_enumerated_values_are_not_used_to_show_a_value():
    (found,) = registers(
        "<peripheral><name>P</name><baseAddress>0</baseAddress><registers>"
        "<register><name>R</name><addressOffset>0</addressOffset><fields>"
        "<field><name>F</name><bitRange>[1:0]</bitRange>"
        "<enumeratedValues><usage>write</usage>"
        "<enumeratedValue><name>Clear</name><value>1</value></enumeratedValue></enumeratedValues>"
        "<enumeratedValues><usage>read</usage>"
        "<enumeratedValue><name>Idle</name><value>0</value></enumeratedValue>"
        "<enumeratedValue><name>Busy</name><value>1</value></enumeratedValue>"
        "<enumeratedValue><name>Some</name><value>0b1x</value></enumeratedValue>"
        "</enumeratedValues></field>"
        "<field><name>W</name><bitOffset>4</bitOffset>"
        "<enumeratedValues><usage>write</usage>"
        "<enumeratedValue><name>Go</name><value>1</value></enumeratedValue></enumeratedValues></field>"
        "</fields></register></registers></peripheral>"
    )
    busy, write_only = found["fields"]
    assert busy["enums"] == [{"value": 0, "name": "Idle"}, {"value": 1, "name": "Busy"}]  # 0b1x left out
    assert "enums" not in write_only


def test_enumerated_values_derived_from_a_named_set():
    (found,) = registers(
        "<peripheral><name>P</name><baseAddress>0</baseAddress><registers>"
        "<register><name>R</name><addressOffset>0</addressOffset><fields>"
        "<field><name>A</name><bitOffset>0</bitOffset>"
        "<enumeratedValues><name>OnOff</name>"
        "<enumeratedValue><name>Off</name><value>0</value></enumeratedValue>"
        "<enumeratedValue><name>On</name><value>1</value></enumeratedValue></enumeratedValues></field>"
        "<field><name>B</name><bitOffset>1</bitOffset>"
        "<enumeratedValues derivedFrom='P.R.A.OnOff'/></field>"
        "</fields></register></registers></peripheral>"
    )
    assert found["fields"][1]["enums"] == found["fields"][0]["enums"]


def test_a_namespaced_svd():
    namespaced = parse_svd(
        b"<?xml version='1.0'?><device xmlns='urn:example:svd'><name>N</name><peripherals>"
        b"<peripheral><name>P</name><baseAddress>0x10</baseAddress></peripheral></peripherals></device>",
        "namespaced.svd",
    )
    assert namespaced.summary() == {"name": "N", "cpu": None, "width": 32, "peripherals": ["P"]}
    assert namespaced.peripheral("P") == {"base": 0x10, "derived_from": None, "group": None, "registers": []}
