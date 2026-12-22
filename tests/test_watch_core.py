"""Variable watch without hardware: ELF index, expressions, decoding and records (docs/watch-api.md).

The fixtures are examples/watch-api.json and the sample firmware it was taken from.
"""

import base64
import json
import math
import os
import struct
import time
from datetime import datetime
from pathlib import Path

import pytest

from daplink_tools.core import elf as elf_module
from daplink_tools.core import watch
from daplink_tools.core.elf import load_elf
from daplink_tools.core.models import ToolError
from daplink_tools.core.watchrecord import WatchRecord, load_record, unique_stem

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_ELF = ROOT / "examples" / "sample-firmware" / "sample.elf"
EXAMPLE = json.loads((ROOT / "examples" / "watch-api.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def fresh_cache():
    elf_module.clear_cache()
    yield
    elf_module.clear_cache()


@pytest.fixture
def sample():
    return load_elf(SAMPLE_ELF).scan_full()


def initial(address: int, size: int) -> bytes:
    """What the startup code leaves at ``address``: the ELF's loadable contents, zero in .bss."""
    from elftools.elf.elffile import ELFFile

    with open(SAMPLE_ELF, "rb") as stream:
        for section in ELFFile(stream).iter_sections():
            start = section["sh_addr"]
            if section["sh_type"] == "SHT_PROGBITS" and section["sh_flags"] & 2:
                if start <= address < start + section["sh_size"]:
                    return section.data()[address - start : address - start + size]
    return bytes(size)


# --- ELF ----------------------------------------------------------------------------------------


def test_the_quick_index_comes_first_and_the_full_scan_adds_statics_in_functions():
    loaded = load_elf(SAMPLE_ELF)
    quick = loaded.summary()
    assert quick["stage"] == "quick" and quick["variables"] == 10
    assert all(result["scope"] != "function" for result in loaded.search("calls"))
    with pytest.raises(ToolError) as caught:
        watch.resolve(loaded, "app_step::calls")
    assert caught.value.code == "SYMBOL_NOT_FOUND" and "还在扫描" in str(caught.value)
    assert loaded.scan_full().summary() == EXAMPLE["elf_summary"]


def test_loading_the_same_contents_again_reuses_the_index(tmp_path):
    first = load_elf(SAMPLE_ELF).scan_full()
    copy = tmp_path / "copy.elf"
    copy.write_bytes(SAMPLE_ELF.read_bytes())
    second = load_elf(copy)
    assert second.stage == "full" and second.name == "copy.elf" and second.sha256 == first.sha256


def test_search_finds_statics_by_name_exact_names_first(sample):
    assert sample.search(EXAMPLE["search"]["query"]) == EXAMPLE["search"]["result"]
    names = [result["name"] for result in sample.search("g_s")]
    assert names[:2] == ["g_samples", "g_state"]
    exact = sample.search("G_TICK")
    assert exact[0]["name"] == "g_tick" and exact[0]["type"] == "uint32_t"
    function = next(result for result in sample.search("app_step") if result["kind"] == "function")
    assert function == {
        "name": "app_step",
        "kind": "function",
        "address": 0x7D,
        "size": 88,
        "scope": "global",
    }
    assert len(sample.search("", limit=5)) == 5


def test_pointers_name_the_variable_they_point_into(sample):
    assert sample.symbolize(0x20000008) == "g_state+0x8"
    assert sample.symbolize(0x20000000) == "g_state"
    assert sample.symbolize(0x20000071) == "sensor_update::calls+0x1"
    assert sample.symbolize(0x30000000) is None


def elf_variant(tmp_path, name, change):
    data = bytearray(SAMPLE_ELF.read_bytes())
    change(data)
    path = tmp_path / name
    path.write_bytes(bytes(data))
    return path


@pytest.mark.parametrize(
    ("name", "change", "message"),
    [
        ("text.elf", lambda data: data.__setitem__(slice(0, 4), b"TEXT"), "不是 ELF"),
        ("elf64.elf", lambda data: data.__setitem__(4, 2), "32 位"),
        ("x86.elf", lambda data: data.__setitem__(slice(18, 20), struct.pack("<H", 3)), "ARM"),
        ("short.elf", lambda data: data.__delitem__(slice(40, None)), "损坏"),
    ],
)
def test_files_that_are_not_32_bit_arm_elfs_are_refused(tmp_path, name, change, message):
    path = elf_variant(tmp_path, name, change)
    with pytest.raises(ToolError) as caught:
        load_elf(path)
    assert caught.value.code == "ELF_INVALID" and message in str(caught.value)
    assert caught.value.details == {"path": str(path)}


def test_missing_and_oversized_files_are_refused(tmp_path, monkeypatch):
    with pytest.raises(ToolError) as caught:
        load_elf(tmp_path / "missing.elf")
    assert caught.value.code == "ELF_INVALID"
    monkeypatch.setattr(elf_module, "MAX_ELF_SIZE", 1024)
    with pytest.raises(ToolError) as caught:
        load_elf(SAMPLE_ELF)
    assert caught.value.code == "ELF_INVALID" and "64 MiB" in str(caught.value)


def test_an_elf_without_debug_information_still_offers_its_symbols(tmp_path):
    from elftools.elf.elffile import ELFFile

    data = bytearray(SAMPLE_ELF.read_bytes())
    with open(SAMPLE_ELF, "rb") as stream:
        elf = ELFFile(stream)
        # Rename the debug sections, as stripping them would: the symbol table stays.
        names = elf.get_section_by_name(".shstrtab")["sh_offset"]
        for section in elf.iter_sections():
            if section.name.startswith(".debug_"):
                position = names + section["sh_name"]
                data[position + 1 : position + 6] = b"xebug"
    stripped = tmp_path / "stripped.elf"
    stripped.write_bytes(bytes(data))
    loaded = load_elf(stripped)
    summary = loaded.summary()
    assert summary["dwarf"] is None and summary["lines"] is False and summary["stage"] == "full"
    assert summary["symbols"] == {"functions": 13, "objects": 12}
    item = watch.resolve(loaded, "g_tick")
    assert item["type"] == {"kind": "bytes", "name": "bytes", "size": 4}
    assert item["source"] == {"kind": "symtab", "symbol": "g_tick", "elf_sha256": loaded.sha256}
    typed = watch.retype(item, "u32")
    assert typed["type"]["kind"] == "u32" and typed["source"] == item["source"]
    with pytest.raises(ToolError) as caught:
        watch.resolve(loaded, "g_state.mode")
    assert caught.value.code == "EXPRESSION_INVALID" and "没有类型信息" in str(caught.value)


@pytest.mark.skipif(not os.environ.get("WATCH_LARGE_ELF"), reason="WATCH_LARGE_ELF 未指向本机的大型 ELF")
def test_a_large_firmware_is_indexed_quickly():
    started = time.perf_counter()
    loaded = load_elf(os.environ["WATCH_LARGE_ELF"])
    quick = time.perf_counter() - started
    assert loaded.summary()["variables"] > 0
    assert quick < 5, f"快速索引用了 {quick:.1f} 秒"
    loaded.scan_full()
    assert loaded.stage == "full"


# --- expressions --------------------------------------------------------------------------------


@pytest.mark.parametrize("case", EXAMPLE["resolve"], ids=lambda case: case["expression"])
def test_expressions_resolve_to_the_example_items_and_their_initial_values(sample, case):
    item = watch.resolve(sample, case["expression"])
    assert item == case["result"]
    assert watch.decode(item, initial(item["address"], item["size"])) == case["initial"]


@pytest.mark.parametrize("case", EXAMPLE["resolve_errors"], ids=lambda case: case["expression"])
def test_expressions_that_cannot_be_watched_say_why(sample, case):
    with pytest.raises(ToolError) as caught:
        watch.resolve(sample, case["expression"])
    assert caught.value.code == case["code"]
    assert str(caught.value) == case["message"]
    for key, value in case.get("details", {}).items():
        assert caught.value.details[key] == value


@pytest.mark.parametrize(
    ("expression", "position", "text"),
    [
        ("g_state.missing", 7, "没有成员"),
        ("g_samples[16]", 9, "超出范围"),
        ("g_state.active->raw", 14, "指针解引用"),
        ("g_tick + 1", 7, "无法识别"),
        ("*g_state.active", 0, "指针解引用"),
        ("g_tick.low", 6, "不是结构体"),
        ("g_tick[0]", 6, "不是数组"),
        ("g_state.sensors[0].valid.x", 24, "位域"),
        ("0x20000000", 0, "手动添加"),
    ],
)
def test_expression_errors_point_at_the_problem(sample, expression, position, text):
    with pytest.raises(ToolError) as caught:
        watch.resolve(sample, expression)
    assert caught.value.code == "EXPRESSION_INVALID"
    assert caught.value.details.get("position") == position and text in str(caught.value)


def test_qualified_names_and_spacing(sample):
    assert watch.resolve(sample, "sample.c::g_tick")["address"] == 0x20000078
    assert watch.resolve(sample, " g_samples [ 0x2 ] ")["expression"] == "g_samples[2]"
    assert watch.resolve(sample, "sample.c::app_step::calls")["source"]["variable"] == "app_step::calls"
    with pytest.raises(ToolError) as caught:
        watch.resolve(sample, "other.c::g_tick")
    assert caught.value.code == "SYMBOL_NOT_FOUND" and caught.value.details == {"name": "other.c::g_tick"}
    with pytest.raises(ToolError) as caught:
        watch.resolve(sample, "app_step")
    assert caught.value.code == "EXPRESSION_INVALID" and "函数" in str(caught.value)


def test_structs_expand_to_their_leaves_up_to_the_limit(sample):
    leaves, total = watch.expand(sample, "g_state")
    assert total == 21 and len(leaves) == 21
    names = [leaf["expression"] for leaf in leaves]
    assert names[:4] == [
        "g_state.ticks",
        "g_state.mode",
        "g_state.sensors[0].raw",
        "g_state.sensors[0].celsius",
    ]
    assert "g_state.sensors[1].gain" in names and "g_state.flags.bytes" in names
    valid = leaves[names.index("g_state.sensors[0].valid")]
    assert valid["bits"] == {"offset": 3, "size": 1}
    first, total = watch.expand(sample, "g_state", limit=5)
    assert len(first) == 5 and total == 21
    assert watch.expand(sample, "g_tick") == ([watch.resolve(sample, "g_tick")], 1)
    tree = watch.children(sample, "g_state")
    sensors = next(entry for entry in tree if entry["expression"] == "g_state.sensors")
    assert sensors["leaf"] is False and sensors["type"] == "struct sensor[2]"
    assert [entry["expression"] for entry in watch.children(sample, "g_state.sensors")] == [
        "g_state.sensors[0]",
        "g_state.sensors[1]",
    ]


def test_manual_items_and_their_limits():
    assert watch.manual_item("0x20000078", "u32") == EXAMPLE["manual_item"]
    array = watch.manual_item(0x20000000, "i16", count=4, endian="big")
    assert array["type"] == {
        "kind": "array",
        "count": 4,
        "size": 8,
        "element": {"kind": "i16", "name": "i16", "size": 2},
    }
    assert array["endian"] == "big" and array["size"] == 8
    assert watch.manual_item(0, "bytes", count=10)["type"] == {"kind": "bytes", "name": "bytes", "size": 10}
    for bad in (
        lambda: watch.manual_item(0, "u128"),
        lambda: watch.manual_item(0, "u32", count=257),
        lambda: watch.manual_item(0, "u8", count=0),
        lambda: watch.manual_item(0xFFFFFFFE, "u32"),
        lambda: watch.manual_item(0, "u32", endian="middle"),
    ):
        with pytest.raises(ToolError):
            bad()


def test_items_within_the_limits_of_one_watch(sample):
    item = watch.resolve(sample, "g_tick")
    watch.check_items([item] * 64)
    for items, text in (
        ([], "添加"),
        ([item] * 65, "64"),
        ([watch.manual_item(0, "bytes", count=1024)] * 5, "4096"),
    ):
        with pytest.raises(ToolError) as caught:
            watch.check_items(items)
        assert text in str(caught.value)


def test_refreshing_items_in_another_build(sample):
    item = watch.resolve(sample, "g_state.mode")
    assert watch.refresh(sample, item) == item
    manual = watch.manual_item(0x20000000, "u8")
    assert watch.refresh(sample, manual) is manual
    gone = {**item, "expression": "g_removed"}
    with pytest.raises(ToolError):
        watch.refresh(sample, gone)


# --- decoding -----------------------------------------------------------------------------------


def test_samples_decode_to_the_example_values(sample):
    items = [watch.resolve(sample, expression) for expression in EXAMPLE["watch_start"]["items"]]
    assert watch.ranges(items) == EXAMPLE["watch_start"]["request"]["ranges"]
    for data, expected in zip(EXAMPLE["watch_data"]["samples"], EXAMPLE["decoded"]):
        parts = watch.split(items, base64.b64decode(data["data"]))
        values = {item["expression"]: watch.decode(item, part) for item, part in zip(items, parts)}
        assert values == expected["values"]


def item_of(kind, size, **extra):
    return {
        "expression": "x",
        "address": 0,
        "size": size,
        "type": {"kind": kind, "name": kind, "size": size},
        **extra,
    }


def test_signed_bitfields_big_endian_and_special_floats():
    field = item_of("i8", 1, bits={"offset": 2, "size": 3})
    assert watch.decode(field, bytes([0b000_101_00])) == -3
    assert watch.decode(field, bytes([0b000_011_00])) == 3
    wide = item_of("u16", 2, bits={"offset": 4, "size": 8}, endian="big")
    assert watch.decode(wide, bytes([0x0A, 0xB0])) == 0xAB
    assert watch.decode(item_of("u32", 4, endian="big"), bytes([1, 2, 3, 4])) == 0x01020304
    assert watch.decode(item_of("i16", 2, endian="big"), bytes([0xFF, 0xFE])) == -2
    nan = watch.decode(item_of("f32", 4), struct.pack("<f", float("nan")))
    assert math.isnan(nan)
    assert watch.decode(item_of("f64", 8, endian="big"), struct.pack(">d", -math.inf)) == -math.inf
    assert watch.cells(item_of("f32", 4), nan) == ["nan"]
    assert watch.format_value(item_of("f64", 8), math.inf) == "inf"


def test_values_as_shown_and_as_recorded(sample):
    state = watch.resolve(sample, "g_state.mode")
    undefined = watch.decode(state, bytes([9]))
    assert undefined == {"value": 9, "name": None}
    assert watch.format_value(state, undefined) == "9（未定义）"
    assert watch.cells(state, undefined) == ["9"]
    flag = item_of("bool", 1)
    assert watch.decode(flag, b"\x01") is True and watch.decode(flag, b"\x00") is False
    assert watch.decode(flag, b"\x02") == 2
    assert watch.format_value(flag, 2) == "true（原值 2）" and watch.cells(flag, 2) == ["2"]
    assert watch.cells(flag, True) == ["1"]
    pointer = watch.resolve(sample, "g_state.active")
    value = watch.decode(pointer, struct.pack("<I", 0x20000008))
    assert watch.format_value(pointer, value, symbolize=sample.symbolize) == "0x20000008 → g_state+0x8"
    assert watch.cells(pointer, value) == ["0x20000008"]
    version = watch.resolve(sample, "g_version")
    assert watch.columns(version) == ["g_version"]
    assert watch.format_value(version, 'a"b\n') == '"a\\"b\\n"'
    counter = watch.resolve(sample, "g_tick")
    assert watch.format_value(counter, 255, hex_mode=True) == "0x000000FF"
    matrix = watch.resolve(sample, "g_matrix")
    assert (
        watch.columns(matrix)[:2] == ["g_matrix[0][0]", "g_matrix[0][1]"] and len(watch.columns(matrix)) == 12
    )
    values = watch.decode(matrix, bytes(range(12)))
    assert values[2] == [8, 9, 10, 11] and watch.cells(matrix, values) == [str(i) for i in range(12)]
    assert watch.numeric(matrix, values) == [float(i) for i in range(12)]
    assert watch.plottable(matrix) and not watch.plottable(version)
    raw = watch.manual_item(0, "bytes", count=3)
    assert watch.format_value(raw, b"\x01\xab\x00") == "01 AB 00" and watch.cells(raw, b"\x01\xab\x00") == [
        "01AB00"
    ]


# --- records ------------------------------------------------------------------------------------


def test_a_record_matches_the_example_csv_and_its_description_reads_back(sample, tmp_path):
    items = [watch.resolve(sample, expression) for expression in EXAMPLE["watch_start"]["items"]]
    expected = EXAMPLE["record"]
    meta = expected["metadata"]
    record = WatchRecord(
        tmp_path,
        items,
        started=EXAMPLE["watch_status"]["started"],
        interval_ms=meta["interval_ms"],
        elf=meta["elf"],
        target=meta["target"],
        probe=meta["probe"],
        created=datetime.fromisoformat(meta["created"]),
    )
    assert record.stem == expected["stem"]
    record.write(EXAMPLE["watch_data"]["samples"])
    summary = record.close("user", missed=0)
    raw = record.csv_path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and raw[3:] == expected["csv"].encode("utf-8")
    assert load_record(record.meta_path) == meta
    assert load_record(record.csv_path) == meta
    assert summary["rows"] == 3 and summary["csv"] == str(record.csv_path)
    assert unique_stem(tmp_path, expected["stem"]).name == expected["stem"] + "-2"


def test_a_record_is_described_before_it_ends(sample, tmp_path):
    record = WatchRecord(
        tmp_path, [watch.resolve(sample, "g_tick")], started="2026-12-21T10:30:00.000+08:00", interval_ms=10
    )
    assert "closed" not in load_record(record.meta_path)
    assert record.csv_path.read_bytes() == b"\xef\xbb\xbfseq,time_s,wall_time,cpu,span_ms,g_tick\r\n"
    record.close("stopped")
    assert load_record(record.meta_path)["closed"] == {
        "samples": 0,
        "missed": 0,
        "duration_s": 0.0,
        "reason": "stopped",
    }
    (tmp_path / "other.watch.json").write_text('{"format": "something else"}', encoding="utf-8")
    with pytest.raises(ToolError):
        load_record(tmp_path / "other.watch.json")
