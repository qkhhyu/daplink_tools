"""A stand-in for the OpenOCD program, for simulation mode and tests (docs/debug-api.md#模拟).

    python -m daplink_tools.backends.openocd_sim --sim-scenario NAME [OpenOCD arguments]

It takes the command line the OpenOCD backend builds (-s, -f, -c), prints its log in OpenOCD's format,
serves the part of OpenOCD's Tcl RPC this tool uses and, after ``gdb port N``, a GDB port
(backends/demo_gdb.py). The target is the simulated one of demo mode (backends/demo.py), attached without
halting, so memory holds the same data as in demo mode. It never touches hardware and never stands in for
an installed OpenOCD.
"""

from __future__ import annotations

import fnmatch
import os
import re
import sys
import threading
import time

from daplink_tools.backends.demo import DEMO_PROBES, DemoBackend
from daplink_tools.backends.demo_gdb import DemoGdbTarget, MiniGdbServer, listen_socket
from daplink_tools.backends.openocd_process import tcl_join, tcl_split
from daplink_tools.core.errors import ToolError
from daplink_tools.core.models import ConnectionConfig

SCENARIOS = {
    "normal": "正常启动；目标配置没有 flash bank",
    "flash_bank": "正常启动；RRAM 有一个 flash bank，可以烧录和擦除",
    "legacy": "正常启动；没有 read_memory、write_memory、get_reg、dump_image、load_image，只能用 mdw、mww、reg",
    "no_probe": "找不到指定序列号的探针，启动失败",
    "busy": "探针被其它程序占用，启动失败",
    "target_fail": "探针正常，连接目标失败，启动失败",
    "no_target": "启动成功，但目标没有应答（未上电）",
    "hang": "初始化不结束，不打开 Tcl 端口",
    "stubborn": "正常启动；忽略 shutdown 命令",
}
VERSION = "Open On-Chip Debugger 0.12.0 (simulated) [daplink_tools.backends.openocd_sim]"
BANNER = (
    VERSION,
    "Licensed under GNU GPL v2",
    "For bug reports, read",
    "\thttp://openocd.org/doc/doxygen/bugs.html",
)
SERIAL = DEMO_PROBES["cmsisdap"][0]
TARGET = "nrf54l.cpu"
SECTOR = 4096
FLASH_BANK = (0x00000000, 0x0017D000)  # The RRAM of the simulated nRF54L15, in the flash_bank scenario
# Registers of the simulated core beyond those demo mode answers: ID_PFR1 (Security Extension), MVFR0
# (single-precision FPU) and DSCSR (current domain Secure).
EXTRA_REGISTERS = {0xE000ED44: 0x00000230, 0xE000EF40: 0x10110021, 0xE000EE08: 0x00010000}
LEGACY_MISSING = {"read_memory", "write_memory", "get_reg", "dump_image", "load_image"}
# Commands OpenOCD registers only at init, and the ones a target object (nrf54l.cpu …) also offers.
TARGET_COMMANDS = {
    "halt",
    "resume",
    "reset",
    "poll",
    "read_memory",
    "write_memory",
    "mdw",
    "mdh",
    "mdb",
    "mww",
    "mwh",
    "mwb",
    "reg",
    "get_reg",
    "dump_image",
    "load_image",
    "flash write_image",
    "flash erase_address",
}
OBJECT_COMMANDS = {
    "curstate",
    "arp_poll",
    "read_memory",
    "write_memory",
    "get_reg",
    "mdw",
    "mdh",
    "mdb",
    "mww",
    "mwh",
    "mwb",
}
_BACKSLASH = {"n": "\n", "t": "\t", "r": "\r", "\n": " "}


class TclError(Exception):
    pass


class _Exit(Exception):
    def __init__(self, code: int, reply: bool = True):
        super().__init__(code)
        self.code, self.reply = code, reply


class _Output:
    def __init__(self):
        self._lock = threading.Lock()

    def line(self, text: str) -> None:
        with self._lock:
            try:
                sys.stdout.write(text + "\n")
                sys.stdout.flush()
            except (OSError, ValueError):
                pass


def _int(text: str) -> int:
    try:
        return int(str(text).strip(), 0)
    except ValueError:
        raise TclError(f'expected integer but got "{text}"') from None


def _brace_end(script: str, index: int) -> int:
    depth = 0
    while index < len(script):
        char = script[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    raise TclError("missing close-brace")


def _bracket_end(script: str, index: int) -> int:
    depth = 0
    while index < len(script):
        char = script[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            index = _brace_end(script, index) + 1
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    raise TclError("missing close-bracket")


class _Interp:
    """The Tcl of OpenOCD's Tcl port, cut down to what the backend, its console and the tests send."""

    def __init__(self, invoke):
        self.invoke = invoke
        self.vars: dict[str, str] = {}

    def eval(self, script: str) -> str:
        result, index = "", 0
        while index < len(script):
            words, index = self._command(script, index)
            if words:
                result = self.invoke(self, words)
        return result

    def _command(self, script: str, index: int) -> tuple[list[str], int]:
        words: list[str] = []
        while index < len(script):
            char = script[index]
            if char in " \t\r":
                index += 1
            elif char in "\n;":
                index += 1
                if words:
                    break
            elif char == "#" and not words:
                while index < len(script) and script[index] != "\n":
                    index += 1
            elif char == "\\" and script[index + 1 : index + 2] == "\n":
                index += 2
            elif char == "{":
                end = _brace_end(script, index)
                words.append(script[index + 1 : end])
                index = end + 1
            elif char == '"':
                word, index = self._substitute(script, index + 1, quoted=True)
                words.append(word)
                index += 1
            else:
                word, index = self._substitute(script, index, quoted=False)
                words.append(word)
        return words, index

    def _substitute(self, script: str, index: int, quoted: bool) -> tuple[str, int]:
        out = []
        while index < len(script):
            char = script[index]
            if quoted and char == '"':
                return "".join(out), index
            if not quoted and char in " \t\r\n;":
                return "".join(out), index
            if char == "\\" and index + 1 < len(script):
                out.append(_BACKSLASH.get(script[index + 1], script[index + 1]))
                index += 2
            elif char == "$":
                value, index = self._variable(script, index)
                out.append(value)
            elif char == "[":
                end = _bracket_end(script, index)
                out.append(self.eval(script[index + 1 : end]))
                index = end + 1
            else:
                out.append(char)
                index += 1
        if quoted:
            raise TclError('missing "')
        return "".join(out), index

    def _variable(self, script: str, index: int) -> tuple[str, int]:
        start = index + 1
        if script[start : start + 1] == "{":
            end = script.find("}", start)
            if end < 0:
                raise TclError("missing close-brace for variable name")
            name, index = script[start + 1 : end], end + 1
        else:
            match = re.match(r"(?:::)?\w+(?:::\w+)*", script[start:])
            if match is None:
                return "$", start
            name, index = match.group(0), start + len(match.group(0))
        key = name[2:] if name.startswith("::") else name
        if key not in self.vars:
            raise TclError(f'can\'t read "{name}": no such variable')
        return self.vars[key], index


def _md_lines(address: int, values: list[int], size: int) -> str:
    per_line = 32 // size
    lines = []
    for index in range(0, len(values), per_line):
        chunk = values[index : index + per_line]
        lines.append(
            f"0x{address + index * size:08x}: " + " ".join(f"{value:0{size * 2}x}" for value in chunk) + " "
        )
    return "\n".join(lines)


class Simulator:
    def __init__(self, scenario: str, out: _Output):
        self.scenario, self.out = scenario, out
        self.lock = threading.RLock()
        self.interp = _Interp(self.invoke)
        self.backend = DemoBackend("mixed")
        self.initialized = self.noinit = False
        self.serial: str | None = None
        self.khz = 1000
        self.bind = "localhost"
        self.tcl_port: str = "6666"
        self.telnet_port: str = "4444"
        self.gdb_port: str = "3333"
        self.files: list[str] = []
        self.gdb: MiniGdbServer | None = None
        self.exit_event = threading.Event()
        self.exit_code = 0
        self._listener = None
        self.commands = {
            "set": self._set,
            "catch": self._catch,
            "format": self._format,
            "list": lambda interp, args: tcl_join(args),
            "string": self._string,
            "info": self._info,
            "capture": lambda interp, args: interp.eval(self._one(args, "capture command")),
            "echo": self._echo,
            "sleep": self._sleep,
            "version": lambda interp, args: VERSION,
            "shutdown": self._shutdown,
            "sim_exit": self._sim_exit,
            "sim_flood": self._sim_flood,
            "init": self._init,
            "noinit": self._noinit,
            "target": self._target,
            "targets": self._targets,
            "transport select": lambda interp, args: "swd",
            "adapter speed": self._adapter_speed,
            "adapter serial": self._adapter_serial,
            "bindto": self._config("bind"),
            "tcl port": self._config("tcl_port"),
            "telnet port": self._config("telnet_port"),
            "gdb port": self._config("gdb_port"),
            "halt": self._halt,
            "resume": self._resume,
            "reset": self._reset,
            "poll": self._poll,
            "curstate": self._curstate,
            "arp_poll": self._curstate,
            "read_memory": self._read_memory,
            "write_memory": self._write_memory,
            "mdw": self._md(4),
            "mdh": self._md(2),
            "mdb": self._md(1),
            "mww": self._mw(4),
            "mwh": self._mw(2),
            "mwb": self._mw(1),
            "reg": self._reg,
            "get_reg": self._get_reg,
            "dump_image": self._dump_image,
            "load_image": self._load_image,
            "flash banks": self._flash_banks,
            "flash write_image": self._flash_write_image,
            "flash erase_address": self._flash_erase_address,
        }
        if scenario == "legacy":
            for name in LEGACY_MISSING:
                del self.commands[name]

    # --- running ---------------------------------------------------------------------------------------

    def run(self, steps: list[tuple[str, str]]) -> int:
        try:
            for kind, value in steps:
                if kind == "file":
                    if os.path.isabs(value) and not os.path.isfile(value):
                        self.out.line(f"Error: Can't find {value}")
                        return 1
                    self.files.append(value)
                elif kind == "command":
                    try:
                        with self.lock:
                            self.interp.eval(value)
                    except TclError as exc:
                        self.out.line(f"Error: {exc}")
                        return 1
            if not self.initialized and not self.noinit:
                with self.lock:
                    self._init(self.interp, [])
            self._serve_tcl()
        except _Exit as exc:
            self._finish(exc.code)
            return exc.code
        self.exit_event.wait()
        return self.exit_code

    def _finish(self, code: int) -> None:
        self.exit_code = code
        if self.gdb is not None:
            self.gdb.stop()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
        self.exit_event.set()

    def _serve_tcl(self) -> None:
        if self.tcl_port == "disabled":
            self.out.line("Info : tcl server disabled")
        else:
            port = _int(self.tcl_port)
            address = "127.0.0.1" if self.bind in ("localhost", "127.0.0.1") else self.bind
            try:
                self._listener = listen_socket(address, port)
            except OSError:
                self.out.line(f"Error: couldn't bind tcl to socket on port {port}: Address already in use")
                raise _Exit(1) from None
            self.out.line(f"Info : Listening on port {port} for tcl connections")
            threading.Thread(target=self._accept, args=(port,), name="sim-tcl", daemon=True).start()
        if self.telnet_port == "disabled":
            self.out.line("Info : telnet server disabled")
        else:
            self.out.line(f"Info : Listening on port {self.telnet_port} for telnet connections")

    def _accept(self, port: int) -> None:
        while not self.exit_event.is_set():
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            self.out.line(f"Info : accepting 'tcl' connection on tcp/{port}")
            threading.Thread(
                target=self._client, args=(connection,), name="sim-tcl-client", daemon=True
            ).start()

    def _client(self, connection) -> None:
        buffer = b""
        try:
            while True:
                data = connection.recv(65536)
                if not data:
                    break
                buffer += data
                while b"\x1a" in buffer:
                    request, _, buffer = buffer.partition(b"\x1a")
                    try:
                        with self.lock:
                            try:
                                result = self.interp.eval(request.decode("utf-8", "replace"))
                            except TclError as exc:
                                result = str(exc)
                    except _Exit as exc:
                        # Like OpenOCD: shutdown ends the request with an empty reply, even inside catch.
                        if exc.reply:
                            connection.sendall(b"\x1a")
                        self._finish(exc.code)
                        return
                    if result:
                        self.out.line(result)  # OpenOCD repeats every Tcl result in its log.
                    connection.sendall(result.encode("utf-8") + b"\x1a")
        except OSError:
            pass
        finally:
            try:
                connection.close()
            except OSError:
                pass
        self.out.line("Info : dropped 'tcl' connection")

    def _rtt(self) -> None:
        while not self.exit_event.wait(0.02):
            with self.lock:
                try:
                    self.backend.rtt_tick()
                except Exception:
                    pass

    # --- dispatch --------------------------------------------------------------------------------------

    def invoke(self, interp: _Interp, words: list[str]) -> str:
        name, args = words[0], words[1:]
        if name == TARGET and self.initialized:
            if not args or args[0] not in OBJECT_COMMANDS or args[0] not in self.commands:
                raise TclError(f'{TARGET}: unknown command "{args[0] if args else ""}"')
            name, args = args[0], args[1:]
        elif len(words) > 1 and f"{words[0]} {words[1]}" in self.commands:
            name, args = f"{words[0]} {words[1]}", words[2:]
        elif name in OBJECT_COMMANDS - TARGET_COMMANDS:
            name = ""  # Only on a target object
        handler = self.commands.get(name)
        if handler is None or (name in TARGET_COMMANDS and not self.initialized):
            raise TclError(f'invalid command name "{words[0]}"')
        return handler(interp, args)

    def _names(self) -> list[str]:
        names = [name for name in self.commands if self.initialized or name not in TARGET_COMMANDS]
        names = [name for name in names if name not in OBJECT_COMMANDS - TARGET_COMMANDS]
        return names + ([TARGET] if self.initialized else [])

    @staticmethod
    def _one(args: list[str], usage: str) -> str:
        if len(args) != 1:
            raise TclError(f'wrong # args: should be "{usage}"')
        return args[0]

    # --- Tcl ------------------------------------------------------------------------------------------

    def _set(self, interp: _Interp, args: list[str]) -> str:
        if len(args) == 2:
            interp.vars[args[0]] = args[1]
            return args[1]
        if len(args) == 1 and args[0] in interp.vars:
            return interp.vars[args[0]]
        if len(args) == 1:
            raise TclError(f'can\'t read "{args[0]}": no such variable')
        raise TclError('wrong # args: should be "set varName ?newValue?"')

    def _catch(self, interp: _Interp, args: list[str]) -> str:
        if not 1 <= len(args) <= 2:
            raise TclError('wrong # args: should be "catch script ?resultVarName?"')
        try:
            result, code = interp.eval(args[0]), 0
        except TclError as exc:
            result, code = str(exc), 1
        if len(args) == 2:
            interp.vars[args[1]] = result
        return str(code)

    def _format(self, interp: _Interp, args: list[str]) -> str:
        if not args:
            raise TclError('wrong # args: should be "format formatString ?arg ...?"')
        values, converted = list(args[1:]), []

        def spec(match: re.Match) -> str:
            flags, kind = match.group(1), match.group(2)
            if kind == "%":
                return "%%"
            if not values:
                raise TclError("not enough arguments for all format specifiers")
            value = values.pop(0)
            if kind in "dioxXuc":
                converted.append(_int(value))
                kind = "d" if kind in "iu" else kind
            else:
                converted.append(value)
            return "%" + flags + kind

        template = re.sub(r"%([-+ 0#]*\d*(?:\.\d+)?)([a-zA-Z%])", spec, args[0])
        try:
            return template % tuple(converted)
        except (TypeError, ValueError) as exc:
            raise TclError(f"bad format string: {exc}") from None

    def _string(self, interp: _Interp, args: list[str]) -> str:
        if len(args) == 3 and args[0] == "map":
            items = tcl_split(args[1])
            pairs = list(zip(items[0::2], items[1::2]))
            text, out, index = args[2], [], 0
            while index < len(text):
                for key, value in pairs:
                    if key and text.startswith(key, index):
                        out.append(value)
                        index += len(key)
                        break
                else:
                    out.append(text[index])
                    index += 1
            return "".join(out)
        if len(args) == 2 and args[0] == "length":
            return str(len(args[1]))
        raise TclError('unknown or ambiguous subcommand: must be "string length" or "string map"')

    def _info(self, interp: _Interp, args: list[str]) -> str:
        if args[:1] == ["commands"] and len(args) <= 2:
            pattern = args[1] if len(args) == 2 else "*"
            return tcl_join(name for name in self._names() if fnmatch.fnmatchcase(name, pattern))
        raise TclError('unknown or ambiguous subcommand: must be "info commands"')

    def _echo(self, interp: _Interp, args: list[str]) -> str:
        self.out.line(" ".join(args))
        return ""

    def _sleep(self, interp: _Interp, args: list[str]) -> str:
        time.sleep(min(_int(self._one(args, "sleep milliseconds")), 10_000) / 1000)
        return ""

    def _shutdown(self, interp: _Interp, args: list[str]) -> str:
        if self.scenario == "stubborn":
            self.out.line("Info : shutdown ignored (simulation)")
            return ""
        self.out.line("shutdown command invoked")
        raise _Exit(0)

    def _sim_exit(self, interp: _Interp, args: list[str]) -> str:
        code = _int(self._one(args, "sim_exit code"))
        self.out.line(f"Error: simulated exit {code}")
        raise _Exit(code, reply=False)

    def _sim_flood(self, interp: _Interp, args: list[str]) -> str:
        for index in range(_int(self._one(args, "sim_flood count"))):
            self.out.line(f"Info : simulated output line {index}")
        return ""

    # --- configuration and init ------------------------------------------------------------------------

    def _config(self, attribute: str):
        name = attribute.replace("_", " ") if attribute != "bind" else "bindto"

        def handler(interp: _Interp, args: list[str]) -> str:
            if not args:
                return str(getattr(self, attribute))
            if self.initialized:
                raise TclError(f"The '{name}' command must be used before 'init'.")
            setattr(self, attribute, args[0])
            return ""

        return handler

    def _adapter_speed(self, interp: _Interp, args: list[str]) -> str:
        if args:
            self.khz = _int(args[0])
            return f"adapter speed: {self.khz} kHz" if self.initialized else ""
        return f"adapter speed: {self.khz} kHz"

    def _adapter_serial(self, interp: _Interp, args: list[str]) -> str:
        if self.initialized:
            raise TclError("The 'adapter serial' command must be used before 'init'.")
        self.serial = self._one(args, "adapter serial serial_string")
        return ""

    def _noinit(self, interp: _Interp, args: list[str]) -> str:
        self.noinit = True
        return ""

    def _init(self, interp: _Interp, args: list[str]) -> str:
        if self.initialized:
            return ""
        out = self.out.line
        if self.scenario == "hang":
            out("Info : CMSIS-DAP: SWD supported")
            threading.Event().wait()
        if self.scenario == "busy":
            out("Error: could not open device 0x0d28:0x0204: Access denied (insufficient permissions)")
            out("Error: unable to find a matching CMSIS-DAP device")
            raise _Exit(1)
        if self.scenario == "no_probe" or self.serial not in (None, SERIAL):
            out("Error: unable to find a matching CMSIS-DAP device")
            raise _Exit(1)
        out(f"Info : Using CMSIS-DAPv2 interface with VID:PID=0x0d28:0x0204, serial={SERIAL}")
        out("Info : CMSIS-DAP: SWD supported")
        out("Info : CMSIS-DAP: Atomic commands supported")
        out("Info : CMSIS-DAP: FW Version = 2.1.0")
        out("Info : CMSIS-DAP: Interface Initialised (SWD)")
        out("Info : CMSIS-DAP: Interface ready")
        out(f"Info : clock speed {self.khz} kHz")
        if self.scenario == "target_fail":
            out("Error: Error connecting DP: cannot read IDR")
            out(f"Error: [{TARGET}] DP initialisation failed")
            raise _Exit(1)
        if self.scenario == "no_target":
            out("Error: Error connecting DP: cannot read IDR")
        else:
            out("Info : SWD DPIDR 0x6ba02477")
            out(f"Info : [{TARGET}] Cortex-M33 r1p0 processor detected")
            out(f"Info : [{TARGET}] target has 8 breakpoints, 4 watchpoints")
            out(f"Info : [{TARGET}] Examination succeed")
        self.backend.connect(ConnectionConfig(probe_id=SERIAL))
        self.initialized = True
        if self.gdb_port != "disabled":
            port = _int(self.gdb_port)
            out(f"Info : starting gdb server for {TARGET} on {port}")
            try:
                self.gdb = MiniGdbServer(
                    DemoGdbTarget(self.backend),
                    port,
                    local_only=self.bind in ("localhost", "127.0.0.1"),
                    on_log=out,
                    lock=self.lock,
                )
            except OSError:
                out(f"Error: couldn't bind gdb to socket on port {port}: Address already in use")
                raise _Exit(1) from None
            self.gdb.start()
        threading.Thread(target=self._rtt, name="sim-rtt", daemon=True).start()
        return ""

    # --- target ----------------------------------------------------------------------------------------

    def _examined(self) -> None:
        if self.scenario == "no_target":
            raise TclError("Target not examined yet")

    def _state(self) -> str:
        return "unknown" if self.scenario == "no_target" else self.backend.state.lower()

    def _target(self, interp: _Interp, args: list[str]) -> str:
        if args in (["current"], ["names"]):
            return TARGET
        raise TclError('wrong # args: should be "target current" or "target names"')

    def _targets(self, interp: _Interp, args: list[str]) -> str:
        return (
            "    TargetName         Type       Endian TapName            State       \n"
            "--  ------------------ ---------- ------ ------------------ ------------\n"
            f" 0* {TARGET:<18} cortex_m   little {TARGET + '.dap':<18} {self._state()}"
        )

    def _curstate(self, interp: _Interp, args: list[str]) -> str:
        return self._state()

    def _poll(self, interp: _Interp, args: list[str]) -> str:
        return f"background polling: on\nTAP: {TARGET}.dap (enabled)\ntarget state: {self._state()}"

    def _halted(self) -> None:
        xpsr, pc, msp = self.backend.read_core_registers(["xpsr", "pc", "msp"])
        self.out.line(f"[{TARGET}] halted due to debug-request, current mode: Thread ")
        self.out.line(f"xPSR: 0x{xpsr:08x} pc: 0x{pc:08x} msp: 0x{msp:08x}")

    def _halt(self, interp: _Interp, args: list[str]) -> str:
        self._examined()
        running = self.backend.state != "HALTED"
        self.backend.halt()
        if running:
            self._halted()
        return ""

    def _resume(self, interp: _Interp, args: list[str]) -> str:
        self._examined()
        if self.backend.state != "HALTED":
            raise TclError(f"[{TARGET}] target not halted")
        self.backend.control("resume", "default")
        return ""

    def _reset(self, interp: _Interp, args: list[str]) -> str:
        self._examined()
        mode = args[0] if args else "run"
        if mode not in ("run", "halt", "init"):
            raise TclError(f'invalid reset mode "{mode}"')
        self.backend.control("reset" if mode == "run" else "reset_halt", "default")
        if mode != "run":
            self._halted()
        return ""

    # --- memory ----------------------------------------------------------------------------------------

    def _values(self, address: int, width: int, count: int) -> list[int]:
        self._examined()
        size = width // 8
        if width not in (8, 16, 32):
            raise TclError(f"invalid width {width}")
        if address % size:
            raise TclError(f"address 0x{address:08x} is not aligned to {size} bytes")
        try:
            data = self.backend.read(address, size * count)
        except ToolError:
            data = None
        if data is not None:
            return [
                int.from_bytes(data[index : index + size], "little") for index in range(0, len(data), size)
            ]
        values = []
        for index in range(count):
            where = address + index * size
            word = where & ~3
            if word in EXTRA_REGISTERS:
                values.append((EXTRA_REGISTERS[word] >> ((where - word) * 8)) & ((1 << width) - 1))
                continue
            try:
                values.append(self.backend.read_mmio(where, width))
            except ToolError:
                raise TclError(f"Failed to read memory at 0x{where:08x}") from None
        return values

    def _store(self, address: int, data: bytes) -> None:
        """Memory writes reach RAM only: RRAM and UICR need the flash commands, as on the real chip."""
        self._examined()
        if not any(
            region.kind == "ram" and region.start <= address and address + len(data) <= region.end
            for region in self.backend.regions()
        ):
            raise TclError(f"Failed to write memory at 0x{address:08x}")
        self.backend.write_ram(address, data)

    def _read_memory(self, interp: _Interp, args: list[str]) -> str:
        if len(args) not in (3, 4):
            raise TclError("wrong # args: should be \"read_memory address width count ['phys']\"")
        values = self._values(_int(args[0]), _int(args[1]), _int(args[2]))
        return " ".join(f"0x{value:x}" for value in values)

    def _write_memory(self, interp: _Interp, args: list[str]) -> str:
        if len(args) not in (3, 4):
            raise TclError("wrong # args: should be \"write_memory address width data ['phys']\"")
        address, width = _int(args[0]), _int(args[1])
        if width not in (8, 16, 32):
            raise TclError(f"invalid width {width}")
        size = width // 8
        if address % size:
            raise TclError(f"address 0x{address:08x} is not aligned to {size} bytes")
        values = [_int(value) & ((1 << width) - 1) for value in tcl_split(args[2])]
        self._store(address, b"".join(value.to_bytes(size, "little") for value in values))
        return ""

    def _md(self, size: int):
        def handler(interp: _Interp, args: list[str]) -> str:
            if not 1 <= len(args) <= 2:
                raise TclError("wrong # args: should be \"md['bhwd'] address [count]\"")
            address = _int(args[0])
            values = self._values(address, size * 8, _int(args[1]) if len(args) == 2 else 1)
            return _md_lines(address, values, size)

        return handler

    def _mw(self, size: int):
        def handler(interp: _Interp, args: list[str]) -> str:
            if not 2 <= len(args) <= 3:
                raise TclError("wrong # args: should be \"mw['bhwd'] address value [count]\"")
            address, value = _int(args[0]), _int(args[1]) & ((1 << (size * 8)) - 1)
            count = _int(args[2]) if len(args) == 3 else 1
            self._store(address, value.to_bytes(size, "little") * count)
            return ""

        return handler

    def _registers(self, names: list[str]) -> list[int]:
        self._examined()
        try:
            return self.backend.read_core_registers(
                [name.lower() if name == "xPSR" else name for name in names]
            )
        except ToolError as exc:
            if self.backend.state != "HALTED":
                raise TclError(f"[{TARGET}] Target not halted") from None
            raise TclError(f"register not found: {exc}") from None

    def _reg(self, interp: _Interp, args: list[str]) -> str:
        if len(args) > 1:
            raise TclError("the simulation cannot write registers")
        if args:
            (value,) = self._registers(args)
            return f"{args[0]} (/32): 0x{value:08x}"
        names = ["r0", "r1", "r2", "r3", "r4", "r5", "r6", "r7", "r8", "r9", "r10", "r11", "r12"]
        names += ["sp", "lr", "pc", "xPSR", "msp", "psp", "primask", "basepri", "faultmask", "control"]
        values = self._registers(names)
        lines = ["===== arm v7m registers"]
        lines += [
            f"({index}) {name} (/32): 0x{value:08x}" for index, (name, value) in enumerate(zip(names, values))
        ]
        return "\n".join(lines)

    def _get_reg(self, interp: _Interp, args: list[str]) -> str:
        args = [arg for arg in args if arg != "-force"]
        names = tcl_split(self._one(args, "get_reg ?-force? list"))
        values = self._registers(names)
        return " ".join(f"{name} 0x{value:08x}" for name, value in zip(names, values))

    def _dump_image(self, interp: _Interp, args: list[str]) -> str:
        if len(args) != 3:
            raise TclError('wrong # args: should be "dump_image filename address size"')
        path, address, size = args[0], _int(args[1]), _int(args[2])
        data = bytes(self._values(address, 8, size))
        try:
            with open(path, "wb") as file:
                file.write(data)
        except OSError as exc:
            raise TclError(f"couldn't open {path}: {exc}") from None
        return f"dumped {size} bytes in 0.001000s (simulated)"

    def _image(self, path: str) -> bytes:
        try:
            with open(path, "rb") as file:
                return file.read()
        except OSError as exc:
            raise TclError(f"couldn't open {path}: {exc}") from None

    def _load_image(self, interp: _Interp, args: list[str]) -> str:
        if not 1 <= len(args) <= 3:
            raise TclError('wrong # args: should be "load_image filename [address [type]]"')
        if len(args) == 3 and args[2] != "bin":
            raise TclError(f"the simulation loads only bin images, not {args[2]}")
        data = self._image(args[0])
        address = _int(args[1]) if len(args) > 1 else 0
        self._store(address, data)
        return (
            f"{len(data)} bytes written at address 0x{address:08x}\ndownloaded {len(data)} bytes in 0.001000s"
        )

    # --- flash -----------------------------------------------------------------------------------------

    def _covered(self, address: int, length: int) -> bool:
        start, size = FLASH_BANK
        return self.scenario == "flash_bank" and start <= address and address + length <= start + size

    def _flash_banks(self, interp: _Interp, args: list[str]) -> str:
        if self.scenario != "flash_bank":
            return ""
        start, size = FLASH_BANK
        return f"#0 : nrf54l.rram (sim) at 0x{start:08x}, size 0x{size:08x}, buswidth 1, chipwidth 1"

    def _flash_ready(self, address: int, length: int) -> None:
        self._examined()
        if not self._covered(address, length):
            raise TclError(f"no flash bank found for address 0x{address:08x}")
        if self.backend.state != "HALTED":
            raise TclError(f"[{TARGET}] Target not halted")

    def _erase(self, address: int, length: int) -> None:
        first = address // SECTOR * SECTOR
        last = -(-(address + length) // SECTOR) * SECTOR
        self.backend.write_ram(first, b"\xff" * (last - first))

    def _flash_write_image(self, interp: _Interp, args: list[str]) -> str:
        args, erase = list(args), False
        while args and args[0] in ("erase", "unlock"):
            erase = args.pop(0) == "erase" or erase
        if not 1 <= len(args) <= 3:
            raise TclError(
                'wrong # args: should be "flash write_image [erase] [unlock] filename [offset [type]]"'
            )
        if len(args) == 3 and args[2] != "bin":
            raise TclError(f"the simulation writes only bin images, not {args[2]}")
        data = self._image(args[0])
        offset = _int(args[1]) if len(args) > 1 else 0
        self._flash_ready(offset, len(data))
        if erase:
            self._erase(offset, len(data))
        self.backend.write_ram(offset, data)
        prefix = "auto erase enabled\n" if erase else ""
        return f"{prefix}wrote {len(data)} bytes from file {args[0]} in 0.001000s (simulated)"

    def _flash_erase_address(self, interp: _Interp, args: list[str]) -> str:
        args, pad = list(args), False
        while args and args[0] in ("pad", "unlock"):
            pad = args.pop(0) == "pad" or pad
        if len(args) != 2:
            raise TclError('wrong # args: should be "flash erase_address [pad] [unlock] address length"')
        address, length = _int(args[0]), _int(args[1])
        if not pad and (address % SECTOR or length % SECTOR):
            raise TclError(
                f"address range 0x{address:08x} .. 0x{address + length - 1:08x} is not sector-aligned"
            )
        self._flash_ready(address, length)
        self._erase(address, length)
        return f"erased address 0x{address:08x} (length {length}) in 0.001000s (simulated)"


_VALUE_OPTIONS = {"--sim-scenario", "-s", "--search", "-f", "--file", "-c", "--command", "-l", "--log_output"}


def _arguments(argv: list[str]) -> tuple[str, list[tuple[str, str]], bool]:
    scenario, steps, version = "normal", [], False
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument in ("--version", "-v"):
            version, index = True, index + 1
            continue
        if argument.startswith("-d"):
            index += 1
            continue
        if argument in _VALUE_OPTIONS:
            if index + 1 >= len(argv):
                raise ValueError(f"option '{argument}' requires an argument")
            value = argv[index + 1]
            if argument == "--sim-scenario":
                scenario = value
            elif argument in ("-f", "--file"):
                steps.append(("file", value))
            elif argument in ("-c", "--command"):
                steps.append(("command", value))
            index += 2
            continue
        raise ValueError(f"unrecognized option '{argument}'")
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown simulation scenario '{scenario}' (known: {', '.join(SCENARIOS)})")
    return scenario, steps, version


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    out = _Output()
    try:
        scenario, steps, version = _arguments(argv)
    except ValueError as exc:
        out.line(f"Error: {exc}")
        return 1
    for line in BANNER:
        out.line(line)
    if version:
        return 0
    out.line("Info : simulated OpenOCD of daplink_tools; no hardware is accessed")
    return Simulator(scenario, out).run(steps)


if __name__ == "__main__":
    raise SystemExit(main())
