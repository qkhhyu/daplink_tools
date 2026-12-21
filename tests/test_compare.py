import base64
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from daplink_tools.core import compare as compare_module
from daplink_tools.core.backup import write_backup
from daplink_tools.core.compare import BLOCK, Source, backup_source, chip_source, compare, file_source
from daplink_tools.core.models import Segment, ToolError

EXAMPLES = json.loads((Path(__file__).parents[1] / "examples" / "storage-api.json").read_text("utf-8"))
SAMPLE = EXAMPLES["compare"]
WHEN = datetime(2026, 12, 18, 15, 40, 2, tzinfo=timezone(timedelta(hours=8)))


def source(*segments: tuple[int, bytes], kind: str = "file") -> Source:
    return Source(kind, "x", tuple(Segment(address, data) for address, data in segments))


def sample_sources(folder: Path):
    for name, spec in SAMPLE["inputs"].items():
        (folder / name).write_bytes(bytes.fromhex(spec["hex"]))
    return file_source(str(folder / "app-v1.bin"), 0xC000), file_source(str(folder / "app-v2.bin"), 0xC000)


def test_the_contract_sample_compares_as_documented(tmp_path):
    left, right = sample_sources(tmp_path)
    result = compare(left, right, 16, WHEN)
    summary = result.summary()
    expected = json.loads(json.dumps(SAMPLE["summary"]))
    for side in ("left", "right"):
        assert summary[side].pop("path") == str(tmp_path / expected[side].pop("path").split("/")[-1])
    assert summary == expected
    assert result.runs(0, 100) == SAMPLE["runs"]
    assert compare(left, right, 0, WHEN).runs(0, 100) == SAMPLE["runs_merge_gap_0"]
    for window in SAMPLE["windows"]:
        assert result.window(window["address"], 16) == window
    report = tmp_path / "report.txt"
    result.write_report(report)
    text = report.read_text("utf-8")
    for name, folder in (("app-v1.bin", "E:/build/v1"), ("app-v2.bin", "E:/build/v2")):
        text = text.replace(str(tmp_path / name), f"{folder}/{name}")
    assert text == SAMPLE["report"]


def test_identical_sources_are_equal():
    result = compare(source((0, b"abc")), source((0, b"abc")))
    assert result.equal and result.run_count == 0 and result.summary()["first_difference"] is None
    assert result.result_text() == "两侧完全一致"


@pytest.mark.parametrize("gap,runs", [(16, 1), (15, 2)])
def test_the_merge_gap_is_the_largest_equal_stretch_inside_a_run(gap, runs):
    left = bytes(32)
    right = bytearray(left)
    right[0] = right[17] = 1  # 16 equal bytes between them.
    result = compare(source((0, left)), source((0, bytes(right))), gap)
    assert result.run_count == runs and result.diff_bytes == 2


def test_runs_continue_across_blocks_and_touching_read_ranges():
    left = bytes(2 * BLOCK)
    right = bytearray(left)
    right[BLOCK - 1] = right[BLOCK] = 1
    result = compare(source((0, left)), source((0, bytes(right))))
    assert result.runs(0, 10) == [{"index": 0, "address": BLOCK - 1, "length": 2, "diff_bytes": 2}]
    chip = source((0, bytes(right[:BLOCK])), (BLOCK, bytes(right[BLOCK:])), kind="chip")
    assert compare(source((0, left)), chip).runs(0, 10) == result.runs(0, 10)


def test_runs_never_cross_a_coverage_gap():
    left = source((0, bytes(8)), (16, bytes(8)))
    right = source((0, b"\x00" * 7 + b"\x01" + bytes(8) + b"\x01" + bytes(7)))
    result = compare(left, right, 16)
    assert [(run["address"], run["length"]) for run in result.runs(0, 10)] == [(7, 1), (16, 1)]
    assert result.summary()["only_right"] == [{"address": 8, "length": 8}]
    assert not result.equal and result.summary()["only_right_bytes"] == 8


def test_coverage_differences_alone_are_not_different_bytes():
    result = compare(source((0, b"ab")), source((0, b"abcd")))
    assert result.diff_bytes == 0 and not result.equal
    assert result.result_text() == "比对范围内一致，但两侧覆盖的地址不同"


def test_runs_are_capped_but_the_count_stays_exact(monkeypatch):
    monkeypatch.setattr(compare_module, "RUN_LIMIT", 3)
    left = bytes(100)
    right = bytes(1 if index % 10 == 0 else 0 for index in range(100))
    result = compare(source((0, left)), source((0, right)))
    assert result.run_count == 3 and result.truncated and result.diff_bytes == 10
    assert "只记录了前" in result.result_text()


def test_pages_windows_and_locating():
    left = bytes(64)
    right = bytes(1 if index in (4, 5, 30, 50) else 0 for index in range(64))
    result = compare(source((0, left)), source((8, right[8:])))
    assert [run["address"] for run in result.runs(1, 5)] == [50]
    assert result.run_count == 2 and result.runs(5, 5) == []
    assert (
        result.locate(0) == 0 and result.locate(30) == 0 and result.locate(31) == 1 and result.locate(51) == 2
    )
    window = result.window(4, 8)
    assert window["right"][:4] == [None] * 4 and window["left"] == [0] * 8
    for limit in (0, 1001):
        with pytest.raises(ToolError):
            result.runs(0, limit)
    with pytest.raises(ToolError):
        result.window(0, 4097)
    with pytest.raises(ToolError):
        compare(source((0, left)), source((0, right)), 4097)


def test_a_chip_snapshot_must_match_what_was_read():
    data = b"\x01\x02\x03\x04"
    read = {
        "ranges": [
            {
                "address": 0,
                "length": 4,
                "sha256": hashlib.sha256(data).hexdigest(),
                "data": base64.b64encode(data).decode(),
            }
        ],
        "state_before": "RUNNING",
        "halted": True,
    }
    session = {
        "target": {"id": "nrf54l", "name": "nRF54L15"},
        "probe": {"probe_type": "cmsisdap"},
        "read_at": "t",
    }
    chip = chip_source(read, session)
    described = chip.describe()
    assert described["kind"] == "chip" and described["name"] == "nRF54L15" and described["sha256"] is None
    assert described["segments"][0]["sha256"] == hashlib.sha256(data).hexdigest() and described["halted"]
    read["ranges"][0]["sha256"] = "0" * 64
    with pytest.raises(ToolError, match="SHA256"):
        chip_source(read, session)


def test_a_backup_is_a_source(tmp_path):
    data = b"\x10" * 16
    backup = write_backup(
        tmp_path / "b",
        [{"address": 0, "length": 16, "data": data}],
        regions=[{"name": "RRAM", "start": 0, "length": 0x1000, "kind": "flash", "erasable": True}],
        target={"id": "nrf54l", "name": "nRF54L15"},
        probe={},
        read={},
    )
    side = backup_source(backup.metadata_path)
    described = side.describe()
    assert described["kind"] == "backup" and side.sha256 == backup.sha256 and described["format"] == "ihex"
    assert described["metadata_sha256"] == backup.metadata_sha256 and side.segments == (Segment(0, data),)
    assert "sha256" not in described["segments"][0]  # The data file's hash already identifies the bytes.


def test_a_backup_kept_as_several_bin_files_is_a_source(tmp_path):
    pieces = [(0, b"\x10" * 16), (0x100, b"\x20" * 8)]
    backup = write_backup(
        tmp_path / "b",
        [{"address": address, "length": len(data), "data": data} for address, data in pieces],
        regions=[{"name": "RRAM", "start": 0, "length": 0x1000, "kind": "flash", "erasable": True}],
        target={"id": "nrf54l", "name": "nRF54L15"},
        probe={},
        read={},
        data_format="bin",
    )
    side = backup_source(backup.data_files[0].path)
    described = side.describe()
    assert side.sha256 is None and described["format"] == "bin"
    assert [item["sha256"] for item in described["segments"]] == [
        hashlib.sha256(data).hexdigest() for _, data in pieces
    ]
    result = compare(side, source((0, b"\x10" * 16), (0x100, b"\x20" * 7 + b"\x21")), 16)
    assert result.diff_bytes == 1
    report = tmp_path / "report.txt"
    result.write_report(report)
    assert f"数据为 2 个 BIN 文件，描述 SHA256 {backup.metadata_sha256}" in report.read_text("utf-8")


def test_sixteen_mebibytes_compare_in_seconds():
    left = bytes(16 * 1024 * 1024)
    right = bytearray(left)
    right[::3] = b"\x01" * len(right[::3])
    started = time.perf_counter()
    result = compare(source((0, left)), source((0, bytes(right))), 16)
    assert result.diff_bytes == len(range(0, len(left), 3)) and result.run_count == 1
    assert time.perf_counter() - started < 20
