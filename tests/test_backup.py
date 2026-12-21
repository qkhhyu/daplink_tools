import base64
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from intelhex import IntelHex

from daplink_tools.core.backup import (
    backup_name,
    list_backups,
    load_backup,
    plan_ranges,
    read_metadata,
    unique_stem,
    write_backup,
)
from daplink_tools.core.models import ToolError

EXAMPLES = json.loads((Path(__file__).parents[1] / "examples" / "storage-api.json").read_text("utf-8"))
NAME = "nrf54l-RRAM+UICR-20261218-153012"
META = EXAMPLES["backup"]["files"][f"{NAME}.backup.json"]
CREATED = datetime(2026, 12, 18, 15, 30, 12, tzinfo=timezone(timedelta(hours=8)))
REGIONS = [
    {"name": "RRAM", "start": 0, "length": 0x17D000, "kind": "flash", "erasable": True},
    {"name": "UICR", "start": 0x00FFD000, "length": 0x1000, "kind": "flash", "erasable": False},
    {"name": "RAM", "start": 0x20000000, "length": 0x40000, "kind": "ram", "erasable": False},
]


def captured() -> list[dict]:
    ranges = EXAMPLES["read_ranges"]["result"]["ranges"]
    return [{**item, "data": base64.b64decode(item["data"])} for item in ranges]


def write_example(folder: Path, **options):
    return write_backup(
        folder / NAME,
        captured(),
        regions=REGIONS,
        target=META["target"],
        probe=META["probe"],
        read=META["read"],
        note=META["note"],
        created=CREATED,
        **options,
    )


def sample_files(folder: Path) -> Path:
    files = EXAMPLES["backup"]["files"]
    (folder / f"{NAME}.hex").write_bytes(files[f"{NAME}.hex"].encode("ascii"))
    path = folder / f"{NAME}.backup.json"
    text = json.dumps(files[f"{NAME}.backup.json"], ensure_ascii=False, indent=2) + "\n"
    path.write_bytes(text.encode("utf-8"))  # Bytes: write_text would turn LF into CRLF on Windows.
    return path


BIN_FILES = EXAMPLES["backup_bin"]["files"]
BIN_NAMES = [name for name in BIN_FILES if name.endswith(".bin")]


def sample_bin_files(folder: Path) -> Path:
    for name in BIN_NAMES:
        (folder / name).write_bytes(base64.b64decode(BIN_FILES[name]))
    path = folder / f"{NAME}.backup.json"
    text = json.dumps(BIN_FILES[f"{NAME}.backup.json"], ensure_ascii=False, indent=2) + "\n"
    path.write_bytes(text.encode("utf-8"))
    return path


def test_a_backup_is_written_exactly_as_the_contract_shows(tmp_path):
    backup = write_example(tmp_path)
    files = EXAMPLES["backup"]["files"]
    assert (tmp_path / f"{NAME}.hex").read_bytes() == files[f"{NAME}.hex"].encode("ascii")
    assert json.loads((tmp_path / f"{NAME}.backup.json").read_text("utf-8")) == files[f"{NAME}.backup.json"]
    assert backup.metadata_sha256 == EXAMPLES["backup"]["metadata_sha256"]
    assert sorted(path.name for path in tmp_path.iterdir()) == [f"{NAME}.backup.json", f"{NAME}.hex"]


def test_the_contract_sample_loads_from_either_file(tmp_path):
    path = sample_files(tmp_path)
    for chosen in (path, tmp_path / f"{NAME}.hex"):
        backup = load_backup(chosen)
        assert backup.name == NAME and backup.size == 48
        assert [segment.data for segment in backup.segments] == [item["data"] for item in captured()]
        assert [(item.region, item.config) for item in backup.ranges] == [("RRAM", False), ("UICR", True)]
    summary = load_backup(path).summary()
    assert summary["sha256"] == META["data"]["sha256"] and summary["ranges"][1]["address"] == 0x00FFD000


def test_other_tools_read_the_same_bytes(tmp_path):
    write_example(tmp_path)
    image = IntelHex(str(tmp_path / f"{NAME}.hex"))
    for item in captured():
        assert image.tobinstr(start=item["address"], size=item["length"]) == item["data"]


def edit_metadata(path: Path, change) -> None:
    metadata = json.loads(path.read_text("utf-8"))
    change(metadata)
    path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), "utf-8")


def shorten_first_range(metadata):
    metadata["ranges"][0]["length"] = 16
    metadata["total_bytes"] = 32


def replace_range_hash(metadata):
    metadata["ranges"][1]["sha256"] = "0" * 64


@pytest.mark.parametrize(
    "tamper,code,message",
    [
        (
            lambda path: path.with_suffix("").with_suffix(".hex").write_bytes(b":00000001FF\r\n"),
            "BACKUP_MODIFIED",
            "SHA256",
        ),
        (lambda path: edit_metadata(path, shorten_first_range), "BACKUP_MODIFIED", "覆盖的地址"),
        (lambda path: edit_metadata(path, replace_range_hash), "BACKUP_MODIFIED", "第 2 段"),
        (
            lambda path: path.with_suffix("").with_suffix(".hex").unlink(),
            "BACKUP_INVALID",
            "找不到备份数据文件",
        ),
        (
            lambda path: edit_metadata(path, lambda m: m["data"].update(file="../x.hex")),
            "BACKUP_INVALID",
            "目录",
        ),
        (lambda path: edit_metadata(path, lambda m: m.update(version=2)), "BACKUP_INVALID", "版本 2"),
        (
            lambda path: edit_metadata(path, lambda m: m.update(format="other")),
            "BACKUP_INVALID",
            "不是本工具",
        ),
        (
            lambda path: edit_metadata(path, lambda m: m.update(total_bytes=1)),
            "BACKUP_INVALID",
            "total_bytes",
        ),
        (
            lambda path: edit_metadata(path, lambda m: m["ranges"][0].update(config="no")),
            "BACKUP_INVALID",
            "config",
        ),
        (lambda path: path.write_text("{", "utf-8"), "BACKUP_INVALID", "无法读取"),
    ],
)
def test_a_changed_or_broken_backup_is_refused_with_its_code(tmp_path, tamper, code, message):
    path = sample_files(tmp_path)
    tamper(path)
    with pytest.raises(ToolError, match=message) as raised:
        load_backup(path)
    assert raised.value.code == code and raised.value.details["path"] == str(path)


def test_a_range_mismatch_names_the_range(tmp_path):
    path = sample_files(tmp_path)
    edit_metadata(path, replace_range_hash)
    with pytest.raises(ToolError) as raised:
        load_backup(path)
    assert raised.value.details["index"] == 1


def test_a_folder_lists_descriptions_without_reading_data(tmp_path):
    path = sample_files(tmp_path)
    (tmp_path / f"{NAME}.hex").unlink()
    listed = read_metadata(path)
    assert listed["data_exists"] is False and listed["size"] == 48 and listed["note"] == META["note"]
    assert listed["metadata_sha256"] == EXAMPLES["backup"]["metadata_sha256"]
    assert listed["format"] == "ihex" and listed["sha256"] == META["data"]["sha256"]
    with pytest.raises(ToolError, match="不是备份文件"):
        read_metadata(tmp_path / "firmware.elf")
    with pytest.raises(ToolError, match="找不到备份描述文件：firmware.backup.json"):
        read_metadata(tmp_path / "firmware.bin")


def test_a_folder_listing_checks_each_data_file_newest_first(tmp_path):
    for name, minutes in (("first", 0), ("later", 5), ("changed", 1), ("missing", 2)):
        write_backup(
            tmp_path / name,
            captured(),
            regions=REGIONS,
            target=META["target"],
            probe=META["probe"],
            read=META["read"],
            created=CREATED + timedelta(minutes=minutes),
        )
    changed = tmp_path / "changed.hex"
    changed.write_bytes(changed.read_bytes().replace(b"FF", b"FE", 1))
    (tmp_path / "missing.hex").unlink()
    (tmp_path / "broken.backup.json").write_text("{", "utf-8")
    (tmp_path / "unrelated.hex").write_text(":00000001FF\r\n", "ascii")
    entries = list_backups(tmp_path)
    assert [entry["name"] for entry in entries] == ["later", "missing", "changed", "first", "broken"]
    listed = {entry["name"]: entry for entry in entries}
    assert (
        listed["first"]["state"] == "ok"
        and listed["first"]["message"] == ""
        and listed["first"]["size"] == 48
    )
    assert listed["changed"]["state"] == "modified" and "SHA256" in listed["changed"]["message"]
    assert listed["missing"]["state"] == "missing" and "missing.hex" in listed["missing"]["message"]
    assert listed["broken"]["state"] == "invalid" and "无法读取" in listed["broken"]["message"]
    assert list_backups(tmp_path / "nowhere") == []


def test_existing_files_are_only_replaced_when_asked(tmp_path):
    write_example(tmp_path)
    with pytest.raises(ToolError, match="已存在"):
        write_example(tmp_path)
    assert write_example(tmp_path, overwrite=True).size == 48


def test_a_read_that_does_not_match_its_hash_is_not_written(tmp_path):
    damaged = captured()
    damaged[0]["data"] = b"\x00" * 32
    with pytest.raises(ToolError, match="SHA256"):
        write_backup(tmp_path / "x", damaged, regions=REGIONS, target={}, probe={}, read={})
    assert list(tmp_path.iterdir()) == []


def test_ranges_split_at_region_boundaries_and_stay_in_flash():
    regions = [
        {"name": "A", "start": 0, "length": 0x1000, "kind": "flash", "erasable": True},
        {"name": "B", "start": 0x1000, "length": 0x1000, "kind": "flash", "erasable": False},
        {"name": "RAM", "start": 0x2000, "length": 0x1000, "kind": "ram"},
    ]
    assert plan_ranges([(0x800, 0x1000)], regions) == [
        {"address": 0x800, "length": 0x800, "region": "A", "config": False},
        {"address": 0x1000, "length": 0x800, "region": "B", "config": True},
    ]
    with pytest.raises(ToolError, match="只限 Flash"):
        plan_ranges([(0x1800, 0x1000)], regions)
    with pytest.raises(ToolError, match="重叠"):
        plan_ranges([(0, 0x100), (0x80, 0x100)], regions)
    with pytest.raises(ToolError, match="16 MiB"):
        plan_ranges([(0, 0x1000001)], [{**regions[0], "length": 0x2000000}])


def test_a_range_across_regions_must_be_read_in_pieces(tmp_path):
    regions = [
        {"name": "A", "start": 0, "length": 0x10, "kind": "flash", "erasable": True},
        {"name": "B", "start": 0x10, "length": 0x10, "kind": "flash", "erasable": True},
    ]
    item = {"address": 0x8, "length": 0x10, "data": bytes(16)}
    with pytest.raises(ToolError, match="跨越区域边界"):
        write_backup(tmp_path / "x", [item], regions=regions, target={}, probe={}, read={})


def test_names_use_whole_regions_or_start_addresses(tmp_path):
    when = datetime(2026, 12, 18, 15, 30, 12)
    whole = [{"address": 0, "length": 0x17D000}, {"address": 0x00FFD000, "length": 0x1000}]
    assert backup_name("nrf54l", whole, REGIONS, when) == NAME
    assert backup_name("nrf/54", [{"address": 0x17C000, "length": 64}], REGIONS, when) == (
        "nrf_54-0x0017C000-20261218-153012"
    )
    (tmp_path / f"{NAME}.hex").write_bytes(b"")
    assert unique_stem(tmp_path, NAME) == tmp_path / f"{NAME}-2"


@pytest.mark.parametrize("taken", [".bin", "-0x0017C000.bin", ".backup.json"])
def test_a_name_is_taken_by_any_file_of_either_format(tmp_path, taken):
    (tmp_path / f"{NAME}{taken}").write_bytes(b"")
    assert unique_stem(tmp_path, NAME) == tmp_path / f"{NAME}-2"
    (tmp_path / f"{NAME}-2-0x00FFD000.bin").write_bytes(b"")
    assert unique_stem(tmp_path, NAME) == tmp_path / f"{NAME}-3"


# --- BIN ----------------------------------------------------------------------------------------


def test_a_bin_backup_is_written_exactly_as_the_contract_shows(tmp_path):
    backup = write_example(tmp_path, data_format="bin")
    for name in BIN_NAMES:
        assert (tmp_path / name).read_bytes() == base64.b64decode(BIN_FILES[name])
    assert (
        json.loads((tmp_path / f"{NAME}.backup.json").read_text("utf-8")) == BIN_FILES[f"{NAME}.backup.json"]
    )
    assert backup.metadata_sha256 == EXAMPLES["backup_bin"]["metadata_sha256"]
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted([*BIN_NAMES, f"{NAME}.backup.json"])
    # Each file is exactly one range's bytes, at the address its name and the description give.
    assert [(tmp_path / name).read_bytes() for name in BIN_NAMES] == [item["data"] for item in captured()]


def test_a_bin_backup_loads_from_any_of_its_files(tmp_path):
    path = sample_bin_files(tmp_path)
    for chosen in (path, *(tmp_path / name for name in BIN_NAMES)):
        backup = load_backup(chosen)
        assert backup.name == NAME and backup.metadata_path == str(path)
        assert [segment.data for segment in backup.segments] == [item["data"] for item in captured()]
    summary = backup.summary()
    assert summary["format"] == "bin" and summary["sha256"] is None
    assert [item["file"] for item in summary["data_files"]] == BIN_NAMES
    assert [item["sha256"] for item in summary["data_files"]] == [r["sha256"] for r in summary["ranges"]]
    listed = read_metadata(path)
    assert listed["format"] == "bin" and listed["sha256"] is None and listed["data_exists"] is True
    assert listed["metadata_sha256"] == EXAMPLES["backup_bin"]["metadata_sha256"]


def test_a_single_range_bin_backup_is_one_file_named_like_the_backup(tmp_path):
    item = captured()[0]
    backup = write_backup(
        tmp_path / "one",
        [item],
        regions=REGIONS,
        target={},
        probe={},
        read={},
        data_format="bin",
    )
    assert sorted(path.name for path in tmp_path.iterdir()) == ["one.backup.json", "one.bin"]
    assert (tmp_path / "one.bin").read_bytes() == item["data"]
    assert backup.sha256 == item["sha256"] and backup.data_path == str(tmp_path / "one.bin")
    assert load_backup(tmp_path / "one.bin").segments == backup.segments


def bin_metadata(change):
    return lambda path: edit_metadata(path, change)


@pytest.mark.parametrize(
    "tamper,code,message",
    [
        (
            lambda path: (path.parent / BIN_NAMES[1]).write_bytes(b"\x00" * 16),
            "BACKUP_MODIFIED",
            "第 2 段",
        ),
        (
            lambda path: (path.parent / BIN_NAMES[0]).write_bytes(b"\x00" * 33),
            "BACKUP_MODIFIED",
            "第 1 段",
        ),
        (lambda path: (path.parent / BIN_NAMES[1]).unlink(), "BACKUP_INVALID", "找不到备份数据文件"),
        (bin_metadata(lambda m: m["data"]["files"].pop()), "BACKUP_INVALID", "数量"),
        (bin_metadata(lambda m: m["data"]["files"][0].update(size=31)), "BACKUP_INVALID", "第 1 段不符"),
        (
            bin_metadata(lambda m: m["data"]["files"][1].update(sha256="0" * 64)),
            "BACKUP_INVALID",
            "第 2 段不符",
        ),
        (
            bin_metadata(lambda m: m["data"]["files"][1].update(file=BIN_NAMES[0].upper())),
            "BACKUP_INVALID",
            "重复",
        ),
        (bin_metadata(lambda m: m["data"]["files"][0].update(file="..\\x.bin")), "BACKUP_INVALID", "目录"),
        (bin_metadata(lambda m: m["data"].update(format="srec")), "BACKUP_INVALID", "srec"),
        (bin_metadata(lambda m: m["data"].pop("files")), "BACKUP_INVALID", "data.files"),
    ],
)
def test_a_changed_or_broken_bin_backup_is_refused_with_its_code(tmp_path, tamper, code, message):
    path = sample_bin_files(tmp_path)
    tamper(path)
    with pytest.raises(ToolError, match=message) as raised:
        load_backup(path)
    assert raised.value.code == code and raised.value.details["path"] == str(path)


def test_a_changed_bin_file_names_its_range(tmp_path):
    path = sample_bin_files(tmp_path)
    (tmp_path / BIN_NAMES[1]).write_bytes(b"\x00" * 16)
    with pytest.raises(ToolError, match=re.escape(BIN_NAMES[1])) as raised:
        load_backup(path)
    assert raised.value.details["index"] == 1


def test_a_folder_listing_checks_every_bin_file(tmp_path):
    for name in ("ok", "changed", "missing"):
        write_backup(
            tmp_path / name,
            captured(),
            regions=REGIONS,
            target=META["target"],
            probe=META["probe"],
            read=META["read"],
            data_format="bin",
            created=CREATED,
        )
    (tmp_path / "changed-0x00FFD000.bin").write_bytes(b"\x00" * 16)
    (tmp_path / "missing-0x0017C000.bin").unlink()
    listed = {entry["name"]: entry for entry in list_backups(tmp_path)}
    assert listed["ok"]["state"] == "ok" and listed["ok"]["format"] == "bin"
    assert listed["changed"]["state"] == "modified"
    assert "changed-0x00FFD000.bin" in listed["changed"]["message"]
    assert listed["missing"]["state"] == "missing"
    assert "missing-0x0017C000.bin" in listed["missing"]["message"]


def test_existing_bin_files_are_not_replaced(tmp_path):
    (tmp_path / BIN_NAMES[1]).write_bytes(b"keep")
    with pytest.raises(ToolError, match=re.escape(f"已存在：{BIN_NAMES[1]}")):
        write_example(tmp_path, data_format="bin")
    assert sorted(path.name for path in tmp_path.iterdir()) == [BIN_NAMES[1]]
    assert (tmp_path / BIN_NAMES[1]).read_bytes() == b"keep"


def test_unknown_data_formats_are_refused_before_writing(tmp_path):
    with pytest.raises(ToolError, match="srec"):
        write_example(tmp_path, data_format="srec")
    assert list(tmp_path.iterdir()) == []
