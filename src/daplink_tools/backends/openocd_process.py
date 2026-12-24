"""Finding, starting, talking to and stopping one OpenOCD process (docs/debug-api.md#进程生命周期).

The process runs without a window, its standard output and error merged and read line by line. On Windows
it is put in a job object that ends it when the job handle closes, so OpenOCD never outlives the worker.
Commands go over OpenOCD's Tcl port, where a request and its reply each end with \\x1a; every command is
wrapped in ``catch`` so its return code and result come back separately. No Qt or pyOCD imports.
"""

from __future__ import annotations

import collections
import functools
import glob
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from daplink_tools.backends.demo_gdb import listen_socket, utc_timestamp
from daplink_tools.core.errors import ToolError
from daplink_tools.core.probes import BUSY, DRIVER_UNAVAILABLE, NOT_FOUND, TARGET_CONNECT_FAILED
from daplink_tools.paths import tool_root

START_FAILED = "OPENOCD_START_FAILED"
COMMAND_FAILED = "OPENOCD_COMMAND_FAILED"
GDB_PORT_IN_USE = "GDB_PORT_IN_USE"
MIN_VERSION = (0, 12, 0)
VERSION_PATTERN = re.compile(r"Open On-Chip Debugger\s+v?(\d+\.\d+\.\d+)")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

OUTPUT_LINES = 1000  # Lines kept for error reports.
TAIL_LINES = 40  # Lines an error or an exit report carries.
BATCH_LINES = 200  # At most this many lines per output batch; older ones are counted as dropped.
BATCH_INTERVAL = 0.1

# OpenOCD repeats the result of every Tcl request in its log. Results of this tool's requests start with
# this mark and are left out of the output; ``wrap`` also keeps each of them on one line.
REPLY_MARK = "#rpc# "
_ESCAPE_OUTPUT = r" [string map [list \\ \\\\ \n \\n \r \\r] $__rpc_out]"
_TCL_SPECIAL = set('\\$[]{}";# ')

# Start failures, recognised from OpenOCD's output (lower case). Busy is checked before "not found":
# OpenOCD reports a probe it could not open and then that no matching probe was found.
BUSY_TEXT = ("resource busy", "access denied", "already in use", "in use by another", "used by another")
NOT_FOUND_TEXT = (
    "unable to find a matching cmsis-dap device",
    "unable to find a cmsis-dap device",
    "no cmsis-dap device found",
)
TARGET_TEXT = (
    "error connecting dp",
    "cannot read idr",
    "dp initialisation failed",
    "dp initialization failed",
    "swd ack not ok",
    "examination failed",
    "could not initialize the debug port",
)
GDB_BIND = re.compile(r"couldn't bind gdb to socket on port (\d+)", re.IGNORECASE)
TCL_BIND = re.compile(r"couldn't bind tcl to socket", re.IGNORECASE)


# --- the program ---------------------------------------------------------------------------------------


def find_executable(explicit: str = "") -> str:
    """The OpenOCD program to run, or "" when there is none.

    An explicit path (from the local settings) is used as given and never replaced by another program;
    otherwise the one that comes with the tool (``bundled_candidates``), then PATH, then
    ``C:\\Program Files*\\OpenOCD*\\bin`` and the xPack install folders.
    """
    explicit = (explicit or "").strip()
    if explicit:
        return os.path.abspath(explicit) if os.path.isfile(explicit) else ""
    bundled = next((path for path in bundled_candidates() if os.path.isfile(path)), "")
    if bundled:
        return os.path.abspath(bundled)
    found = shutil.which("openocd")
    if found:
        return os.path.abspath(found)
    return next((path for path in _install_candidates() if os.path.isfile(path)), "")


def bundled_candidates() -> list[str]:
    """OpenOCD that comes with the tool: an ``openocd`` folder beside the program (put there by hand), then
    the copy inside the portable executable (scripts/build_exe.py, docs/packaging.md)."""
    name = "openocd.exe" if sys.platform == "win32" else "openocd"
    folders = [tool_root() / "openocd"]
    inside = getattr(sys, "_MEIPASS", None)
    if inside:
        folders.append(Path(inside) / "openocd")
    return [str(folder / "bin" / name) for folder in folders]


def bundled(executable: str) -> bool:
    """Whether ``executable`` is the copy inside the portable executable (shown as such, not its
    temporary folder)."""
    inside = getattr(sys, "_MEIPASS", None)
    if not inside or not executable:
        return False

    def key(path: str) -> str:
        return os.path.normcase(os.path.abspath(path))

    try:
        return os.path.commonpath([key(executable), key(inside)]) == key(inside)
    except ValueError:  # Another drive
        return False


def _install_candidates() -> list[str]:
    if sys.platform != "win32":
        return []
    roots = []
    for name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(name)
        if value and value not in roots:
            roots.append(value)
    patterns = [os.path.join(root, "OpenOCD*", "bin", "openocd.exe") for root in roots]
    patterns.append(os.path.join("C:\\Program Files*", "OpenOCD*", "bin", "openocd.exe"))
    for name in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(name)
        if base:
            patterns.append(
                os.path.join(
                    base, "xPacks", "@xpack-dev-tools", "openocd", "*", ".content", "bin", "openocd.exe"
                )
            )
            patterns.append(os.path.join(base, "xPacks", "openocd", "*", "bin", "openocd.exe"))
    found: list[str] = []
    for pattern in patterns:
        for path in sorted(glob.glob(pattern), reverse=True):  # The newest release folder first
            if path not in found:
                found.append(path)
    return found


_versions: dict[tuple[str, float], str] = {}
_versions_lock = threading.Lock()


def version_tuple(version: str) -> tuple[int, ...]:
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", version or "")
    return tuple(int(part) for part in match.groups()) if match else ()


def _driver_error(message: str, executable: str, state: str, **extra) -> ToolError:
    return ToolError(
        message,
        code=DRIVER_UNAVAILABLE,
        details={"backend": "openocd", "driver_state": state, "executable": executable, **extra},
    )


def executable_version(path: str, timeout: float = 3.0) -> str:
    """``0.12.0`` from ``openocd --version``; remembered per path and modification time."""
    try:
        key = (os.path.abspath(path), os.path.getmtime(path))
    except OSError as exc:
        raise _driver_error(f"找不到 OpenOCD 程序：{path}", path, "missing_dependency") from exc
    with _versions_lock:
        if key in _versions:
            return _versions[key]
    try:
        done = subprocess.run(
            [path, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise _driver_error(f"OpenOCD 在 {timeout:g} 秒内没有报告版本：{path}", path, "load_failed") from exc
    except OSError as exc:
        raise _driver_error(f"无法运行 OpenOCD：{exc}", path, "load_failed") from exc
    text = done.stdout.decode("utf-8", "replace")
    match = VERSION_PATTERN.search(text)
    if done.returncode != 0 or match is None:
        raise _driver_error(
            f"无法识别 OpenOCD 的版本（退出码 {done.returncode}）：{path}",
            path,
            "load_failed",
            output=text.splitlines()[-TAIL_LINES:],
        )
    with _versions_lock:
        _versions[key] = match.group(1)
    return match.group(1)


def scripts_dir(executable: str) -> str | None:
    """OpenOCD's own script folder next to the program: ``../share/openocd/scripts`` (xPack: ``../openocd/scripts``)."""
    if not executable:
        return None
    folder = os.path.dirname(os.path.abspath(executable))
    for parts in (("..", "share", "openocd", "scripts"), ("..", "openocd", "scripts")):
        path = os.path.normpath(os.path.join(folder, *parts))
        if os.path.isdir(path):
            return path
    return None


def free_port() -> int:
    """A local TCP port nothing listens on right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def port_available(port: int, address: str = "127.0.0.1") -> bool:
    """Whether a server could listen on ``port`` now (checked by binding it exclusively and letting go)."""
    try:
        listen_socket(address, port).close()
    except OSError:
        return False
    return True


# --- Tcl -------------------------------------------------------------------------------------------------


def tcl_word(text: str) -> str:
    """``text`` as one Tcl word whose value is exactly ``text``: nothing in it is substituted or split."""
    if not text:
        return '""'
    out = []
    for char in text:
        if char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif char in _TCL_SPECIAL:
            out.append("\\" + char)
        else:
            out.append(char)
    return "".join(out)


def wrap(command: str) -> str:
    """The request that runs ``command`` and answers ``#rpc# <return code> <result on one line>``."""
    return f'format "{REPLY_MARK}%d %s" [catch {tcl_word(command)} __rpc_out]{_ESCAPE_OUTPUT}'


def parse_reply(reply: str) -> tuple[int, str]:
    """Return code and result of a ``wrap`` request; a reply without the mark is an error as it stands."""
    if not reply.startswith(REPLY_MARK):
        return 1, reply
    code, _, result = reply[len(REPLY_MARK) :].partition(" ")
    try:
        number = int(code)
    except ValueError:
        return 1, reply
    out, index = [], 0
    while index < len(result):
        char = result[index]
        if char == "\\" and index + 1 < len(result):
            following = result[index + 1]
            out.append({"n": "\n", "r": "\r", "\\": "\\"}.get(following, "\\" + following))
            index += 2
        else:
            out.append(char)
            index += 1
    return number, "".join(out)


_BACKSLASH = {"n": "\n", "r": "\r", "t": "\t"}


def tcl_split(text: str) -> list[str]:
    """The elements of a Tcl list (braces, quotes and backslashes as Tcl reads them)."""
    items: list[str] = []
    index, length = 0, len(text)
    while True:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            return items
        if text[index] == "{":
            depth, end = 1, index + 1
            while end < length and depth:
                if text[end] == "\\":
                    end += 2
                    continue
                depth += {"{": 1, "}": -1}.get(text[end], 0)
                end += 1
            if depth:
                raise ValueError("unbalanced braces in Tcl list")
            items.append(text[index + 1 : end - 1])
            index = end
            continue
        quoted = text[index] == '"'
        end = index + 1 if quoted else index
        out = []
        while end < length and (text[end] != '"' if quoted else not text[end].isspace()):
            if text[end] == "\\" and end + 1 < length:
                out.append(_BACKSLASH.get(text[end + 1], text[end + 1]))
                end += 2
            else:
                out.append(text[end])
                end += 1
        items.append("".join(out))
        index = end + 1 if quoted else end


def _braces_balanced(text: str) -> bool:
    depth = 0
    for char in text:
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def tcl_join(items) -> str:
    """A Tcl list of ``items``, each element quoted only where needed."""
    words = []
    for item in items:
        item = str(item)
        if item and not any(char.isspace() or char in '{}[]$"\\;' for char in item):
            words.append(item)
        elif "\\" not in item and _braces_balanced(item):
            words.append("{" + item + "}")
        else:
            words.append(tcl_word(item))
    return " ".join(words)


class TclClient:
    """One connection to the Tcl server. One request at a time; replies may arrive split or merged."""

    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self.closed = False

    @classmethod
    def connect(cls, port: int, timeout: float = 0.5, host: str = "127.0.0.1") -> TclClient:
        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        return cls(sock)

    def request(self, text: str, timeout: float = 10.0) -> str:
        """Send ``text`` and return the reply up to its \\x1a. A timeout or a lost connection raises an
        OSError (TimeoutError, ConnectionError) and closes the client: later replies would no longer match
        their requests."""
        if "\x1a" in text:
            raise ToolError("命令不能包含 \\x1a 字符")
        with self._lock:
            if self.closed:
                raise ConnectionError("与 OpenOCD 的 Tcl 连接已关闭")
            deadline = time.monotonic() + timeout
            try:
                self._sock.settimeout(timeout)
                self._sock.sendall(text.encode("utf-8") + b"\x1a")
                while True:
                    end = self._buffer.find(b"\x1a")
                    if end >= 0:
                        reply = bytes(self._buffer[:end])
                        del self._buffer[: end + 1]
                        return reply.decode("utf-8", "replace")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise socket.timeout()
                    self._sock.settimeout(remaining)
                    data = self._sock.recv(65536)
                    if not data:
                        raise ConnectionError("OpenOCD 关闭了 Tcl 连接")
                    self._buffer += data
            except socket.timeout as exc:
                self._close()
                raise TimeoutError(f"OpenOCD 在 {timeout:g} 秒内没有应答") from exc
            except OSError:
                self._close()
                raise

    def send(self, text: str) -> None:
        """Send without waiting for a reply (``shutdown``)."""
        with self._lock:
            if not self.closed:
                self._sock.settimeout(1.0)
                self._sock.sendall(text.encode("utf-8") + b"\x1a")

    def close(self) -> None:
        with self._lock:
            self._close()

    def _close(self) -> None:
        self.closed = True
        try:
            self._sock.close()
        except OSError:
            pass


# --- start failures -----------------------------------------------------------------------------------


def target_failure(output: list[str]) -> str | None:
    """The first output line saying the target could not be reached, if any."""
    return next((line for line in output if any(text in line.lower() for text in TARGET_TEXT)), None)


def classify_start_failure(exit_code: int | None, output: list[str]) -> ToolError:
    """The error for an OpenOCD that ended before it was ready, decided from its last output lines."""
    output = list(output)
    info = {"exit_code": exit_code, "output": output}

    def first(patterns) -> str | None:
        return next((line for line in output if any(text in line.lower() for text in patterns)), None)

    for line in output:
        match = GDB_BIND.search(line)
        if match:
            port = int(match.group(1))
            return ToolError(
                f"端口 {port} 已被占用，OpenOCD 无法监听 GDB 连接",
                code=GDB_PORT_IN_USE,
                details={**info, "port": port},
            )
    if any(TCL_BIND.search(line) for line in output):
        return ToolError(
            "OpenOCD 无法监听本机 Tcl 端口", code=START_FAILED, details={**info, "reason": "tcl_port"}
        )
    line = first(BUSY_TEXT)
    if line:
        return ToolError(
            f"CMSIS-DAP 探针正被其它程序占用，OpenOCD 无法打开它：{line}\n请关闭正在使用它的调试软件后重试。",
            code=BUSY,
            details=info,
        )
    if first(NOT_FOUND_TEXT):
        return ToolError("OpenOCD 找不到指定序列号的 CMSIS-DAP 探针", code=NOT_FOUND, details=info)
    line = target_failure(output)
    if line:
        return ToolError(
            f"OpenOCD 无法连接目标：{line}\n请依次检查：SWDIO / SWCLK / GND 接线和目标供电；降低 SWD 时钟后重试。",
            code=TARGET_CONNECT_FAILED,
            details=info,
        )
    reason = next((line for line in reversed(output) if line.lower().startswith("error")), "")
    reason = reason or (output[-1] if output else "")
    return ToolError(
        f"OpenOCD 启动失败（退出码 {exit_code}）" + (f"：{reason}" if reason else ""),
        code=START_FAILED,
        details=info,
    )


# --- Windows job object ---------------------------------------------------------------------------------

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


@functools.lru_cache(maxsize=1)
def _job_api():
    import ctypes
    from ctypes import wintypes

    class IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong)
            for name in ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")
        ]

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("per_process_user_time", ctypes.c_longlong),
            ("per_job_user_time", ctypes.c_longlong),
            ("limit_flags", wintypes.DWORD),
            ("minimum_working_set", ctypes.c_size_t),
            ("maximum_working_set", ctypes.c_size_t),
            ("active_process_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority_class", wintypes.DWORD),
            ("scheduling_class", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits),
            ("io", IoCounters),
            ("process_memory_limit", ctypes.c_size_t),
            ("job_memory_limit", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t),
            ("peak_job_memory", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    return ctypes, kernel32, ExtendedLimits


def _kill_on_close_job(process: subprocess.Popen) -> int | None:
    """A job object holding ``process`` that ends it when the job handle closes, also when this process
    dies. None when Windows refuses; the process then runs without that guarantee."""
    if sys.platform != "win32":
        return None
    try:
        ctypes, kernel32, ExtendedLimits = _job_api()
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        limits = ExtendedLimits()
        limits.basic.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if kernel32.SetInformationJobObject(
            job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ) and kernel32.AssignProcessToJobObject(job, int(process._handle)):
            return job
        kernel32.CloseHandle(job)
    except (OSError, AttributeError, ValueError):
        pass
    return None


def _close_job(job: int | None) -> None:
    if job:
        _job_api()[1].CloseHandle(job)


# --- the process ------------------------------------------------------------------------------------------


class OpenOcdProcess:
    """One OpenOCD process and its Tcl connection.

    ``on_output(lines, dropped)`` receives ``[{"time", "text"}]`` about every 100 ms, at most 200 lines a
    time, with the number of lines left out before them; ``on_line(text)`` sees every line at once.
    ``on_exit(exit_code)`` is called once when the process ends after it was ready and ``stop`` was not
    called; ``on_spawn(pid)`` right after the process is created.
    """

    SHUTDOWN_WAIT = 3.0
    TERMINATE_WAIT = 2.0

    def __init__(
        self,
        argv: list[str],
        *,
        on_output: Callable[[list[dict], int], None] | None = None,
        on_exit: Callable[[int | None], None] | None = None,
        on_line: Callable[[str], None] | None = None,
        on_spawn: Callable[[int], None] | None = None,
        cwd: str | None = None,
    ):
        self.argv = list(argv)
        self.cwd = cwd
        self.tcl_port: int | None = None
        self.job_assigned = False
        self.stop_steps: list[str] = []  # What stop() had to do: shutdown, terminate, kill
        self._on_output, self._on_exit, self._on_line, self._on_spawn = on_output, on_exit, on_line, on_spawn
        self._proc: subprocess.Popen | None = None
        self._job: int | None = None
        self._tcl: TclClient | None = None
        self._lines: collections.deque[str] = collections.deque(maxlen=OUTPUT_LINES)
        self._pending: list[dict] = []
        self._dropped = 0
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._done = threading.Event()  # The output has ended.
        self._threads: list[threading.Thread] = []
        self._ready = False
        self._stopping = False
        self._stopped = False
        self._exit_reported = False

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def returncode(self) -> int | None:
        return self._proc.poll() if self._proc is not None else None

    def output_tail(self, n: int = TAIL_LINES) -> list[str]:
        with self._lock:
            return list(self._lines)[-n:] if n > 0 else []

    # --- start ---------------------------------------------------------------------------------------

    def start(self, tcl_port: int, timeout: float) -> None:
        """Start the process; ready once its Tcl port accepts a connection.

        Ending before that, or not being ready within ``timeout`` seconds, ends the process and raises a
        ToolError classified from the output (``classify_start_failure``) or OPENOCD_START_FAILED.
        """
        if self._proc is not None:
            raise RuntimeError("OpenOcdProcess.start() called twice")
        self.tcl_port = tcl_port
        try:
            self._proc = subprocess.Popen(
                self.argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=self.cwd,
                creationflags=NO_WINDOW,
            )
        except OSError as exc:
            self._stopped = True
            raise ToolError(
                f"无法启动 OpenOCD：{exc}", code=START_FAILED, details={"exit_code": None, "output": []}
            ) from exc
        self._job = _kill_on_close_job(self._proc)
        self.job_assigned = self._job is not None
        for target, name in ((self._read, "openocd-output"), (self._flush_loop, "openocd-output-batch")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            self._threads.append(thread)
            thread.start()
        if self._on_spawn is not None:
            try:
                self._on_spawn(self._proc.pid)
            except Exception:
                pass
        deadline = time.monotonic() + timeout
        while True:
            if self._proc.poll() is not None:
                self._fail_start(None)
            try:
                client = TclClient.connect(tcl_port, timeout=0.25)
            except OSError:
                client = None
            if client is not None:
                if self._proc.poll() is not None:
                    client.close()
                    self._fail_start(None)
                self._tcl = client
                break
            if time.monotonic() >= deadline:
                self._fail_start(timeout)
            time.sleep(0.05)
        with self._lock:
            self._ready = True

    def _fail_start(self, timeout: float | None) -> None:
        with self._lock:
            self._stopping = self._stopped = True
        if self._proc.poll() is None:
            self._proc.kill()
        try:
            self._proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
        self._done.wait(3.0)  # The rest of the output, for the error
        code = self._proc.poll()
        output = self.output_tail(TAIL_LINES)
        self._release()
        if timeout is not None:
            raise ToolError(
                f"OpenOCD 在 {timeout:g} 秒内没有就绪，已结束进程",
                code=START_FAILED,
                details={"exit_code": code, "output": output, "timeout_ms": int(timeout * 1000)},
            )
        raise classify_start_failure(code, output)

    # --- output --------------------------------------------------------------------------------------

    def _read(self) -> None:
        stream = self._proc.stdout
        try:
            for raw in iter(stream.readline, b""):
                text = raw.decode("utf-8", "replace").rstrip("\r\n")
                if text.startswith(REPLY_MARK):
                    continue  # The log copy of one of this tool's own requests
                with self._lock:
                    self._lines.append(text)
                    self._pending.append({"time": utc_timestamp(), "text": text})
                    if len(self._pending) > BATCH_LINES:
                        overflow = len(self._pending) - BATCH_LINES
                        del self._pending[:overflow]
                        self._dropped += overflow
                if self._on_line is not None:
                    try:
                        self._on_line(text)
                    except Exception:
                        pass
        except (OSError, ValueError):
            pass
        try:
            self._proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
        self._done.set()
        self._flush()
        with self._lock:
            report = self._ready and not self._stopping and not self._exit_reported
            self._exit_reported = self._exit_reported or report
        if report:
            if self._tcl is not None:
                self._tcl.close()
            if self._on_exit is not None:
                try:
                    self._on_exit(self._proc.poll())
                except Exception:
                    pass

    def _flush_loop(self) -> None:
        while not self._done.wait(BATCH_INTERVAL):
            self._flush()

    def _flush(self) -> None:
        with self._flush_lock:
            with self._lock:
                lines, dropped = self._pending, self._dropped
                self._pending, self._dropped = [], 0
            if (lines or dropped) and self._on_output is not None:
                try:
                    self._on_output(lines, dropped)
                except Exception:
                    pass

    # --- commands ------------------------------------------------------------------------------------

    def _exited(self) -> ConnectionError:
        code = self.returncode
        return ConnectionError("OpenOCD 进程已退出" + (f"（退出码 {code}）" if code is not None else ""))

    def _ends(self, wait: float = 1.0) -> bool:
        try:
            self._proc.wait(wait)
        except subprocess.TimeoutExpired:
            return False
        return True

    def _request(self, command: str, timeout: float) -> tuple[int, str]:
        client = self._tcl
        if not self.alive:
            raise self._exited()
        if client is None or client.closed:
            raise ConnectionError("与 OpenOCD 的 Tcl 连接已断开")
        # A command that ends OpenOCD (shutdown) cuts the request short: OpenOCD 0.12 answers with an empty
        # reply without the mark, or drops the connection. Either way, report the exit.
        try:
            reply = client.request(wrap(command), timeout)
        except OSError as exc:
            if not isinstance(exc, TimeoutError) and self._ends():
                raise self._exited() from exc
            raise
        if not reply.startswith(REPLY_MARK) and self._ends():
            raise self._exited()
        return parse_reply(reply)

    def call(self, command: str, timeout: float = 10.0) -> str:
        """Run ``command``; its result, or OPENOCD_COMMAND_FAILED when its return code is not 0."""
        code, output = self._request(command, timeout)
        if code != 0:
            raise ToolError(
                f"OpenOCD 命令失败：{command}" + (f"\n{output}" if output else ""),
                code=COMMAND_FAILED,
                details={"command": command, "output": output},
            )
        return output

    def console(self, command: str, timeout: float = 10.0) -> tuple[int, str]:
        """Run ``command`` as typed by the operator: (0 or 1, result or error message)."""
        code, output = self._request(command, timeout)
        return (0 if code == 0 else 1), output

    # --- stop ----------------------------------------------------------------------------------------

    def stop(self) -> None:
        """Tcl ``shutdown``, wait; end the process, wait; force it. Then release everything. Repeatable."""
        with self._lock:
            if self._stopped:
                self._release()
                return
            self._stopping = self._stopped = True
        proc = self._proc
        if proc is not None and proc.poll() is None:
            client = self._tcl
            if client is not None and not client.closed:
                try:
                    client.send("shutdown")
                    self.stop_steps.append("shutdown")
                except OSError:
                    pass
            try:
                proc.wait(self.SHUTDOWN_WAIT if self.stop_steps else 0)
            except subprocess.TimeoutExpired:
                self.stop_steps.append("terminate")
                proc.terminate()
                try:
                    proc.wait(self.TERMINATE_WAIT)
                except subprocess.TimeoutExpired:
                    self.stop_steps.append("kill")
                    proc.kill()
                    try:
                        proc.wait(5)
                    except subprocess.TimeoutExpired:
                        pass
        self._release()

    def _release(self) -> None:
        if self._tcl is not None:
            self._tcl.close()
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(2.0)
        job, self._job = self._job, None
        _close_job(job)
        # Closing the pipe while the reader still waits on it would block until that read returns.
        reading = any(thread.is_alive() for thread in self._threads)
        if not reading and self._proc is not None and self._proc.stdout is not None:
            try:
                self._proc.stdout.close()
            except OSError:
                pass
