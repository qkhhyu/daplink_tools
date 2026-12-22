"""Fault analysis without hardware (docs/fault-api.md#测试与验收): the example's scenarios and built cases."""

import base64
import copy
import json
import struct
from pathlib import Path

import pytest

from daplink_tools.core.elf import load_elf
from daplink_tools.core.fault import (
    analyse,
    basis_text,
    load_snapshot,
    report_text,
    save_snapshot,
    snapshot_name,
    unique_path,
)
from daplink_tools.core.models import ToolError
from daplink_tools.core.unwind import unwind

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = json.loads((ROOT / "examples" / "fault-api.json").read_text(encoding="utf-8"))
SCENARIOS = EXAMPLE["core_snapshot"]["scenarios"]
COMPARED = (
    "kind",
    "exception",
    "faults",
    "fault_addresses",
    "frame",
    "location",
    "instruction",
    "backtrace",
    "elf",
    "unreadable",
)


@pytest.fixture(scope="module")
def elf():
    return load_elf(ROOT / "examples" / "sample-firmware" / "sample.elf")


def scenario(name: str) -> dict:
    return copy.deepcopy(SCENARIOS[name]["snapshot"])


def stack(snapshot: dict, address: int, words: list[int]) -> None:
    """Replace the captured stacks with ``words`` at ``address``."""
    data = struct.pack(f"<{len(words)}I", *words)
    snapshot["memory"] = [m for m in snapshot["memory"] if m["role"] != "stack"] + [
        {
            "role": "stack",
            "register": "msp",
            "address": address,
            "length": len(data),
            "data": base64.b64encode(data).decode(),
        }
    ]


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_reports_of_the_example_scenarios(elf, name):
    report = analyse(scenario(name), elf)
    for key in COMPARED:
        assert report[key] == SCENARIOS[name]["report"][key], key
    assert report["title"] and isinstance(report["notes"], list)


def test_lines_follow_the_statement_rows_like_gdb(elf):
    assert elf.line_at(0x40) == ("sample.c", 73)  # addr2line says 74: it ignores is_stmt.
    assert elf.function_at(0x53) == ("UsageFault_Handler", 0x52)
    assert elf.function_at(0x1000) is None and elf.line_at(0x1000) is None
    assert elf.call_frame(0x5A)["cfa"] == (13, 16)
    assert elf.content(0xF0, 4) is not None  # Across .rodata and the load copy of .data
    assert elf.is_code(0x40) and not elf.is_code(0xF0)


def test_without_an_elf_there_is_frame_zero_only(elf):
    report = analyse(scenario("usage_fault"), None)
    assert report["elf"] is None and report["instruction"] is None
    assert report["backtrace"]["stop"] == {"reason": "no_elf"}
    assert [f["pc"] for f in report["backtrace"]["frames"]] == [0x52]
    assert report["frame"] is None  # On MSP at the handler's CFA: needs the CFI.
    assert report["location"] == {
        "address": 0x52,
        "function": None,
        "offset": None,
        "file": None,
        "line": None,
    }
    # On PSP the frame is found without the ELF.
    forced = analyse(scenario("forced_bus_fault"), None)
    assert forced["frame"] == SCENARIOS["forced_bus_fault"]["report"]["frame"]
    assert forced["location"]["address"] == 0x46


def test_a_different_elf_marks_the_check_and_hides_the_instruction(elf):
    snapshot = scenario("usage_fault")
    code = next(m for m in snapshot["memory"] if m["role"] == "code")
    data = bytearray(base64.b64decode(code["data"]))
    data[5] ^= 0xFF
    code["data"] = base64.b64encode(bytes(data)).decode()
    report = analyse(snapshot, elf)
    assert report["elf"]["match"] == "no" and report["elf"]["address"] == code["address"] + 5
    assert report["instruction"] is None
    assert any("不一致" in note for note in report["notes"])


def test_vectors_outside_the_elf_are_unknown(elf):
    snapshot = scenario("running")
    snapshot["memory"] = [dict(m, address=0x20000400) for m in snapshot["memory"] if m["role"] == "vectors"]
    assert analyse(snapshot, elf)["elf"] == {"match": "unknown", "checked": []}


# --- exception frames ------------------------------------------------------------------------------

BASE_SP = 0x2003FF00


def handler_snapshot(
    exc_return: int, frame_words: list[int], *, frame_at: int = BASE_SP, security="secure", **extra
):
    """UsageFault_Handler (CFA = SP + 0) with LR = ``exc_return`` and a frame at ``frame_at``."""
    snapshot = scenario("usage_fault")
    registers = snapshot["registers"]
    registers.update(sp=BASE_SP, msp=BASE_SP, msp_s=BASE_SP, lr=exc_return, pc=0x52)
    registers.update(extra)
    snapshot["security_state"] = security
    words = {}
    for i, word in enumerate(frame_words):
        words[frame_at + 4 * i] = word
    low = min(words)
    data = [words.get(low + 4 * i, 0) for i in range((max(words) - low) // 4 + 1)]
    stack(snapshot, low, data)
    return snapshot


# r0–r3, r12, lr (0x6D: in sensor_update), pc (0x40: scale), xpsr
FRAME = [1, 2, 3, 4, 12, 0x6D, 0x40, 0x01000000]


def test_an_extended_frame_with_padding(elf):
    words = FRAME[:7] + [0x01000200] + [0] * 18  # FType 0: S0–S15, FPSCR, reserved
    report = analyse(handler_snapshot(0xFFFFFFE9, words), elf)
    frame = report["frame"]
    assert frame["type"] == "extended" and frame["padding"]
    assert frame["sp_before"] == BASE_SP + 0x68 + 4
    assert report["backtrace"]["frames"][2]["function"] == "scale"


def test_ts_adds_s16_to_s31_on_the_secure_stack(elf):
    snapshot = handler_snapshot(0xFFFFFFE9, FRAME + [0] * 34)
    snapshot["system"]["fpccr"] |= 1 << 26
    assert analyse(snapshot, elf)["frame"]["sp_before"] == BASE_SP + 0xA8


@pytest.mark.parametrize(
    "exc_return, security, frame_at, name",
    [
        (0xFFFFFFD9, "secure", "cfa", "DCRS 为 0"),  # Secure handler, DCRS = 0: additional state first
        (0xFFFFFFF8, "nonsecure", "msp_s", "处理函数是非安全的"),  # ES = 0, frame on the Secure MSP
    ],
)
def test_additional_state_comes_before_the_basic_frame(elf, exc_return, security, frame_at, name):
    callee = list(range(0x40, 0x48))  # R4–R11 in the additional state
    words = [0xFEFA125B, 0] + callee + FRAME
    snapshot = handler_snapshot(exc_return, words, security=security)
    report = analyse(snapshot, elf)
    frame = report["frame"]
    assert frame["additional_state"], name
    assert frame["address"] == BASE_SP and frame["sp_before"] == BASE_SP + 40 + 0x20
    assert frame["registers"]["pc"] == 0x40
    assert report["backtrace"]["frames"][1]["basis"]["frame_at"] == frame_at


def test_a_frame_on_the_other_security_states_stack(elf):
    snapshot = handler_snapshot(0xFFFFFFBC, FRAME, frame_at=0x20001000, psp_ns=0x20001000)  # S = 0, PSP
    snapshot["memory"].append(
        {
            "role": "stack",
            "register": "psp_ns",
            "address": 0x20001000,
            "length": 32,
            "data": base64.b64encode(struct.pack("<8I", *FRAME)).decode(),
        }
    )
    frames = analyse(snapshot, elf)["backtrace"]["frames"]
    assert frames[1]["security"] == "nonsecure" and frames[1]["basis"]["frame_at"] == "psp_ns"


def test_the_banked_fault_status_comes_from_the_faulting_states_view(elf):
    snapshot = handler_snapshot(0xFFFFFFBC, FRAME, frame_at=0x20001000, psp_ns=0x20001000)
    snapshot["memory"].append(
        {
            "role": "stack",
            "address": 0x20001000,
            "length": 32,
            "data": base64.b64encode(struct.pack("<8I", *FRAME)).decode(),
        }
    )
    snapshot["system"]["cfsr"] = 1 << 9  # BFSR.PRECISERR, not banked
    snapshot["system_ns"]["cfsr"] = 1 << 25  # UFSR.DIVBYZERO in the Non-secure view
    faults = analyse(snapshot, elf)["faults"]
    assert {"register": "CFSR_NS", "value": 1 << 25, "bits": ["UFSR.DIVBYZERO"]} in faults
    assert {"register": "CFSR", "value": 1 << 9, "bits": ["BFSR.PRECISERR"]} in faults


def test_imprecise_bus_faults_are_flagged(elf):
    snapshot = scenario("forced_bus_fault")
    snapshot["system"]["cfsr"] = 1 << 10
    report = analyse(snapshot, elf)
    assert report["faults"][0]["bits"] == ["BFSR.IMPRECISERR"]
    assert any("不精确" in note for note in report["notes"])


# --- where unwinding stops -------------------------------------------------------------------------


def test_a_missing_stack_word_stops_with_its_address(elf):
    snapshot = scenario("usage_fault")
    entry = next(m for m in snapshot["memory"] if m["role"] == "stack")
    entry["data"] = base64.b64encode(base64.b64decode(entry["data"])[:40]).decode()
    entry["length"] = 40
    stop = unwind(snapshot, elf)["stop"]
    assert stop == {"reason": "stack_not_captured", "address": 0x2003FFDC, "function": "sensor_update"}


def test_fnc_return_is_the_secure_boundary(elf):
    snapshot = scenario("running")
    snapshot["registers"].update(pc=0x40, lr=0xFEFFFFFF)  # scale, called from the Non-secure side
    assert unwind(snapshot, elf)["stop"] == {
        "reason": "secure_boundary",
        "address": 0xFEFFFFFF,
        "function": "scale",
    }


class FlatFrames:
    """The sample ELF, but every function's CFI says: CFA = SP, return address saved at the CFA."""

    def __init__(self, elf):
        self.elf = elf

    def __getattr__(self, name):
        return getattr(self.elf, name)

    def call_frame(self, address):
        found = self.elf.call_frame(address)
        return found and {**found, "cfa": (13, 0), "rules": {14: ("offset", 0)}}


def test_a_cfa_that_does_not_grow_is_a_loop(elf):
    snapshot = scenario("running")
    stack(snapshot, snapshot["registers"]["sp"], [0x89, 0x89])  # app_step "returning" into itself
    assert unwind(snapshot, FlatFrames(elf))["stop"] == {
        "reason": "loop",
        "address": 0x2003FFE0,
        "function": "app_step",
    }


def test_an_address_without_cfi(elf):
    snapshot = scenario("running")
    snapshot["registers"]["pc"] = 0xEC  # .rodata
    report = analyse(snapshot, elf)
    assert report["backtrace"]["stop"] == {"reason": "no_cfi", "address": 0xEC}
    assert report["location"]["function"] is None


def test_a_caller_that_did_not_save_lr(elf):
    snapshot = scenario("running")
    # read_word (a leaf) "returns" into scale, also a leaf: there LR no longer holds scale's return address.
    snapshot["registers"].update(pc=0x46, lr=0x43)
    stop = unwind(snapshot, elf)["stop"]
    assert stop == {"reason": "lr_unknown", "function": "scale"}


def test_depth_is_limited(elf, monkeypatch):
    monkeypatch.setattr("daplink_tools.core.unwind.MAX_FRAMES", 2)
    assert unwind(scenario("running"), elf)["stop"] == {"reason": "depth_limit"}


def test_cores_without_the_security_extension(elf):
    snapshot = scenario("usage_fault")
    snapshot["core"].update(architecture="ARMv7-M", security_extension=False, name="Cortex-M4")
    for name in ("msp_s", "psp_s", "msp_ns", "psp_ns", "msplim_s", "psplim_s"):
        snapshot["registers"].pop(name)
    snapshot["security_state"] = None
    snapshot.pop("system_ns")
    report = analyse(snapshot, elf)
    assert report["frame"]["security"] is None and report["frame"]["stack"] == "MSP"
    assert [f.get("function") for f in report["backtrace"]["frames"]][2] == "scale"

    baseline = scenario("forced_bus_fault")
    baseline["core"].update(architecture="ARMv6-M", security_extension=False, fpu=False, name="Cortex-M0+")
    for name in ("cfsr", "hfsr", "mmfar", "bfar", "afsr", "sfsr", "sfar", "fpccr"):
        baseline["system"].pop(name)
    baseline.pop("system_ns")
    report = analyse(baseline, elf)
    assert report["kind"] == "fault" and report["faults"] == [] and report["exception"]["name"] == "HardFault"
    assert report["exception"]["escalated"] is False


def test_stale_fault_bits_outside_a_handler_are_explained(elf):
    snapshot = scenario("running")
    snapshot["system"]["cfsr"] = 1 << 25
    report = analyse(snapshot, elf)
    assert report["kind"] == "fault" and report["exception"] is None
    assert any("之前发生并已处理" in note for note in report["notes"])


def test_unreadable_fault_status_cannot_be_judged(elf):
    snapshot = scenario("running")
    for name in ("cfsr", "hfsr"):
        snapshot["system"].pop(name)
        snapshot["unreadable"][name] = "error"
    assert analyse(snapshot, elf)["kind"] == "unknown"


# --- text and files ------------------------------------------------------------------------------------


def test_the_text_report_has_every_part(elf):
    snapshot = scenario("usage_fault")
    text = report_text(analyse(snapshot, elf), snapshot, "sample.elf")
    for part in (
        "UsageFault：整数除以零",
        "UFSR.DIVBYZERO",
        "异常栈帧",
        "回溯",
        "sensor_update+0x14",
        "sdiv r0, r0, r1",
        "内核寄存器",
        "非安全视图",
    ):
        assert part in text
    frame = analyse(snapshot, elf)["backtrace"]["frames"][4]
    assert basis_text(frame) == "sensor_update 的 CFI：CFA=SP+16，LR 保存在 0x2003FFDC"


def test_snapshot_files_round_trip(tmp_path, elf):
    snapshot = scenario("usage_fault")
    path = unique_path(tmp_path, snapshot_name(__import__("datetime").datetime(2026, 12, 21, 10, 15, 2)))
    assert path.name == "snapshot-20261221-101502.snapshot.json"
    save_snapshot(path, snapshot, elf)
    loaded = load_snapshot(path)
    assert loaded["elf"] == {"name": "sample.elf", "sha256": elf.sha256}
    assert {k: v for k, v in loaded.items() if k != "elf"} == snapshot
    assert (
        unique_path(tmp_path, "snapshot-20261221-101502").name == "snapshot-20261221-101502-2.snapshot.json"
    )


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        b"[]",
        b'{"format": "other", "version": 1}',
        b'{"format": "daplink-tools/core-snapshot", "version": 2}',
        b'{"format": "daplink-tools/core-snapshot", "version": 1, "registers": {"pc": "x"}}',
    ],
)
def test_other_files_are_not_snapshots(tmp_path, content):
    path = tmp_path / "x.snapshot.json"
    path.write_bytes(content)
    with pytest.raises(ToolError) as caught:
        load_snapshot(path)
    assert caught.value.code == "SNAPSHOT_INVALID" and caught.value.details == {"path": str(path)}
