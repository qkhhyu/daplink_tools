"""Check a build or an installation without hardware (docs/packaging.md#自检).

``DAPLinkTools.exe --self-check [报告.json]`` (from source: ``python -m daplink_tools --self-check``) loads what
the window, the worker and the backends need: Qt and its plugins, pyOCD with its targets and probe drivers,
USB access, the SVD pyOCD ships, the disassembler, OpenOCD and the SEGGER J-Link library. It starts the
worker up to its ready event, without looking for probes, and opens the window in demo mode without
showing it. Nothing touches a probe or the operator's settings.

The JSON report (default ``self-check.json`` in the tool folder) is rewritten after each check, so a crash
leaves the checks before it. Returns 0 when every required part works, 1 otherwise. OpenOCD and the J-Link
library are optional: their entries say what to install.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import __version__
from .paths import tool_root

REPORT_NAME = "self-check.json"
TARGET = "nrf54l"  # The target the tool is made for (README)
SVD = "nrf54l15.svd"
JLINK_DOWNLOAD = "https://www.segger.com/downloads/jlink/"
WORKER_TIMEOUT = 60.0
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class CheckFailed(Exception):
    """A part does not work; the message says which and why."""


# --- the checks --------------------------------------------------------------------------------------


def check_qt() -> dict:
    from PySide6 import __version__ as pyside
    from PySide6.QtCore import QLibraryInfo

    plugins = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath))
    wanted = ["platforms/qwindows.dll"] if sys.platform == "win32" else []
    missing = [name for name in wanted if not (plugins / name).is_file()]
    if missing:
        raise CheckFailed(f"缺少 Qt 插件 {'、'.join(missing)}（{plugins}）")
    offscreen = any((plugins / "platforms").glob("qoffscreen*"))
    return {"detail": f"PySide6 {pyside}", "offscreen": offscreen}


def check_pyocd() -> str:
    import pyocd
    from pyocd.probe.aggregator import PROBE_CLASSES
    from pyocd.target import TARGET as TARGETS

    if TARGET not in TARGETS:
        raise CheckFailed(f"pyOCD {pyocd.__version__} 中没有目标 {TARGET}")
    if "cmsisdap" not in PROBE_CLASSES:
        loaded = "、".join(sorted(PROBE_CLASSES)) or "无"
        raise CheckFailed(f"pyOCD 没有加载 CMSIS-DAP 驱动（已加载：{loaded}）")
    return f"pyOCD {pyocd.__version__}，目标 {TARGET}，探针驱动 {'、'.join(sorted(PROBE_CLASSES))}"


def check_usb() -> str:
    import hid  # noqa: F401  CMSIS-DAP v1 (HID)
    import libusb_package
    import usb.core  # noqa: F401  CMSIS-DAP v2 (WinUSB)

    library = libusb_package.get_library_path()
    if library is None or not Path(library).is_file():
        raise CheckFailed("找不到 libusb 动态库，CMSIS-DAP v2 探针无法使用")
    return f"HID 与 libusb（{Path(library).name}）"


def check_svd() -> str:
    from .core.svd import load_builtin

    device = load_builtin(SVD)
    return f"pyOCD 自带的 {SVD}：{len(device.peripherals())} 个外设"


def check_capstone() -> str:
    import capstone

    engine = capstone.Cs(capstone.CS_ARCH_ARM, capstone.CS_MODE_THUMB | capstone.CS_MODE_MCLASS)
    names = [instruction.mnemonic for instruction in engine.disasm(b"\x00\xbf", 0)]
    if names != ["nop"]:
        raise CheckFailed(f"反汇编结果不对：{names}")
    return f"capstone {capstone.__version__}"


def check_worker() -> str:
    """The hardware worker, started the way the window starts it, up to its ready event."""
    from .ui.client import worker_command

    program, args = worker_command(False)
    started = time.monotonic()
    process = subprocess.Popen(
        [program, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=NO_WINDOW,
    )
    lines: queue.Queue = queue.Queue()
    errors: list[bytes] = []

    def read(stream, sink) -> None:
        for line in iter(stream.readline, b""):
            sink(line)
        sink(None)

    threading.Thread(target=read, args=(process.stdout, lines.put), daemon=True).start()
    threading.Thread(target=read, args=(process.stderr, errors.append), daemon=True).start()
    try:
        while True:
            try:
                line = lines.get(timeout=max(0.1, WORKER_TIMEOUT - (time.monotonic() - started)))
            except queue.Empty:
                raise CheckFailed(f"后端 {WORKER_TIMEOUT:.0f} 秒内没有就绪") from None
            if line is None:
                tail = b"".join(item for item in errors if item).decode("utf-8", "replace").strip()
                raise CheckFailed(f"后端启动后退出（退出码 {process.wait(5)}）：{tail[-600:] or '没有输出'}")
            try:
                event = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            if event.get("event") == "ready":
                return f"后端已就绪（{time.monotonic() - started:.1f} 秒），协议 {event.get('protocol')}"
    finally:
        process.stdin.close()  # The worker ends when its input ends.
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(5)


def check_window(folder: Path, offscreen: bool) -> str:
    """Every page in demo mode, not shown, with the simulated worker and its probes."""
    if offscreen and not os.environ.get("QT_QPA_PLATFORM"):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtCore import QEventLoop, QProcess
    from PySide6.QtWidgets import QApplication

    from .ui import icons
    from .ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([sys.argv[0]])
    app.setWindowIcon(icons.app_icon())
    started = time.monotonic()
    window = MainWindow(demo=True, settings_path=str(folder / "settings.local.json"))

    def wait(condition: Callable[[], bool], seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() > deadline:
                return False
            app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 50)
            time.sleep(0.01)
        return True

    try:
        if not wait(lambda: window.client.ready and window.connection.probe_count() > 0, WORKER_TIMEOUT):
            raise CheckFailed(f"模拟模式的后端 {WORKER_TIMEOUT:.0f} 秒内没有就绪")
        return (
            f"{window.pages.count()} 个页面，模拟后端就绪，{window.connection.probe_count()} 个模拟探针"
            f"（{time.monotonic() - started:.1f} 秒）"
        )
    finally:
        wait(lambda: not window.client.busy, 10)
        window.close()
        process = window.client.process
        if not wait(lambda: process.state() == QProcess.ProcessState.NotRunning, 10):
            process.kill()
            process.waitForFinished(5000)
        window.deleteLater()
        app.processEvents()


def check_openocd() -> dict:
    from .backends.openocd_process import (
        MIN_VERSION,
        bundled,
        executable_version,
        find_executable,
        scripts_dir,
        version_tuple,
    )

    path = find_executable("")
    if not path:
        raise CheckFailed(
            "未找到 OpenOCD。只有 OpenOCD 后端需要它：安装 OpenOCD 0.12.0 或更新的版本，"
            "或把它放在程序旁的 openocd 文件夹（openocd\\bin\\openocd.exe）"
        )
    version = executable_version(path)
    if version_tuple(version) < MIN_VERSION:
        raise CheckFailed(f"OpenOCD {version or '版本未知'} 过旧，需要 0.12.0 或更新的版本（{path}）")
    if not scripts_dir(path):
        raise CheckFailed(f"OpenOCD 旁没有脚本目录 share\\openocd\\scripts（{path}）")
    inside = bundled(path)
    return {
        "detail": f"OpenOCD {version}，{'随工具提供' if inside else path}",
        "path": path,
        "version": version,
        "bundled": inside,
    }


def check_jlink() -> str:
    import pylink

    try:
        pylink.JLink()  # Loads the library only, like the probe list does.
    except TypeError:
        raise CheckFailed(
            f"未找到 SEGGER J-Link 软件库。只有 J-Link 探针需要它：安装 J-Link Software and "
            f"Documentation Pack（{JLINK_DOWNLOAD}）"
        ) from None
    return f"pylink {pylink.__version__}，已找到 SEGGER J-Link 软件库"


# --- the report --------------------------------------------------------------------------------------


def checks(folder: Path) -> list[tuple[str, str, bool, Callable[[], object]]]:
    """(name, title, required, check); ``check_window`` needs to know whether Qt can draw off screen."""
    state: dict = {}

    def qt() -> dict:
        result = check_qt()
        state["offscreen"] = result["offscreen"]
        return result

    return [
        ("qt", "Qt 界面库", True, qt),
        ("pyocd", "pyOCD 与目标支持", True, check_pyocd),
        ("usb", "USB 访问（CMSIS-DAP）", True, check_usb),
        ("svd", "外设描述（SVD）", True, check_svd),
        ("capstone", "反汇编（诊断页）", True, check_capstone),
        ("worker", "后端进程", True, check_worker),
        ("window", "主窗口（模拟模式）", True, lambda: check_window(folder, state.get("offscreen", False))),
        ("openocd", "OpenOCD（可选）", False, check_openocd),
        ("jlink", "J-Link 软件库（可选）", False, check_jlink),
    ]


def _write(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    target = Path(args[0]).resolve() if args else tool_root() / REPORT_NAME
    report: dict = {
        "ok": None,
        "summary": "检查中",
        "version": __version__,
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": sys.executable,
        "tool_root": str(tool_root()),
        "python": sys.version.split()[0],
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "checks": [],
    }
    folder = Path(tempfile.mkdtemp(prefix="daplink-self-check-"))
    started = time.monotonic()
    try:
        for name, title, required, check in checks(folder):
            entry: dict = {"name": name, "title": title, "required": required, "ok": None}
            report["checks"].append(entry)
            _write(target, report)
            moment = time.monotonic()
            try:
                result = check()
                entry.update(result if isinstance(result, dict) else {"detail": str(result)})
                entry["ok"] = True
            except CheckFailed as exc:
                entry.update(ok=False, detail=str(exc))
            except Exception as exc:  # A part that does not load at all: say what Python said.
                entry.update(ok=False, detail=f"{type(exc).__name__}: {exc}")
            entry["seconds"] = round(time.monotonic() - moment, 2)
            _write(target, report)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    failed = [entry["title"] for entry in report["checks"] if entry["required"] and not entry["ok"]]
    missing = [entry["title"] for entry in report["checks"] if not entry["required"] and not entry["ok"]]
    report["ok"] = not failed
    report["summary"] = (
        f"未通过：{'、'.join(failed)}"
        if failed
        else "全部通过" + (f"；未安装可选部分：{'、'.join(missing)}" if missing else "")
    )
    report["seconds"] = round(time.monotonic() - started, 2)
    _write(target, report)
    return 0 if report["ok"] else 1
