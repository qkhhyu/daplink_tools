"""Build the portable program: dist\\DAPLinkTools.exe (docs/packaging.md).

    .venv\\Scripts\\python.exe scripts\\build_exe.py              one file, with OpenOCD when it is installed
    .venv\\Scripts\\python.exe scripts\\build_exe.py --folder     a folder and its zip instead (starts faster)
    options: --openocd <OpenOCD 安装目录> | --no-openocd, --skip-check

One windowed executable with Python, Qt, pyOCD (CMSIS-DAP; J-Link through SEGGER's own software, which
is not redistributable and stays an installation of its own) and OpenOCD for the OpenOCD backend. The
result is checked with its own ``--self-check`` in a reduced environment: PATH without Python or OpenOCD.

Needs PyInstaller (``pip install -e .[package]``). Writes only build\\package and dist.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "build" / "package"
DIST = ROOT / "dist"
NAME = "DAPLinkTools"
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Variables a fresh Windows session has; PATH is reduced to Windows' own folders.
KEPT_VARIABLES = (
    "SystemRoot", "SystemDrive", "WINDIR", "TEMP", "TMP", "USERPROFILE", "USERNAME", "HOMEDRIVE",
    "HOMEPATH", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "ProgramFiles", "ProgramFiles(x86)",
    "ProgramW6432", "CommonProgramFiles", "COMPUTERNAME", "NUMBER_OF_PROCESSORS", "OS", "PATHEXT",
    "PROCESSOR_ARCHITECTURE", "ComSpec",
)  # fmt: skip

sys.path.insert(0, str(ROOT / "src"))

from daplink_tools import __version__  # noqa: E402
from daplink_tools.backends.openocd_process import executable_version, find_executable  # noqa: E402


def say(text: str) -> None:
    print(text, flush=True)


# --- what goes into the program ----------------------------------------------------------------------


def write_icon(path: Path) -> None:
    """The window's icon (ui/icons.app_pixmap) as a Windows .ico with PNG images, one per size."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QGuiApplication

    from daplink_tools.ui.icons import app_pixmap

    app = QGuiApplication.instance() or QGuiApplication([sys.argv[0]])  # noqa: F841  QPixmap needs it
    images = []
    for size in ICON_SIZES:
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not app_pixmap(size).save(buffer, "PNG"):
            raise SystemExit("无法生成程序图标")
        images.append((size, bytes(buffer.data())))
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = len(header) + 16 * len(images)
    entries, data = b"", b""
    for size, png in images:
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
        data += png
    path.write_bytes(header + entries + data)


def write_version(path: Path) -> None:
    numbers = tuple(int(part) for part in (__version__.split(".") + ["0"] * 4)[:4])
    path.write_text(
        f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}, mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('080404b0', [
      StringStruct('FileDescription', 'DAPLink Tools'),
      StringStruct('FileVersion', '{__version__}'),
      StringStruct('InternalName', '{NAME}'),
      StringStruct('OriginalFilename', '{NAME}.exe'),
      StringStruct('ProductName', 'DAPLink Tools'),
      StringStruct('ProductVersion', '{__version__}')])]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
""",
        encoding="utf-8",
    )


def stage_openocd(install: Path, target: Path) -> str:
    """Copy openocd.exe and its scripts (share/openocd/scripts), what the CMSIS-DAP backend uses; the
    adapter DLLs of other probes (FTDI, libusb0) and the driver installers stay out."""
    program = install / "bin" / "openocd.exe"
    scripts = install / "share" / "openocd" / "scripts"
    if not program.is_file() or not scripts.is_dir():
        raise SystemExit(
            f"不是 OpenOCD 安装目录（需要 bin\\openocd.exe 和 share\\openocd\\scripts）：{install}"
        )
    (target / "bin").mkdir(parents=True)
    shutil.copy2(program, target / "bin" / "openocd.exe")
    shutil.copytree(scripts, target / "share" / "openocd" / "scripts")
    version = executable_version(str(target / "bin" / "openocd.exe"))
    if not version:
        raise SystemExit(f"复制出的 OpenOCD 无法运行：{target}")
    (target / "README.txt").write_text(
        f"OpenOCD {version}（Open On-Chip Debugger），随 DAPLink Tools 提供，供 OpenOCD 后端使用。\n"
        f"取自 {install.name}，只包含 bin\\openocd.exe 和 share\\openocd\\scripts。\n"
        "OpenOCD 以 GNU General Public License v2 或更新版本发布，许可证全文见\n"
        "https://www.gnu.org/licenses/old-licenses/gpl-2.0.html ，源代码见 https://openocd.org 。\n",
        encoding="utf-8",
    )
    return version


# Qt parts the window never loads, pulled in by plugins: PDF, QML and the virtual keyboard, networking and
# TLS (with their OpenSSL), the software OpenGL renderer, Direct2D and Qt's own translations. Patterns match
# destination paths in lower case; the self-check opens every page afterwards.
DROP = [
    "pyside6/opengl32sw.dll",
    "pyside6/translations/*",
    "pyside6/qt6pdf*.dll",
    "pyside6/plugins/imageformats/qpdf.dll",
    "pyside6/qt6qml*.dll",
    "pyside6/qt6quick*.dll",
    "pyside6/qt6virtualkeyboard*.dll",
    "pyside6/plugins/platforminputcontexts/*",
    "pyside6/qt6network.dll",
    "pyside6/qtnetwork.pyd",
    "pyside6/plugins/tls/*",
    "pyside6/plugins/networkinformation/*",
    "pyside6/plugins/platforms/qdirect2d.dll",
    "libcrypto-3-x64.dll",
    "libssl-3-x64.dll",
]
EXCLUDES = [
    "tkinter",
    "pytest",
    "_pytest",
    "pytestqt",
    "PySide6.QtNetwork",
    "PySide6.QtQml",
    "PySide6.QtQuick",
]

SPEC = """# Written by scripts/build_exe.py; change that script instead.
from fnmatch import fnmatch

from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

datas, binaries, hiddenimports = [], [], []
# pyOCD finds its probe drivers through its package metadata and ships targets, SVD files and flash
# algorithms as data; the others carry native libraries.
for package in ("pyocd", "cmsis_pack_manager", "libusb_package", "capstone"):
    more = collect_all(package)
    datas += more[0]
    binaries += more[1]
    hiddenimports += more[2]
datas += copy_metadata("pyocd")
hiddenimports += collect_submodules("daplink_tools") + collect_submodules("pylink")
datas += {extra!r}

a = Analysis(
    [{entry!r}],
    pathex=[{src!r}],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes={excludes!r},
)
DROP = {drop!r}


def kept(entry):
    name = entry[0].replace("\\\\", "/").lower()
    return not any(fnmatch(name, pattern) for pattern in DROP)


a.binaries = [entry for entry in a.binaries if kept(entry)]
a.datas = [entry for entry in a.datas if kept(entry)]
pyz = PYZ(a.pure)
"""
ONE_FILE = """exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name={name!r}, console=False, upx=False,
          icon={icon!r}, version={version!r})
"""
ONE_FOLDER = """exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name={name!r}, console=False, upx=False,
          icon={icon!r}, version={version!r})
coll = COLLECT(exe, a.binaries, a.datas, name={name!r}, upx=False)
"""


def write_spec(entry: Path, onefile: bool, openocd: bool) -> Path:
    extra = [(str(WORK / "openocd"), "openocd")] if openocd else []
    text = SPEC.format(extra=extra, entry=str(entry), src=str(ROOT / "src"), excludes=EXCLUDES, drop=DROP)
    tail = ONE_FILE if onefile else ONE_FOLDER
    text += tail.format(name=NAME, icon=str(WORK / "app.ico"), version=str(WORK / "version.txt"))
    spec = WORK / f"{NAME}.spec"
    spec.write_text(text, encoding="utf-8")
    return spec


# --- checking the result ----------------------------------------------------------------------------


def self_check(program: Path, report: Path, openocd: bool) -> dict:
    """Run the program's own check as on another computer: no Python, no OpenOCD on PATH."""
    env = {name: os.environ[name] for name in KEPT_VARIABLES if name in os.environ}
    windows = os.environ.get("SystemRoot", r"C:\Windows")
    env["PATH"] = os.pathsep.join([os.path.join(windows, "System32"), windows])
    env["QT_QPA_PLATFORM"] = "offscreen"
    started = time.monotonic()
    done = subprocess.run(
        [str(program), "--self-check", str(report)], env=env, timeout=300, creationflags=NO_WINDOW
    )
    seconds = time.monotonic() - started
    if not report.is_file():
        raise SystemExit(f"自检没有写出报告（退出码 {done.returncode}）")
    result = json.loads(report.read_text(encoding="utf-8"))
    for entry in result["checks"]:
        mark = "通过" if entry["ok"] else ("未通过" if entry["required"] else "未安装")
        say(f"  {mark:<4} {entry['title']}：{entry.get('detail', '')}")
    say(f"自检：{result['summary']}（含解压和启动共 {seconds:.1f} 秒）")
    if done.returncode != 0 or not result["ok"]:
        raise SystemExit("自检未通过，见上面的说明和 " + str(report))
    found = next((entry for entry in result["checks"] if entry["name"] == "openocd"), {})
    if openocd and not found.get("bundled"):
        raise SystemExit("自检没有用到程序自带的 OpenOCD：" + str(found.get("detail")))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="生成便携版 DAPLinkTools.exe")
    parser.add_argument("--folder", action="store_true", help="生成文件夹和 zip，而不是单个 exe（启动更快）")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--openocd", type=Path, help="要带上的 OpenOCD 安装目录（默认自动查找本机安装的）")
    choice.add_argument("--no-openocd", action="store_true", help="不带 OpenOCD")
    parser.add_argument("--skip-check", action="store_true", help="不运行生成结果的自检")
    args = parser.parse_args()
    started = time.monotonic()

    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)
    write_icon(WORK / "app.ico")
    write_version(WORK / "version.txt")
    entry = WORK / f"{NAME}.py"
    entry.write_text("from daplink_tools.app import main\n\nraise SystemExit(main())\n", encoding="utf-8")

    openocd = None
    if not args.no_openocd:
        if args.openocd:
            install = args.openocd.resolve()
        else:
            found = find_executable("")
            if not found:
                raise SystemExit("本机没有找到 OpenOCD：用 --openocd 指定安装目录，或用 --no-openocd 不带它")
            install = Path(found).resolve().parent.parent
        openocd = stage_openocd(install, WORK / "openocd")
        say(f"带上 OpenOCD {openocd}：{install}")

    say(f"PyInstaller：生成{'文件夹' if args.folder else '单个 exe'}……")
    spec = write_spec(entry, not args.folder, bool(openocd))
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--log-level", "WARN"]
    command += ["--workpath", str(WORK / "pyinstaller"), "--distpath", str(DIST), str(spec)]
    if subprocess.run(command, cwd=ROOT).returncode != 0:
        raise SystemExit("PyInstaller 失败，见上面的输出")

    if args.folder:
        program = DIST / NAME / f"{NAME}.exe"
        archive = shutil.make_archive(str(DIST / f"{NAME}-{__version__}"), "zip", DIST, NAME)
        result = Path(archive)
    else:
        program = result = DIST / f"{NAME}.exe"
    say(f"已生成：{result}（{result.stat().st_size / 1024 / 1024:.1f} MB）")

    if not args.skip_check:
        self_check(program, WORK / "self-check.json", bool(openocd))
    say(f"完成，用时 {time.monotonic() - started:.0f} 秒")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
