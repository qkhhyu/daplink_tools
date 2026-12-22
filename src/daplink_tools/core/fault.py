"""Fault analysis of a core snapshot, its text report and snapshot files (docs/fault-api.md#分析).

``analyse(snapshot, elf)`` turns the raw values the worker read into a report: what kind of event it is,
the fault status bits, the exception stack frame, the call stack (core/unwind.py) and whether the ELF
matches the code on the chip. Every conclusion names the register and bit it rests on; the raw values stay
in the snapshot. No Qt and no target access: saved snapshots are analysed again without hardware.
"""

from __future__ import annotations

import base64
import json
import os
from datetime import datetime
from pathlib import Path

from .models import ToolError
from .unwind import exception_name, unwind

FORMAT = "daplink-tools/core-snapshot"
VERSION = 1
SUFFIX = ".snapshot.json"
INVALID = "SNAPSHOT_INVALID"
FAULT_EXCEPTIONS = {3, 4, 5, 6, 7}
BASELINE = {"ARMv6-M", "ARMv8-M Baseline"}  # No CFSR or HFSR: a HardFault is all there is.
HFSR_FORCED = 1 << 30

# (register, bit) -> (name, description). CFSR bits carry the name of their sub-register.
CFSR_BITS = {
    0: ("MMFSR.IACCVIOL", "取指违反 MPU"),
    1: ("MMFSR.DACCVIOL", "数据访问违反 MPU"),
    3: ("MMFSR.MUNSTKERR", "异常返回出栈时违反 MPU"),
    4: ("MMFSR.MSTKERR", "异常入栈时违反 MPU"),
    5: ("MMFSR.MLSPERR", "浮点惰性保存时违反 MPU"),
    7: ("MMFSR.MMARVALID", "MMFAR 有效"),
    8: ("BFSR.IBUSERR", "取指总线错误"),
    9: ("BFSR.PRECISERR", "精确数据总线错误"),
    10: ("BFSR.IMPRECISERR", "不精确数据总线错误"),
    11: ("BFSR.UNSTKERR", "异常返回出栈时总线错误"),
    12: ("BFSR.STKERR", "异常入栈时总线错误"),
    13: ("BFSR.LSPERR", "浮点惰性保存时总线错误"),
    15: ("BFSR.BFARVALID", "BFAR 有效"),
    16: ("UFSR.UNDEFINSTR", "未定义指令"),
    17: ("UFSR.INVSTATE", "非法状态（如跳转地址的 Thumb 位为 0）"),
    18: ("UFSR.INVPC", "非法的 EXC_RETURN"),
    19: ("UFSR.NOCP", "协处理器不可用（如未开启 FPU）"),
    20: ("UFSR.STKOF", "栈越过下限"),
    24: ("UFSR.UNALIGNED", "非对齐访问"),
    25: ("UFSR.DIVBYZERO", "整数除以零"),
}
HFSR_BITS = {1: ("VECTTBL", "取向量失败"), 30: ("FORCED", "由可配置故障升级"), 31: ("DEBUGEVT", "调试事件")}
SFSR_BITS = {
    0: ("INVEP", "非安全代码跳到无效的安全入口"),
    1: ("INVIS", "无效的完整性签名"),
    2: ("INVER", "无效的异常返回"),
    3: ("AUVIOL", "违反安全属性（SAU / IDAU）"),
    4: ("INVTRAN", "无效的安全状态切换"),
    5: ("LSPERR", "浮点惰性保存时违反安全属性"),
    6: ("SFARVALID", "SFAR 有效"),
    7: ("LSERR", "浮点惰性状态错误"),
}
DFSR_BITS = {
    0: ("HALTED", "被调试器暂停"),
    1: ("BKPT", "断点指令"),
    2: ("DWTTRAP", "数据观察点"),
    3: ("VCATCH", "向量捕获"),
    4: ("EXTERNAL", "外部调试请求"),
}
VALID_BITS = {"MMFSR.MMARVALID", "BFSR.BFARVALID", "SFARVALID"}
BIT_TEXT = {
    name: text for table in (CFSR_BITS, HFSR_BITS, SFSR_BITS, DFSR_BITS) for name, text in table.values()
}
SUBREGISTER_FAULT = {"MMFSR": "MemManage", "BFSR": "BusFault", "UFSR": "UsageFault"}
STOP_TEXT = {
    "return_address_invalid": "返回地址为 0、复位值或不在 ELF 的代码中，调用链到此结束",
    "no_cfi": "该地址没有 CFI（汇编函数、库没有调试信息，或地址不在 ELF 中）",
    "lr_unknown": "函数没有保存 LR，而 LR 的值已无法确定",
    "stack_not_captured": "需要的栈内容不在快照里：加大栈读取长度再试",
    "secure_boundary": "返回地址是 FNC_RETURN：调用者在安全侧，本期不继续",
    "loop": "同一个栈上 CFA 没有增大，栈可能已损坏",
    "depth_limit": "超过 64 帧",
    "no_registers": "没有内核寄存器（CPU 未暂停）",
    "lockup": "锁死时 PC 固定为锁死地址，不回溯",
    "no_elf": "没有 ELF：只有当前 PC",
}
UNREADABLE_TEXT = {"running": "CPU 未暂停", "secure": "调试连接没有安全权限", "error": "读取出错"}
KIND_TEXT = {"fault": "故障", "lockup": "锁死", "unknown": "无法判断", "none": "没有故障"}


def bits_of(value: int, table: dict) -> list[str]:
    return [name for bit, (name, _) in sorted(table.items()) if value >> bit & 1]


def bit_text(name: str) -> str:
    return BIT_TEXT.get(name, "")


def hex32(value) -> str:
    return f"0x{int(value) & 0xFFFFFFFF:08X}" if isinstance(value, int) else "—"


# --- analysis ----------------------------------------------------------------------------------------


def analyse(snapshot: dict, elf=None) -> dict:
    """The report of docs/fault-api.md#报告 for ``snapshot``; ``elf`` (core/elf.py) may be None."""
    registers = snapshot.get("registers") or {}
    system = snapshot.get("system") or {}
    core = snapshot.get("core") or {}
    unreadable = snapshot.get("unreadable") or {}
    elf_check = check_elf(snapshot, elf)
    trace = unwind(snapshot, elf)
    frame = trace["exception_frame"]

    if isinstance(registers.get("xpsr"), int):
        number = registers["xpsr"] & 0x1FF
    elif isinstance(system.get("icsr"), int):
        number = system["icsr"] & 0x1FF  # VECTACTIVE
    else:
        number = 0
    hfsr = system.get("hfsr") if isinstance(system.get("hfsr"), int) else 0
    exception = None
    if number:
        exception = {
            "number": number,
            "name": exception_name(number),
            "escalated": bool(number == 3 and hfsr & HFSR_FORCED),
        }

    faults, fault_addresses, notes = _fault_registers(snapshot, frame)
    mainline = core.get("architecture") not in BASELINE
    if snapshot.get("state_before") == "LOCKUP":
        kind = "lockup"
    elif any(entry["bits"] for entry in faults) or number in FAULT_EXCEPTIONS:
        kind = "fault"
    elif mainline and ({"cfsr", "hfsr"} & set(unreadable)):
        kind = "unknown"
    else:
        kind = "none"

    location = None
    if kind != "lockup":
        if frame is not None:
            location = _place(elf, frame["registers"]["pc"] & ~1)
        elif isinstance(registers.get("pc"), int):
            location = _place(elf, registers["pc"])
    instruction = None
    if location is not None and elf is not None and (elf_check or {}).get("match") != "no":
        instruction = disassemble(elf, location["address"])

    report = {
        "kind": kind,
        "exception": exception,
        "faults": faults,
        "fault_addresses": fault_addresses,
        "frame": frame,
        "location": location,
        "instruction": instruction,
        "backtrace": {"frames": trace["frames"], "stop": trace["stop"]},
        "elf": elf_check,
        "unreadable": _grouped(unreadable),
    }
    dfsr = system.get("dfsr")
    if isinstance(dfsr, int) and dfsr & 0x1F:
        report["debug"] = {"register": "DFSR", "value": dfsr, "bits": bits_of(dfsr, DFSR_BITS)}
    report["title"] = _title(report, faults)
    report["notes"] = notes + _notes(report, snapshot, elf, number)
    return report


def _fault_registers(snapshot: dict, frame: dict | None) -> tuple[list, list, list]:
    """The fault status registers with their set bits, the fault address registers, and notes on views.

    With the Security Extension, MMFSR, UFSR and MMFAR are banked: they come from the view of the security
    state the fault happened in (the exception frame's EXC_RETURN.S). BFSR, BFAR and HFSR are not banked.
    """
    system = snapshot.get("system") or {}
    system_ns = snapshot.get("system_ns")
    core = snapshot.get("core") or {}
    secure_extension = bool(core.get("security_extension"))
    faulting = (frame or {}).get("security") or snapshot.get("security_state")
    faults, addresses, notes = [], [], []
    cfsr = system.get("cfsr")
    banked_ns = (
        secure_extension
        and faulting == "nonsecure"
        and isinstance(system_ns, dict)
        and isinstance(system_ns.get("cfsr"), int)
    )
    if banked_ns:
        ns = system_ns["cfsr"]
        bits = [name for name in bits_of(ns, CFSR_BITS) if not name.startswith("BFSR.")]
        if bits:
            faults.append({"register": "CFSR_NS", "value": ns, "bits": bits})
        if isinstance(cfsr, int):
            bits = [name for name in bits_of(cfsr, CFSR_BITS) if name.startswith("BFSR.")]
            if bits:
                faults.append({"register": "CFSR", "value": cfsr, "bits": bits})
    elif isinstance(cfsr, int):
        bits = bits_of(cfsr, CFSR_BITS)
        if bits:
            faults.append({"register": "CFSR", "value": cfsr, "bits": bits})
        if (
            secure_extension
            and faulting == "secure"
            and snapshot.get("security_state") == "nonsecure"
            and not system_ns
        ):
            notes.append("调试连接只有非安全权限：CFSR 是非安全视图，安全状态的 MMFSR、UFSR、MMFAR 读不到。")
    for name, table in (("hfsr", HFSR_BITS), ("sfsr", SFSR_BITS)):
        value = system.get(name)
        if isinstance(value, int) and bits_of(value, table):
            faults.append({"register": name.upper(), "value": value, "bits": bits_of(value, table)})

    mmfar_view = system_ns if banked_ns else system
    mm_valid_source = system_ns.get("cfsr") if banked_ns else cfsr
    candidates = [
        ("MMFAR_NS" if banked_ns else "MMFAR", mmfar_view.get("mmfar"), mm_valid_source, 1 << 7),
        ("BFAR", system.get("bfar"), cfsr, 1 << 15),
        ("SFAR", system.get("sfar"), system.get("sfsr"), 1 << 6),
    ]
    for name, value, status, valid_bit in candidates:
        if not isinstance(value, int):
            continue
        valid = isinstance(status, int) and bool(status & valid_bit)
        if valid or value:
            addresses.append({"register": name, "value": value, "valid": valid})
    addresses.sort(key=lambda entry: not entry["valid"])  # Stable: valid ones first.
    return faults, addresses, notes


def _place(elf, address: int) -> dict:
    place = {"address": address, "function": None, "offset": None, "file": None, "line": None}
    if elf is not None:
        found = elf.function_at(address)
        if found:
            place["function"], place["offset"] = found[0], address - found[1]
        line = elf.line_at(address)
        if line:
            place["file"], place["line"] = line
    return place


def _grouped(unreadable: dict) -> list[dict]:
    groups: dict[str, list[str]] = {}
    for name, reason in unreadable.items():
        groups.setdefault(str(reason), []).append(name)
    return [{"reason": reason, "names": names} for reason, names in groups.items()]


def check_elf(snapshot: dict, elf) -> dict | None:
    """Compare the vectors and the code near the PC in the snapshot with the ELF's bytes there."""
    if elf is None:
        return None
    checked, difference = [], None
    memory = [item for item in snapshot.get("memory") or [] if isinstance(item, dict)]
    for role in ("vectors", "code"):
        for item in memory:
            if item.get("role") != role:
                continue
            try:
                address, data = int(item["address"]), base64.b64decode(item["data"])
            except (KeyError, TypeError, ValueError):
                continue
            expected = elf.content(address, len(data)) if data else None
            if expected is None:
                continue
            checked.append({"role": role, "address": address, "length": len(data)})
            if expected != data and difference is None:
                difference = address + next(i for i, (a, b) in enumerate(zip(expected, data)) if a != b)
    if not checked:
        return {"match": "unknown", "checked": []}
    if difference is not None:
        return {"match": "no", "address": difference, "checked": checked}
    return {"match": "yes", "checked": checked}


def disassemble(elf, address: int) -> dict | None:
    """The instruction at ``address`` from the ELF's bytes (Thumb, M-profile), or None."""
    try:
        import capstone
    except ImportError:
        return None
    data = elf.content(address, 4) or elf.content(address, 2)
    if not data:
        return None
    try:
        engine = capstone.Cs(capstone.CS_ARCH_ARM, capstone.CS_MODE_THUMB | capstone.CS_MODE_MCLASS)
        found = next(engine.disasm(data, address, 1), None)
    except Exception:
        return None
    if found is None:
        return None
    return {
        "address": address,
        "bytes": bytes(found.bytes).hex(),
        "text": f"{found.mnemonic} {found.op_str}".strip(),
    }


def _title(report: dict, faults: list) -> str:
    kind, exception = report["kind"], report["exception"]
    if kind == "lockup":
        return "CPU 锁死"
    if kind == "unknown":
        return "无法判断：故障寄存器读不到"
    if kind == "none":
        if report["location"] is None and report["backtrace"]["stop"] == {"reason": "no_registers"}:
            return "没有发现故障（CPU 未暂停，内核寄存器读不到）"
        return "没有故障"
    causes = [name for entry in faults for name in entry["bits"] if name not in VALID_BITS]
    name = exception["name"] if exception else "故障"
    if exception and exception["escalated"] and causes and "." in causes[0]:
        name = f"HardFault（由 {SUBREGISTER_FAULT.get(causes[0].split('.')[0], '可配置故障')} 升级）"
    return f"{name}：{bit_text(causes[0])}" if causes else name


def _notes(report: dict, snapshot: dict, elf, number: int) -> list[str]:
    notes = []
    exception, kind = report["exception"], report["kind"]
    if exception and exception["escalated"]:
        notes.append("HardFault 由可配置故障升级而来（HFSR.FORCED），原因见 CFSR。")
    if kind == "fault" and report["faults"] and number not in FAULT_EXCEPTIONS:
        notes.append(
            "故障位还在，但 CPU 不在故障处理中：可能是之前发生并已处理的故障，故障位要由软件写 1 清除。"
        )
    if any("BFSR.IMPRECISERR" in entry["bits"] for entry in report["faults"]):
        notes.append("不精确总线错误：栈帧中的 PC 可能在真正出错的指令之后。")
    for entry in report["fault_addresses"]:
        if not entry["valid"]:
            notes.append(f"{entry['register']} 的值 {hex32(entry['value'])} 无效（VALID 位为 0），只作参考。")
    check = report["elf"]
    if elf is None:
        notes.append("未加载 ELF：没有符号、行号和回溯。")
    elif check and check["match"] == "no":
        notes.append(f"ELF 与芯片中的内容在 {hex32(check['address'])} 不一致：符号、行号和回溯可能不可靠。")
    elif check and check["match"] == "unknown":
        notes.append("核对的地址不在 ELF 的加载内容中，无法确认 ELF 与芯片一致。")
    if snapshot.get("state_before") == "LOCKUP":
        notes.append(
            "锁死：PC 是固定的锁死地址，看不出锁死前执行到哪里；故障寄存器可能说明进入锁死前的故障。"
        )
    return notes


# --- text ----------------------------------------------------------------------------------------------


def place_text(place: dict | None) -> str:
    if not place:
        return "—"
    text = hex32(place["address"])
    if place.get("function"):
        offset = place.get("offset") or 0
        text += f"  {place['function']}" + (f"+0x{offset:X}" if offset else "")
    if place.get("file"):
        text += f"  {place['file']}:{place['line']}"
    return text


def basis_text(frame: dict) -> str:
    """Where a frame of the backtrace comes from, as in docs/fault-api.md#回溯."""
    basis = frame.get("basis") or {}
    kind = basis.get("kind")
    if kind == "current_pc":
        return "当前 PC"
    if kind == "exception_frame":
        return "异常栈帧中的 PC"
    if kind == "cfi":
        cfa = basis.get("cfa") or {}
        rule = f"CFA={str(cfa.get('register', '')).upper()}+{cfa.get('offset', 0)}"
        where = basis.get("return_address") or {}
        saved = f"LR 保存在 {hex32(where['saved_at'])}" if "saved_at" in where else "返回地址在 LR"
        return f"{basis.get('from') or '?'} 的 CFI：{rule}，{saved}"
    if kind == "exc_return":
        at = basis.get("frame_at")
        return "位于处理函数的 CFA" if at == "cfa" else f"位于 {str(at).upper()} 当前值处"
    return ""


def exception_text(frame: dict) -> str:
    """One line for an exception boundary of the backtrace."""
    parts = [f"EXC_RETURN {hex32(frame['exc_return'])}", frame["stack"]]
    if frame.get("security"):
        parts.append("安全" if frame["security"] == "secure" else "非安全")
    parts.append("基本栈帧" if frame["type"] == "basic" else "扩展栈帧（含浮点）")
    if frame.get("additional_state"):
        parts.append("含附加状态")
    if frame.get("padding"):
        parts.append("有对齐填充")
    at = (frame.get("basis") or {}).get("frame_at")
    where = "处理函数的 CFA" if at == "cfa" else str(at).upper()
    return f"{frame['exception']}：" + "，".join(parts) + f"，位于 {hex32(frame['address'])}（{where}）"


def stop_text(stop: dict | None) -> str:
    if not stop:
        return ""
    text = STOP_TEXT.get(stop.get("reason", ""), stop.get("reason", ""))
    details = []
    if stop.get("function"):
        details.append(f"停在 {stop['function']}")
    if isinstance(stop.get("address"), int):
        details.append(f"地址 {hex32(stop['address'])}")
    return text + (f"（{'，'.join(details)}）" if details else "")


def report_text(report: dict, snapshot: dict, elf_name: str = "") -> str:
    """The exported text report (docs/fault-api.md#报告)."""
    core = snapshot.get("core") or {}
    probe = snapshot.get("probe") or {}
    lines = [f"故障报告：{report.get('title', '')}", ""]
    lines.append(f"时间：{snapshot.get('time', '')}")
    lines.append(
        f"目标：{snapshot.get('target', '')} · 探针：{probe.get('probe_type', '')} {probe.get('probe_id', '')}"
    )
    features = [core.get("name", ""), core.get("architecture", "")]
    features += ["安全扩展"] * bool(core.get("security_extension")) + ["FPU"] * bool(core.get("fpu"))
    lines.append("内核：" + " · ".join(part for part in features if part))
    halted = "暂停后读取" if snapshot.get("halted") else "未暂停"
    security = snapshot.get("security_state")
    lines.append(
        f"CPU：读取前 {snapshot.get('state_before', '')}，{halted}，读取后 {snapshot.get('state_after', '')}"
        + (f" · 安全状态 {security}" if security else "")
    )
    check = report.get("elf")
    if check is None:
        lines.append("ELF：未加载")
    else:
        ranges = "、".join(f"{c['role']} {hex32(c['address'])} {c['length']} 字节" for c in check["checked"])
        verdict = {"yes": "一致", "no": f"不一致（{hex32(check.get('address'))}）", "unknown": "无法核对"}[
            check["match"]
        ]
        lines.append(f"ELF：{elf_name or '已加载'} · {verdict}" + (f"（核对 {ranges}）" if ranges else ""))

    lines += ["", "结论", f"  种类：{KIND_TEXT.get(report['kind'], report['kind'])}"]
    exception = report.get("exception")
    if exception:
        lines.append(
            f"  异常：{exception['number']} {exception['name']}"
            + ("（由可配置故障升级）" if exception["escalated"] else "")
        )
    lines.append(f"  位置：{place_text(report.get('location'))}")
    instruction = report.get("instruction")
    if instruction:
        lines.append(f"  指令：{instruction['text']}（{instruction['bytes']}）")
    for note in report.get("notes") or []:
        lines.append(f"  说明：{note}")

    if report["faults"] or report["fault_addresses"] or report.get("debug"):
        lines += ["", "故障寄存器"]
        for entry in report["faults"] + ([report["debug"]] if report.get("debug") else []):
            lines.append(f"  {entry['register']} = {hex32(entry['value'])}")
            lines += [f"    {name:<18} {bit_text(name)}" for name in entry["bits"]]
        for entry in report["fault_addresses"]:
            lines.append(
                f"  {entry['register']} = {hex32(entry['value'])}" + ("" if entry["valid"] else "（无效）")
            )

    frame = report.get("frame")
    if frame:
        lines += ["", "异常栈帧"]
        lines.append(
            f"  {frame['stack']}"
            + (f" · {frame['security']}" if frame.get("security") else "")
            + f" · {'基本' if frame['type'] == 'basic' else '扩展'}栈帧 · EXC_RETURN {hex32(frame['exc_return'])}"
            + f" · 地址 {hex32(frame['address'])} · 被打断时 SP {hex32(frame['sp_before'])}"
        )
        lines.append("  " + "  ".join(f"{name} {hex32(value)}" for name, value in frame["registers"].items()))

    lines += ["", "回溯"]
    for item in report["backtrace"]["frames"]:
        if item["kind"] == "exception":
            lines.append(f"  #{item['index']:<2} ── {exception_text(item)}")
        else:
            lines.append(
                f"  #{item['index']:<2} {place_text({**item, 'address': item['pc']})}    {basis_text(item)}"
            )
    stop = report["backtrace"].get("stop")
    if stop:
        lines.append(f"  停止：{stop_text(stop)}")

    if report.get("unreadable"):
        lines += ["", "读不到的寄存器"]
        for group in report["unreadable"]:
            lines.append(
                f"  {UNREADABLE_TEXT.get(group['reason'], group['reason'])}：{'、'.join(group['names'])}"
            )
        for name, message in (snapshot.get("errors") or {}).items():
            lines.append(f"  {name}：{message}")

    lines += ["", "内核寄存器"]
    lines += _value_lines(snapshot.get("registers") or {})
    lines += ["", "系统寄存器"]
    lines += _value_lines({name.upper(): value for name, value in (snapshot.get("system") or {}).items()})
    if snapshot.get("system_ns"):
        lines += ["", "系统寄存器（非安全视图）"]
        lines += _value_lines({name.upper(): value for name, value in snapshot["system_ns"].items()})
    return "\n".join(lines) + "\n"


def _value_lines(values: dict, per_line: int = 4) -> list[str]:
    cells = [f"{name:<10} {hex32(value)}" for name, value in values.items()]
    return ["  " + "   ".join(cells[i : i + per_line]) for i in range(0, len(cells), per_line)]


# --- snapshot files (docs/fault-api.md#快照文件) ----------------------------------------------------------


def snapshot_name(created: datetime) -> str:
    return created.strftime("snapshot-%Y%m%d-%H%M%S")


def unique_path(folder: str | Path, name: str) -> Path:
    """``folder/name.snapshot.json``, or name-2, name-3, … when taken."""
    folder = Path(folder)
    candidate, number = folder / f"{name}{SUFFIX}", 1
    while candidate.exists():
        number += 1
        candidate = folder / f"{name}-{number}{SUFFIX}"
    return candidate


def save_snapshot(path: str | Path, snapshot: dict, elf=None) -> Path:
    """Write ``snapshot`` with the ELF it was analysed with (name and SHA-256, or null)."""
    path = Path(path)
    content = dict(snapshot)
    content["elf"] = {"name": elf.name, "sha256": elf.sha256} if elf is not None else None
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(content, ensure_ascii=False, indent=1)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes((text + "\n").encode("utf-8"))
    os.replace(temporary, path)
    return path


def load_snapshot(path: str | Path) -> dict:
    """Read a snapshot file; SNAPSHOT_INVALID when it is not one of ours or of an unknown version."""
    path = Path(path)

    def invalid(message: str) -> ToolError:
        return ToolError(message, code=INVALID, details={"path": str(path)})

    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except OSError as exc:
        raise invalid(f"无法读取快照文件：{exc.strerror or exc}") from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise invalid("不是快照文件（JSON 无法解析）") from exc
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise invalid("不是本工具的快照文件")
    if data.get("version") != VERSION:
        raise invalid(f"不支持的快照版本：{data.get('version')}")
    for key, kind in (("registers", dict), ("system", dict), ("unreadable", dict), ("memory", list)):
        if key in data and not isinstance(data[key], kind):
            raise invalid(f"快照文件已损坏：{key} 的格式不对")
    for key, value in (data.get("registers") or {}).items():
        if not isinstance(value, int) or isinstance(value, bool):
            raise invalid(f"快照文件已损坏：寄存器 {key} 不是整数")
    return data
