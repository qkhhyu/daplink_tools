"""The portable program's parts that also run from source: the self-check, the OpenOCD that comes with the
tool, the icon and what the build leaves out (docs/packaging.md)."""

from __future__ import annotations

import importlib.util
import json
import struct
import sys
from fnmatch import fnmatch
from pathlib import Path

from PySide6.QtGui import QColor

from daplink_tools import app, selfcheck
from daplink_tools.backends import openocd_process
from daplink_tools.backends.openocd_process import bundled, bundled_candidates, find_executable
from daplink_tools.ui import icons, theme

ROOT = Path(__file__).resolve().parents[1]


def build_script():
    spec = importlib.util.spec_from_file_location("build_exe", ROOT / "scripts" / "build_exe.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_self_check_passes_from_source_without_touching_probes(qapp, tmp_path):
    report = tmp_path / "report.json"
    assert app.main(["--self-check", str(report)]) == 0
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["ok"] and result["summary"].startswith("全部通过") and not result["frozen"]
    assert [entry["name"] for entry in result["checks"]] == [
        "qt", "pyocd", "usb", "svd", "capstone", "worker", "window", "openocd", "jlink",
    ]  # fmt: skip
    assert all(entry["ok"] for entry in result["checks"] if entry["required"])
    window = next(entry for entry in result["checks"] if entry["name"] == "window")
    assert "9 个页面" in window["detail"] and "2 个模拟探针" in window["detail"]


def test_the_self_check_says_what_fails_and_what_is_only_missing(tmp_path, monkeypatch):
    def fails(message: str):
        def check():
            raise selfcheck.CheckFailed(message)

        return check

    for name in ("check_usb", "check_svd", "check_capstone", "check_worker", "check_openocd"):
        monkeypatch.setattr(selfcheck, name, lambda: "可用")
    monkeypatch.setattr(selfcheck, "check_qt", lambda: {"detail": "可用", "offscreen": True})
    monkeypatch.setattr(selfcheck, "check_window", lambda folder, offscreen: "可用")
    monkeypatch.setattr(selfcheck, "check_pyocd", fails("pyOCD 中没有目标 nrf54l"))
    monkeypatch.setattr(selfcheck, "check_jlink", fails("未找到 SEGGER J-Link 软件库"))
    report = tmp_path / "report.json"
    assert selfcheck.main([str(report)]) == 1
    result = json.loads(report.read_text(encoding="utf-8"))
    checks = {entry["name"]: entry for entry in result["checks"]}
    assert result["ok"] is False and result["summary"] == "未通过：pyOCD 与目标支持"
    assert checks["pyocd"]["detail"] == "pyOCD 中没有目标 nrf54l" and checks["usb"]["detail"] == "可用"
    assert checks["jlink"]["ok"] is False and checks["jlink"]["required"] is False
    monkeypatch.setattr(selfcheck, "check_pyocd", lambda: "可用")
    assert selfcheck.main([str(report)]) == 0  # An optional part missing only says so.
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["summary"] == "全部通过；未安装可选部分：J-Link 软件库（可选）"


def test_the_openocd_that_comes_with_the_tool_is_found_first(tmp_path, monkeypatch):
    name = "openocd.exe" if sys.platform == "win32" else "openocd"
    inside = tmp_path / "_MEI1234"  # Where the one-file program unpacks itself
    program = inside / "openocd" / "bin" / name
    program.parent.mkdir(parents=True)
    program.write_bytes(b"")
    monkeypatch.setattr(sys, "_MEIPASS", str(inside), raising=False)
    monkeypatch.setattr(openocd_process, "tool_root", lambda: tmp_path / "tool")
    assert find_executable("") == str(program)
    assert bundled(str(program)) and not bundled(str(tmp_path / "other" / name))
    beside = tmp_path / "tool" / "openocd" / "bin" / name  # Put beside the program by hand: it wins.
    beside.parent.mkdir(parents=True)
    beside.write_bytes(b"")
    assert bundled_candidates() == [str(beside), str(program)]
    assert find_executable("") == str(beside) and not bundled(str(beside))
    assert find_executable(str(tmp_path / "missing.exe")) == ""  # A chosen program is never replaced.
    monkeypatch.delattr(sys, "_MEIPASS")
    assert not bundled(str(program))


def test_the_program_icon_is_the_navigation_mark_at_every_size(qapp, tmp_path):
    assert sorted(size.width() for size in icons.app_icon().availableSizes()) == list(icons.APP_SIZES)
    image = icons.app_pixmap(32).toImage()  # The brand gradient, top left to bottom right.
    top, bottom = image.pixelColor(16, 2), image.pixelColor(16, 29)
    start, end = (QColor(color) for color in theme.BRAND)

    def distance(a, b) -> int:
        return sum(abs(x - y) for x, y in zip(a.getRgb()[:3], b.getRgb()[:3]))

    assert distance(top, start) < distance(top, end) and distance(bottom, end) < distance(bottom, start)
    build = build_script()
    build.write_icon(tmp_path / "app.ico")
    data = (tmp_path / "app.ico").read_bytes()
    assert struct.unpack_from("<HHH", data) == (0, 1, len(build.ICON_SIZES))
    for index, size in enumerate(build.ICON_SIZES):
        width, height, _, _, planes, bits, length, offset = struct.unpack_from(
            "<BBBBHHII", data, 6 + 16 * index
        )
        assert (width, height, planes, bits) == (size % 256, size % 256, 1, 32)
        assert data[offset : offset + 8] == b"\x89PNG\r\n\x1a\n" and offset + length <= len(data)


def test_the_build_leaves_out_only_qt_parts_the_window_never_loads():
    build = build_script()

    def dropped(name: str) -> bool:
        return any(fnmatch(name.lower(), pattern) for pattern in build.DROP)

    for name in (
        "PySide6/Qt6Core.dll", "PySide6/Qt6Gui.dll", "PySide6/Qt6Widgets.dll", "PySide6/Qt6Svg.dll",
        "PySide6/Qt6Charts.dll", "PySide6/Qt6OpenGL.dll", "PySide6/Qt6OpenGLWidgets.dll",
        "PySide6/plugins/platforms/qwindows.dll", "PySide6/plugins/platforms/qoffscreen.dll",
        "PySide6/plugins/iconengines/qsvgicon.dll", "PySide6/plugins/imageformats/qsvg.dll",
        "PySide6/plugins/styles/qmodernwindowsstyle.dll", "libcrypto-1_1.dll", "libusb-1.0.dll",
        "pyocd/debug/svd/svd_data.zip", "openocd/bin/openocd.exe",
    ):  # fmt: skip
        assert not dropped(name), name
    for name in (
        "PySide6/opengl32sw.dll", "PySide6/translations/qtbase_zh_CN.qm", "PySide6/Qt6Pdf.dll",
        "PySide6/Qt6Quick.dll", "PySide6/Qt6QmlModels.dll", "PySide6/Qt6Network.dll",
        "PySide6/plugins/tls/qopensslbackend.dll", "libssl-3-x64.dll",
    ):  # fmt: skip
        assert dropped(name), name
