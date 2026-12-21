"""Service side of docs/storage-api.md on the simulated backend: read_ranges, restore and several images."""

import base64
import hashlib
import json
from pathlib import Path
from threading import Event

import pytest

from daplink_tools.backends.demo import DEMO_SETTINGS, DEMO_SETTINGS_ADDRESS, DemoBackend
from daplink_tools.core.backup import write_backup
from daplink_tools.core.hexfile import format_hex
from daplink_tools.core.models import STORAGE_CAPABILITIES, Cancelled, OperationContext, Segment, ToolError
from daplink_tools.core.service import OperationService

UICR = 0x00FFD000


def commit(service, context, **params):
    plan = service.prepare(params)
    return service.execute(plan["token"], context)


def read(service, context, *ranges, halt=False):
    request = {"ranges": [{"address": address, "length": length} for address, length in ranges], "halt": halt}
    return service.dispatch("read_ranges", request, context)


def make_backup(service, context, folder: Path, *ranges, data_format="ihex"):
    result = read(service, context, *ranges)
    info = service.backend.info()
    return write_backup(
        folder / "demo",
        [{**item, "data": base64.b64decode(item["data"])} for item in result["ranges"]],
        regions=info["regions"],
        target={"id": service.backend.config.target, "name": info["target"]},
        probe={"backend": "pyocd", "probe_type": info["probe_type"], "probe_id": info["probe_id"]},
        read={
            "state_before": result["state_before"],
            "halted": result["halted"],
            "frequency": info["frequency"],
        },
        data_format=data_format,
    )


def hex_file(folder: Path, name: str, segments: list[tuple[int, bytes]]) -> str:
    path = folder / name
    path.write_bytes(format_hex([Segment(address, data) for address, data in segments]))
    return str(path)


def bin_file(folder: Path, name: str, data: bytes) -> str:
    path = folder / name
    path.write_bytes(data)
    return str(path)


# --- read_ranges --------------------------------------------------------------------------------


def test_storage_capabilities_are_reported(service, context):
    assert set(STORAGE_CAPABILITIES) <= set(service.dispatch("info", {}, context)["capabilities"])


def test_several_ranges_are_read_in_one_task(service):
    events = []
    result = read(service, OperationContext(emit=events.append), (DEMO_SETTINGS_ADDRESS, 64), (UICR, 16))
    settings, uicr = result["ranges"]
    assert base64.b64decode(settings["data"]) == DEMO_SETTINGS and settings["regions"] == ["RRAM"]
    assert uicr["regions"] == ["UICR"] and uicr["sha256"] == hashlib.sha256(b"\xff" * 16).hexdigest()
    assert result["size"] == 80 and result["state_before"] == "RUNNING" and result["halted"] is False
    assert result["state_after"] == "RUNNING"
    percents = [event["value"] for event in events if event.get("event") == "progress"]
    assert percents == sorted(percents) and percents[-1] == 100


def test_the_contract_request_reads_the_contract_shape(service, context):
    request = json.loads((Path(__file__).parents[1] / "examples" / "storage-api.json").read_text("utf-8"))
    result = service.dispatch("read_ranges", request["read_ranges"]["request"], context)
    expected = request["read_ranges"]["result"]
    assert [sorted(item) for item in result["ranges"]] == [sorted(item) for item in expected["ranges"]]
    assert [(item["address"], item["length"], item["regions"]) for item in result["ranges"]] == [
        (item["address"], item["length"], item["regions"]) for item in expected["ranges"]
    ]


def test_overlapping_ranges_are_refused_before_reading(service, context):
    with pytest.raises(ToolError) as raised:
        read(service, context, (0x1000, 0x20), (0x1010, 0x20))
    assert raised.value.code == "RANGE_OVERLAP" and raised.value.details == {"address": 0x1010}


@pytest.mark.parametrize(
    "request_,message",
    [
        ({"ranges": []}, "1 到 256"),
        ({"ranges": "0"}, "1 到 256"),
        ({"ranges": [[0, 4]]}, "address"),
        ({"ranges": [{"address": 0x40000000, "length": 4}]}, "Flash / RAM"),
        ({"ranges": [{"address": 0, "length": 0x1000000}, {"address": 0x20000000, "length": 4}]}, "16 MiB"),
    ],
)
def test_requests_are_checked(service, context, request_, message):
    with pytest.raises(ToolError, match=message):
        service.dispatch("read_ranges", request_, context)


def test_halt_pauses_a_running_target_for_the_read_only(service, context, monkeypatch):
    states = []
    original = service.backend.read
    monkeypatch.setattr(
        service.backend, "read", lambda *args: (states.append(service.backend.state), original(*args))[1]
    )
    result = read(service, context, (0, 16), halt=True)
    assert states == ["HALTED"] and result["halted"] is True and result["state_after"] == "RUNNING"


def test_halt_leaves_a_target_that_was_not_running_alone(service, context):
    service.dispatch("control", {"action": "halt"}, context)
    result = read(service, context, (0, 16), halt=True)
    assert result["halted"] is False and result["state_after"] == "HALTED"


def test_a_cancelled_read_still_resumes_the_target(service):
    cancel = Event()
    context = OperationContext(
        cancel, lambda event: cancel.set() if event.get("event") == "progress" else None
    )
    with pytest.raises(Cancelled):
        read(service, context, (0, 0x3000), halt=True)
    assert service.backend.state == "RUNNING"


def test_a_failed_resume_after_a_good_read_is_a_warning(service, context, monkeypatch):
    original = service.backend.control

    def control(action, reset_type):
        if action == "resume":
            raise OSError("transfer failed")
        return original(action, reset_type)

    monkeypatch.setattr(service.backend, "control", control)
    result = read(service, context, (0, 16), halt=True)
    assert "恢复运行失败" in result["warning"] and len(result["ranges"]) == 1


def test_read_ranges_pauses_rtt_like_other_target_access(service, context, monkeypatch):
    calls = []
    monkeypatch.setattr(service.rtt, "suspend_operation", lambda: calls.append("suspend") or False)
    monkeypatch.setattr(service.rtt, "operation_finished", lambda suspended, ok: calls.append(("done", ok)))
    read(service, context, (0, 16))
    assert calls == ["suspend", ("done", True)]


# --- restore ------------------------------------------------------------------------------------


def test_a_backup_restores_through_the_normal_write_path(service, context, tmp_path):
    backup = make_backup(service, context, tmp_path, (DEMO_SETTINGS_ADDRESS, 64))
    commit(service, context, kind="write", address=DEMO_SETTINGS_ADDRESS, data="00 11 22 33")
    plan = service.prepare({"kind": "restore", "path": backup.metadata_path})
    assert plan["kind"] == "restore" and plan["name"] == "demo" and plan["sha256"] == backup.sha256
    assert plan["metadata_sha256"] == backup.metadata_sha256 and plan["backup"]["target"]["id"] == "nrf54l"
    assert (
        plan["segments"] == [backup.ranges[0].to_dict()] and plan["skipped"] == [] and plan["warnings"] == []
    )
    assert plan["erase_ranges"] == [{"address": DEMO_SETTINGS_ADDRESS, "length": 4096}]
    assert (plan["memory_kind"], plan["preserve"], plan["reset_before"], plan["run_after"]) == (
        "flash",
        True,
        False,
        False,
    )
    assert plan["format"] == "ihex"
    result = service.execute(plan["token"], context)
    assert result == {"message": "恢复完成，逐字节读回校验通过", "verified": True, "state": "HALTED"}
    assert service.backend.read(DEMO_SETTINGS_ADDRESS, 64) == DEMO_SETTINGS


def test_a_bin_backup_restores_each_file_to_its_range(service, context, tmp_path):
    backup = make_backup(
        service,
        context,
        tmp_path,
        (DEMO_SETTINGS_ADDRESS, 32),
        (DEMO_SETTINGS_ADDRESS + 48, 16),
        data_format="bin",
    )
    assert [Path(item.path).name for item in backup.data_files] == [
        f"demo-0x{DEMO_SETTINGS_ADDRESS:08X}.bin",
        f"demo-0x{DEMO_SETTINGS_ADDRESS + 48:08X}.bin",
    ]
    commit(service, context, kind="write", address=DEMO_SETTINGS_ADDRESS, data="AA " * 64)
    plan = service.prepare({"kind": "restore", "path": backup.data_files[1].path})
    assert plan["format"] == "bin" and plan["sha256"] is None and plan["size"] == 48
    assert [item["sha256"] for item in plan["segments"]] == [item.sha256 for item in backup.ranges]
    service.execute(plan["token"], context)
    restored = service.backend.read(DEMO_SETTINGS_ADDRESS, 64)
    assert restored == DEMO_SETTINGS[:32] + b"\xaa" * 16 + DEMO_SETTINGS[48:]


def test_a_restore_can_reset_and_run_the_target_afterwards(service, context, tmp_path):
    backup = make_backup(service, context, tmp_path, (DEMO_SETTINGS_ADDRESS, 64))
    plan = service.prepare({"kind": "restore", "path": backup.metadata_path, "run_after": True})
    assert plan["run_after"] is True
    result = service.execute(plan["token"], context)
    assert result["verified"] and result["state"] == "RUNNING" and "已复位" in result["message"]


def test_restoring_part_of_an_erase_block_keeps_the_rest(service, context, tmp_path):
    backup = make_backup(service, context, tmp_path, (DEMO_SETTINGS_ADDRESS + 16, 16))
    commit(service, context, kind="write", address=DEMO_SETTINGS_ADDRESS, data="AA " * 64)
    commit(service, context, kind="restore", path=backup.metadata_path)
    restored = service.backend.read(DEMO_SETTINGS_ADDRESS, 64)
    assert restored == b"\xaa" * 16 + DEMO_SETTINGS[16:32] + b"\xaa" * 32


def test_configuration_ranges_are_backed_up_but_not_restored(service, context, tmp_path):
    backup = make_backup(service, context, tmp_path, (DEMO_SETTINGS_ADDRESS, 64), (UICR, 16))
    assert [item.config for item in backup.ranges] == [False, True]
    with pytest.raises(ToolError, match="配置区 UICR"):
        service.prepare({"kind": "restore", "path": backup.metadata_path})
    plan = service.prepare({"kind": "restore", "path": backup.metadata_path, "ranges": [0]})
    assert plan["skipped"] == [
        {
            "index": 1,
            "address": UICR,
            "length": 16,
            "region": "UICR",
            "config": True,
            "reason": "not_selected",
        }
    ]


@pytest.mark.parametrize("ranges", [[], [5], [0, 0], [True], "0"])
def test_chosen_ranges_must_exist(service, context, tmp_path, ranges):
    backup = make_backup(service, context, tmp_path, (DEMO_SETTINGS_ADDRESS, 64))
    with pytest.raises(ToolError, match="段|下标"):
        service.prepare({"kind": "restore", "path": backup.metadata_path, "ranges": ranges})


def test_a_backup_of_another_target_restores_with_a_warning(service, context, tmp_path):
    backup = make_backup(service, context, tmp_path, (DEMO_SETTINGS_ADDRESS, 64))
    path = Path(backup.metadata_path)
    metadata = json.loads(path.read_text("utf-8"))
    metadata["target"]["id"] = "nrf54lm20"
    path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), "utf-8")
    plan = service.prepare({"kind": "restore", "path": str(path)})
    assert plan["warnings"] == [
        {"code": "TARGET_MISMATCH", "message": "备份来自目标 nrf54lm20，当前连接的是 nrf54l"}
    ]


def test_a_changed_backup_is_not_restored(service, context, tmp_path):
    backup = make_backup(service, context, tmp_path, (DEMO_SETTINGS_ADDRESS, 64))
    Path(backup.data_path).write_bytes(Path(backup.data_path).read_bytes().replace(b"53", b"54", 1))
    with pytest.raises(ToolError) as raised:
        service.prepare({"kind": "restore", "path": backup.metadata_path})
    assert raised.value.code == "BACKUP_MODIFIED"


def test_restore_needs_a_connection(tmp_path):
    with pytest.raises(ToolError, match="连接"):
        OperationService(DemoBackend()).prepare({"kind": "restore", "path": str(tmp_path / "x.backup.json")})


# --- several images -----------------------------------------------------------------------------


def test_several_images_are_programmed_and_verified_together(service, context, tmp_path):
    boot = hex_file(tmp_path, "boot.hex", [(0, b"\x01" * 100)])
    app = bin_file(tmp_path, "app.bin", b"\x02" * 300)
    images = [{"path": boot}, {"path": app, "base_address": "0x80"}]
    plan = service.prepare({"kind": "program", "images": images, "run_after": False})
    assert plan["name"] == "boot.hex 等 2 个镜像" and plan["sha256"] is None and plan["size"] == 400
    assert [(s["address"], s["length"], s["image"]) for s in plan["segments"]] == [
        (0, 100, 0),
        (0x80, 300, 1),
    ]
    assert [image["format"] for image in plan["images"]] == ["hex", "bin"]
    assert plan["images"][1]["base_address"] == 0x80 and "base_address" not in plan["images"][0]
    assert plan["erase_ranges"] == [{"address": 0, "length": 4096}]  # Shared by both: erased once.
    assert service.execute(plan["token"], context)["verified"]
    assert service.backend.read(0, 0x80 + 300) == b"\x01" * 100 + b"\xff" * 28 + b"\x02" * 300
    verified = service.dispatch("verify", {"images": images}, context)
    assert [image["name"] for image in verified["images"]] == ["boot.hex", "app.bin"]


def test_a_single_file_plan_lists_its_image(service, tmp_path):
    path = bin_file(tmp_path, "one.bin", b"\x05" * 8)
    plan = service.prepare({"kind": "program", "path": path, "base_address": 0})
    assert plan["sha256"] == hashlib.sha256(b"\x05" * 8).hexdigest() and plan["name"] == "one.bin"
    assert len(plan["images"]) == 1 and plan["segments"] == [{"address": 0, "length": 8, "image": 0}]


def test_overlapping_images_are_refused_with_every_overlap(service, tmp_path):
    first = hex_file(tmp_path, "first.hex", [(0, bytes(range(64))), (0x1000, b"\x03" * 16)])
    second = bin_file(tmp_path, "second.bin", bytes(range(32, 64)))  # Same bytes as first at 32-63.
    third = hex_file(tmp_path, "third.hex", [(0x1008, b"\x04" * 16)])
    images = [{"path": first}, {"path": second, "base_address": 32}, {"path": third}]
    with pytest.raises(ToolError) as raised:
        service.prepare({"kind": "program", "images": images})
    assert raised.value.code == "IMAGE_OVERLAP"
    assert raised.value.details["overlaps"] == [
        {"address": 32, "length": 32, "images": [0, 1], "identical": True},
        {"address": 0x1008, "length": 8, "images": [0, 2], "identical": False},
    ]
    assert "first.hex 与 second.bin" in str(raised.value) and "内容相同" in str(raised.value)
    assert "共 2 处重叠" in str(raised.value)


def test_inspect_reports_overlaps_without_a_connection(tmp_path):
    first = bin_file(tmp_path, "a.bin", b"\x01" * 16)
    second = bin_file(tmp_path, "b.bin", b"\x02" * 16)
    images = [{"path": first, "base_address": 0}, {"path": second, "base_address": 8}]
    result = OperationService(DemoBackend()).dispatch("inspect", {"images": images}, OperationContext())
    assert result["overlaps"] == [{"address": 8, "length": 8, "images": [0, 1], "identical": False}]
    assert result["size"] == 32 and len(result["segments"]) == 2


@pytest.mark.parametrize(
    "params,message",
    [
        ({"images": []}, "1 到 16"),
        ({"images": [{"path": "x.hex"}] * 17}, "1 到 16"),
        ({"images": ["x.hex"]}, "文件路径"),
        ({"images": [{"path": "x.hex"}], "path": "y.hex"}, "二选一"),
        ({"images": [{"path": "x.hex"}], "base_address": 0}, "二选一"),
    ],
)
def test_image_lists_are_checked(service, params, message):
    with pytest.raises(ToolError, match=message):
        service.prepare({"kind": "program", **params})


def test_a_bin_image_needs_its_address(service, tmp_path):
    path = bin_file(tmp_path, "app.bin", b"\x01")
    with pytest.raises(ToolError, match="基地址"):
        service.prepare({"kind": "program", "images": [{"path": path}]})


def test_a_mismatch_says_where_and_what(service, context, tmp_path):
    path = bin_file(tmp_path, "firmware.bin", b"\xff\xaa")
    with pytest.raises(ToolError) as raised:
        service.dispatch("verify", {"path": path, "base_address": 0}, context)
    assert raised.value.code == "VERIFY_MISMATCH"
    assert raised.value.details == {"address": 1, "expected": 0xAA, "actual": 0xFF}
