"""The call stack of a core snapshot, from the ELF's call frame information (docs/fault-api.md#回溯).

Only CFI decides: a return address is read where the CFI says the function saved it (from the stack bytes
in the snapshot), or taken from LR while LR still holds it. Values on the stack that merely look like code
addresses are never used. No Qt and no target access, so a saved snapshot unwinds the same way later.
"""

from __future__ import annotations

import base64
import struct

EXC_RETURN_MIN = 0xFFFFFF80
FNC_RETURN = {0xFEFFFFFE, 0xFEFFFFFF}
INVALID_RETURN = {0, 0xFFFFFFFF}
MAX_FRAMES = 64
SP, LR, PC = 13, 14, 15
CALLEE_SAVED = range(4, 12)
ADDITIONAL_STATE = 40  # Integrity signature, reserved word, R4–R11
BASIC_FRAME, EXTENDED_FRAME, EXTENDED_FRAME_TS = 0x20, 0x68, 0xA8
FPCCR_TS = 1 << 26
XPSR_PADDING = 1 << 9
FRAME_REGISTERS = ("r0", "r1", "r2", "r3", "r12", "lr", "pc", "xpsr")
EXCEPTIONS = {
    1: "Reset",
    2: "NMI",
    3: "HardFault",
    4: "MemManage",
    5: "BusFault",
    6: "UsageFault",
    7: "SecureFault",
    11: "SVCall",
    12: "DebugMonitor",
    14: "PendSV",
    15: "SysTick",
}


def exception_name(number: int) -> str:
    if number >= 16:
        return f"IRQ {number - 16}"
    return EXCEPTIONS.get(number, f"Exception {number}")


def register_name(number: int) -> str:
    return {SP: "sp", LR: "lr", PC: "pc"}.get(number, f"r{number}")


def is_exc_return(value: int) -> bool:
    return value >= EXC_RETURN_MIN and not value & 0x2


class StackBytes:
    """The stack contents a snapshot captured, read a word at a time (little-endian, as Cortex-M)."""

    def __init__(self, snapshot: dict):
        self.blocks = []
        for item in snapshot.get("memory") or []:
            if isinstance(item, dict) and item.get("role") == "stack":
                try:
                    self.blocks.append((int(item["address"]), base64.b64decode(item["data"])))
                except (KeyError, TypeError, ValueError):
                    continue

    def word(self, address: int) -> int | None:
        for start, data in self.blocks:
            if start <= address and address + 4 <= start + len(data):
                return struct.unpack_from("<I", data, address - start)[0]
        return None


class _Context:
    """One frame's registers while walking: what is known of them, and whether LR still holds a value."""

    def __init__(self, pc: int, lookup: int, values: dict, lr_valid: bool, basis: dict, stack, number: int):
        self.pc, self.lookup, self.values, self.lr_valid = pc, lookup, values, lr_valid
        self.basis, self.stack, self.number = basis, stack, number


def unwind(snapshot: dict, elf) -> dict:
    """``{"frames", "stop", "exception_frame"}`` for ``snapshot``; ``elf`` may be None.

    ``exception_frame`` is the first exception stack frame (the report's ``frame``) or None. Without an
    ELF there is only frame 0, by address, and the exception frame is found only when it does not depend on
    the handler's CFA (on PSP, or on the stack of the other security state).
    """
    registers = snapshot.get("registers") or {}
    out: dict = {"frames": [], "stop": None, "exception_frame": None}
    if snapshot.get("state_before") == "LOCKUP":
        out["stop"] = {"reason": "lockup"}
        return out
    if not all(isinstance(registers.get(name), int) for name in ("pc", "sp", "lr", "xpsr")):
        out["stop"] = {"reason": "no_registers"}
        return out
    walker = _Walker(snapshot, elf, out)
    if elf is None:
        walker.without_elf()
    else:
        walker.walk()
    return out


class _Walker:
    def __init__(self, snapshot: dict, elf, out: dict):
        self.snapshot, self.elf, self.out = snapshot, elf, out
        self.frames: list[dict] = out["frames"]
        self.registers = snapshot.get("registers") or {}
        core = snapshot.get("core") or {}
        self.secure_extension = bool(core.get("security_extension"))
        self.current = snapshot.get("security_state") if self.secure_extension else None
        self.fpccr = int((snapshot.get("system") or {}).get("fpccr") or 0)
        self.memory = StackBytes(snapshot)
        self.last_cfa: dict = {}

    # --- the first frame ----------------------------------------------------------------------------

    def _start(self) -> _Context:
        r = self.registers
        values = {number: r[f"r{number}"] for number in range(13) if isinstance(r.get(f"r{number}"), int)}
        values.update({SP: r["sp"], LR: r["lr"], PC: r["pc"]})
        number = r["xpsr"] & 0x1FF
        # Handler mode always runs on MSP; thread mode on the stack CONTROL.SPSEL selects.
        on_psp = not number and bool(int(r.get("control") or 0) & 0x2)
        stack = ("PSP" if on_psp else "MSP", self.current)
        return _Context(r["pc"], r["pc"], values, True, {"kind": "current_pc"}, stack, number)

    def without_elf(self) -> None:
        context = self._start()
        self.frames.append(self._function(context, None))
        self.out["stop"] = {"reason": "no_elf"}
        lr = context.values[LR]
        if is_exc_return(lr):
            # Found only when the frame is not at the handler's CFA, which needs the ELF.
            self._exception(lr, None, context, "", record=False)

    # --- walking ------------------------------------------------------------------------------------

    def walk(self) -> None:
        context = self._start()
        while context is not None:
            context = self._step(context)

    def _stop(self, reason: str, address: int | None = None, function: str | None = None) -> None:
        stop: dict = {"reason": reason}
        if address is not None:
            stop["address"] = address
        if function:
            stop["function"] = function
        self.out["stop"] = stop

    def _step(self, context: _Context) -> _Context | None:
        if len(self.frames) >= MAX_FRAMES:
            self._stop("depth_limit")
            return None
        found = self.elf.function_at(context.lookup)
        function = found[0] if found else None
        self.frames.append(self._function(context, found))
        cfi = self.elf.call_frame(context.lookup)
        if cfi is None or cfi["cfa"] is None or cfi["cfa"][0] not in context.values:
            self._stop("no_cfi", context.pc, function)
            return None
        register, offset = cfi["cfa"]
        cfa = (context.values[register] + offset) & 0xFFFFFFFF
        rule = cfi["rules"].get(cfi["ra"])
        if (rule is None or rule[0] == "same") and not context.lr_valid:
            # A function that keeps its return address in LR, reached as a caller: LR has moved on.
            self._stop("lr_unknown", None, function)
            return None
        previous = self.last_cfa.get(context.stack)
        if previous is not None and cfa <= previous:
            self._stop("loop", cfa, function)
            return None
        self.last_cfa[context.stack] = cfa

        if rule is not None and rule[0] == "offset":
            where = (cfa + rule[1]) & 0xFFFFFFFF
            ra = self.memory.word(where)
            if ra is None:
                self._stop("stack_not_captured", where, function)
                return None
            where_from = {"saved_at": where}
        elif rule is not None and rule[0] == "register" and rule[1] in context.values:
            ra, where_from = context.values[rule[1]], {"register": register_name(rule[1])}
        elif rule is None or rule[0] == "same":
            ra, where_from = context.values[LR], {"register": "lr"}
        else:
            self._stop("return_address_invalid", None, function)  # The CFI marks the outermost frame.
            return None

        values = {number: value for number, value in context.values.items() if number in CALLEE_SAVED}
        for number, saved in cfi["rules"].items():
            if number not in CALLEE_SAVED:
                continue
            if saved[0] == "offset":
                value = self.memory.word((cfa + saved[1]) & 0xFFFFFFFF)
                if value is None:
                    values.pop(number, None)
                else:
                    values[number] = value
            elif saved[0] in {"undefined", "unsupported"}:
                values.pop(number, None)
        values[SP] = cfa

        if is_exc_return(ra):
            return self._exception(ra, cfa, context, function or "", values=values)
        if ra in FNC_RETURN:
            self._stop("secure_boundary", ra, function)
            return None
        target = ra & ~1
        # The call is just before the return address, which may lie past the end of the code when the
        # caller never returns (Reset_Handler after main).
        if ra in INVALID_RETURN or not self.elf.is_code(target - 1):
            self._stop("return_address_invalid", ra, function)
            return None
        basis = {
            "kind": "cfi",
            "from": function,
            "cfa": {"register": register_name(register), "offset": offset},
            "return_address": where_from,
        }
        # The call instruction is just before the return address: look it up there.
        return _Context(target, target - 1, values, False, basis, context.stack, context.number)

    # --- an exception boundary ----------------------------------------------------------------------

    def _exception(
        self,
        exc_return: int,
        handler_cfa: int | None,
        context: _Context,
        handler: str,
        values: dict | None = None,
        record: bool = True,
    ) -> _Context | None:
        es, spsel, ftype, dcrs, secure = ((exc_return >> bit) & 1 for bit in (0, 2, 4, 5, 6))
        stack = "PSP" if spsel else "MSP"
        if self.secure_extension:
            security = "secure" if secure else "nonsecure"
            own = not spsel and secure == es
        else:
            security, own = None, not spsel
        if own:
            if handler_cfa is None:
                return None  # Without the ELF the handler's CFA is unknown.
            address, frame_at = handler_cfa, "cfa"
        else:
            frame_at = stack.lower()
            if security is not None and security != self.current:
                frame_at += "_s" if secure else "_ns"
            address = self.registers.get(frame_at)
            if not isinstance(address, int):
                if record:
                    self._stop("stack_not_captured", None, handler or None)
                return None
        additional = bool(self.secure_extension and secure and (not es or not dcrs))
        basic = address + (ADDITIONAL_STATE if additional else 0)
        words = [self.memory.word(basic + 4 * i) for i in range(len(FRAME_REGISTERS))]
        if None in words:
            if record:
                self._stop("stack_not_captured", basic + 4 * words.index(None), handler or None)
            return None
        stacked = dict(zip(FRAME_REGISTERS, words))
        if ftype:
            size = BASIC_FRAME
        elif self.secure_extension and secure and self.fpccr & FPCCR_TS:
            size = EXTENDED_FRAME_TS
        else:
            size = EXTENDED_FRAME
        padding = bool(stacked["xpsr"] & XPSR_PADDING)
        sp_before = (basic + size + (4 if padding else 0)) & 0xFFFFFFFF
        frame_type = "basic" if ftype else "extended"
        if self.out["exception_frame"] is None:
            self.out["exception_frame"] = {
                "stack": stack,
                "security": security,
                "type": frame_type,
                "exc_return": exc_return,
                "address": address,
                "additional_state": additional,
                "padding": padding,
                "sp_before": sp_before,
                "registers": stacked,
            }
        if not record:
            return None
        if len(self.frames) >= MAX_FRAMES:
            self._stop("depth_limit")
            return None
        self.frames.append(
            {
                "index": len(self.frames),
                "kind": "exception",
                "exception": exception_name(context.number),
                "exc_return": exc_return,
                "stack": stack,
                "security": security,
                "type": frame_type,
                "address": address,
                "additional_state": additional,
                "padding": padding,
                "basis": {"kind": "exc_return", "from": handler or None, "frame_at": frame_at},
            }
        )
        interrupted = {number: value for number, value in (values or {}).items() if number in CALLEE_SAVED}
        if additional:
            for offset, number in enumerate(CALLEE_SAVED):
                value = self.memory.word(address + 8 + 4 * offset)
                if value is not None:
                    interrupted[number] = value
        interrupted.update(
            {0: stacked["r0"], 1: stacked["r1"], 2: stacked["r2"], 3: stacked["r3"], 12: stacked["r12"]}
        )
        pc = stacked["pc"] & ~1
        interrupted.update({SP: sp_before, LR: stacked["lr"], PC: pc})
        return _Context(
            pc,
            pc,  # The interrupted instruction itself, not the one before it.
            interrupted,
            True,
            {"kind": "exception_frame"},
            (stack, security),
            stacked["xpsr"] & 0x1FF,
        )

    # --- frames -------------------------------------------------------------------------------------

    def _function(self, context: _Context, found) -> dict:
        frame = {
            "index": len(self.frames),
            "kind": "function",
            "pc": context.pc,
            "function": None,
            "offset": None,
            "file": None,
            "line": None,
            "basis": context.basis,
        }
        if found:
            frame["function"], frame["offset"] = found[0], context.pc - found[1]
        if self.elf is not None:
            line = self.elf.line_at(context.lookup)
            if line:
                frame["file"], frame["line"] = line
        return frame
