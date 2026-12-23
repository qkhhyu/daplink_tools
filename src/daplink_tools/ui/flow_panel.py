"""The program page's automatic verification (docs/flow-api.md#界面): flows, their steps, runs and reports.

A flow here is a draft: the flow object of the contract, except that a ``program`` step may say
``"use_program_images": true`` instead of listing files. The drafts are what the project file keeps
(``flows``); running or exporting resolves them to the program page's images and validates them with the
same code as the worker (flow/schema.py), so an invalid flow is shown here with the field at fault.

Like the other pages this panel never talks to the worker: MainWindow sends flow_run and passes the
``flow_step`` events and the report back.
"""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from daplink_tools.core.models import ToolError
from daplink_tools.flow.report import RESULT_TEXT, STATUS_TEXT
from daplink_tools.flow.schema import (
    FORMAT,
    MAX_CONDITIONS,
    MAX_SERIAL_SOURCES,
    SOURCE_NAME,
    STEP_TYPES,
    VERSION,
    escape_text,
    format_seconds,
    step_label,
    validate,
)
from daplink_tools.paths import absolute_path, folder_from, relative_path, saved_dir
from daplink_tools.settings import flow_paths

from . import icons, theme
from .widgets import Banner, Pill, button, combo, divider, label, line_edit, mono_font, native_path

STEP_NAMES = {
    "program": "烧录",
    "reset": "复位",
    "wait": "等待输出",
    "observe": "观察输出",
    "send": "发送",
    "delay": "延时",
}
STEP_HINTS = {
    "program": "与烧录页相同：计划检查、擦写、逐字节校验；完成后可复位运行。",
    "reset": "按连接设置的复位方式复位目标。",
    "wait": "等到来源中出现匹配的行；先满足失败条件或超时则失败。",
    "observe": "观察一段时间，期间出现失败条件则失败。",
    "send": "向来源发送文字或字节，不自动加换行；文字中可用 \\r \\n \\t 表示回车、换行、制表符。",
    "delay": "等待一段时间；期间到达的输出由下一个等待或观察步骤检查。",
}
STEP_ICONS = {
    "program": "download",
    "reset": "reset",
    "wait": "search",
    "observe": "eye",
    "send": "send",
    "delay": "clock",
}
STATUS_LOOK = {
    "running": ("play", "accent"),
    "passed": ("success", "success"),
    "failed": ("error", "danger"),
    "skipped": ("x", "muted"),
    "cancelled": ("stop", "warning"),
}
RESULT_LOOK = {"passed": "success", "failed": "danger", "error": "danger", "cancelled": "warning"}
ROLE = Qt.ItemDataRole.UserRole
DEFAULT_MATCH = "Booting"  # Zephyr prints "*** Booting Zephyr OS ..." when it starts.
BAUDRATES = ("9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600", "1000000")
ENCODINGS = ("utf-8", "gbk", "latin-1")


def new_flow(name: str = "启动检查") -> dict:
    """A first flow: flash the program page's images, then wait for the boot banner on RTT."""
    return {
        "format": FORMAT,
        "version": VERSION,
        "name": name,
        "sources": {"rtt": {"kind": "rtt"}},
        "fail": [{"regex": "HardFault|ASSERTION FAIL", "ignore_case": False}],
        "steps": [
            {"type": "program", "use_program_images": True, "run_after": True},
            {"type": "wait", "source": "rtt", "match": {"contains": DEFAULT_MATCH}, "timeout_ms": 10000},
        ],
        "on_failure": {"snapshot": True},
    }


def new_step(kind: str, sources: dict) -> dict:
    names = list(sources)
    source = names[0] if names else ""
    if kind == "program":
        return {"type": "program", "use_program_images": True, "run_after": True}
    if kind == "reset":
        return {"type": "reset"}
    if kind == "wait":
        return {"type": "wait", "source": source, "match": {"contains": DEFAULT_MATCH}, "timeout_ms": 10000}
    if kind == "observe":
        return {"type": "observe", "source": source, "duration_ms": 3000, "fail": [{"contains": "[ERR]"}]}
    if kind == "send":
        return {"type": "send", "source": source, "text": "\r\n"}
    return {"type": "delay", "ms": 1000}


def unescape(text: str) -> str:
    """``\\r``, ``\\n``, ``\\t``, ``\\\\`` and ``\\xHH`` typed in a send step, as the characters."""

    def replace(match: re.Match) -> str:
        code = match.group(1)
        if code.startswith("x"):
            return chr(int(code[1:], 16))
        return {"r": "\r", "n": "\n", "t": "\t", "\\": "\\"}[code]

    return re.sub(r"\\(x[0-9A-Fa-f]{2}|[rnt\\])", replace, text)


def draft_label(step: dict, sources: dict) -> str:
    if step.get("type") == "program" and step.get("use_program_images") and not step.get("label"):
        return "烧录（烧录页的镜像）"
    try:
        return step_label(step, sources)
    except Exception:  # A draft being edited may be incomplete.
        return STEP_NAMES.get(str(step.get("type")), str(step.get("type")))


def resolve(draft: dict, images: list[dict]) -> dict:
    """The flow to run or export: program steps get the program page's images; FLOW_INVALID otherwise."""
    flow = copy.deepcopy(draft)
    for index, step in enumerate(flow.get("steps") or []):
        if isinstance(step, dict) and step.get("type") == "program" and step.pop("use_program_images", False):
            if not images:
                raise ToolError(
                    f"流程无效：steps[{index}]：烧录步骤使用烧录页的镜像，请先在烧录页选择固件",
                    code="FLOW_INVALID",
                    details={"path": f"steps[{index}].files", "message": "烧录页没有选择固件"},
                )
            step["files"] = [
                {key: value for key, value in image.items() if value is not None} for image in images
            ]
    return validate(flow)


def seconds_box(low_ms: int, high_ms: int, decimals: int = 1) -> QDoubleSpinBox:
    box = QDoubleSpinBox()
    box.setDecimals(decimals)
    box.setRange(low_ms / 1000, high_ms / 1000)
    box.setSuffix(" 秒")
    box.setSingleStep(0.5 if decimals else 1)
    box.setKeyboardTracking(False)
    return box


# --- conditions --------------------------------------------------------------------------------------


class ConditionList(QWidget):
    """Conditions as rows: contains or regex, the text, ignore case (docs/flow-api.md#条件)."""

    changed = Signal()

    def __init__(self, empty: str, parent=None):
        super().__init__(parent)
        self._rows: list[tuple[QWidget, QComboBox, object, QCheckBox]] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(6)
        layout.addLayout(self.rows)
        self.empty = label(empty, "muted", wrap=True)
        layout.addWidget(self.empty)
        self.add_button = button("添加条件", self._add_clicked, variant="ghost", icon_name="plus")
        row = QHBoxLayout()
        row.addWidget(self.add_button)
        row.addStretch(1)
        layout.addLayout(row)

    def _add_clicked(self) -> None:
        self._add_row({"contains": ""}).setFocus()
        self.changed.emit()

    def _add_row(self, condition: dict):
        host = QWidget()
        row = QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        kind = combo()
        kind.addItem("包含", "contains")
        kind.addItem("正则", "regex")
        kind.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)  # Wide enough for its items.
        regex = "regex" in condition
        kind.setCurrentIndex(1 if regex else 0)
        text = line_edit(str(condition.get("regex" if regex else "contains", "")), mono=True)
        text.setPlaceholderText("行中的文字" if not regex else "Python 正则，例如 ^ok (\\d+)")
        case = QCheckBox("忽略大小写")
        case.setChecked(condition.get("ignore_case") is True)
        remove = button(icon_name="x", variant="ghost", tooltip="删除条件")
        row.addWidget(kind)
        row.addWidget(text, 1)
        row.addWidget(case)
        row.addWidget(remove)
        self.rows.addWidget(host)
        entry = (host, kind, text, case)
        self._rows.append(entry)
        kind.currentIndexChanged.connect(lambda _: self.changed.emit())
        text.textChanged.connect(lambda _: self.changed.emit())
        case.toggled.connect(lambda _: self.changed.emit())
        remove.clicked.connect(lambda: self._remove(entry))
        self._sync()
        return text

    def _remove(self, entry) -> None:
        if entry in self._rows:
            self._rows.remove(entry)
            self._drop(entry[0])
            self._sync()
            self.changed.emit()

    def _drop(self, host: QWidget) -> None:
        # Out of the layout now: deleteLater alone leaves the row on screen until the event loop runs,
        # so a form loaded twice in a row would show both sets.
        self.rows.removeWidget(host)
        host.setParent(None)
        host.deleteLater()

    def _sync(self) -> None:
        self.empty.setVisible(not self._rows)
        self.add_button.setEnabled(len(self._rows) < MAX_CONDITIONS)

    def set_conditions(self, conditions) -> None:
        for host, *_ in self._rows:
            self._drop(host)
        self._rows = []
        for condition in conditions if isinstance(conditions, list) else []:
            if isinstance(condition, dict):
                self._add_row(condition)
        self._sync()

    def conditions(self) -> list[dict]:
        found = []
        for _, kind, text, case in self._rows:
            item = {kind.currentData(): text.text()}
            if case.isChecked():
                item["ignore_case"] = True
            found.append(item)
        return found


# --- editors: one for the flow's settings, one for a source, one for a step ------------------------


class Form(QWidget):
    """An editor of one dict of the draft; ``changed`` carries the edited copy."""

    changed = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._loading = False
        self.data: dict = {}
        self.layout_ = QVBoxLayout(self)
        self.layout_.setContentsMargins(0, 0, 0, 0)
        self.layout_.setSpacing(12)

    def grid(self) -> QGridLayout:
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(1, 1)
        self.layout_.addLayout(grid)
        return grid

    def edited(self) -> None:
        if not self._loading:
            self.changed.emit(self.collect())

    def collect(self) -> dict:
        return dict(self.data)


class SettingsForm(Form):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.layout_.addWidget(label("流程设置", "title"))
        grid = self.grid()
        self.name = line_edit()
        self.name.setMaxLength(64)
        self.name.textChanged.connect(lambda _: self.edited())
        self.timeout = seconds_box(1000, 86_400_000, 0)
        self.timeout.setToolTip("整个流程的上限，超过时当前步骤以“总超时”失败")
        self.timeout.valueChanged.connect(lambda _: self.edited())
        self.snapshot = QCheckBox("失败时读取故障快照（可在诊断页打开）")
        self.snapshot.toggled.connect(lambda _: self.edited())
        self.record = QCheckBox("把流程打开的 RTT 和串口输出保存为日志")
        self.record.toggled.connect(lambda _: self.edited())
        grid.addWidget(label("名称", "field"), 0, 0)
        grid.addWidget(self.name, 0, 1)
        grid.addWidget(label("总超时", "field"), 1, 0)
        grid.addWidget(self.timeout, 1, 1, Qt.AlignmentFlag.AlignLeft)
        grid.addWidget(self.snapshot, 2, 1)
        grid.addWidget(self.record, 3, 1)
        self.layout_.addWidget(divider())
        self.layout_.addWidget(label("失败条件（检查全部来源）", "field"))
        self.layout_.addWidget(
            label(
                "每个等待、观察步骤中，任一来源出现这些内容即判为失败，例如 HardFault。", "muted", wrap=True
            )
        )
        self.fail = ConditionList("没有流程级失败条件。")
        self.fail.changed.connect(self.edited)
        self.layout_.addWidget(self.fail)

    def load(self, flow: dict) -> None:
        self._loading = True
        self.data = flow
        self.name.setText(str(flow.get("name") or ""))
        self.timeout.setValue(int(flow.get("timeout_ms") or 600_000) / 1000)
        failure = flow.get("on_failure") if isinstance(flow.get("on_failure"), dict) else {}
        self.snapshot.setChecked(failure.get("snapshot", True) is not False)
        self.record.setChecked(flow.get("record", True) is not False)
        self.fail.set_conditions(flow.get("fail") or [])
        self._loading = False

    def collect(self) -> dict:
        flow = dict(self.data)
        flow["name"] = self.name.text()
        flow["timeout_ms"] = round(self.timeout.value() * 1000)
        failure = dict(flow.get("on_failure") or {}) if isinstance(flow.get("on_failure"), dict) else {}
        failure["snapshot"] = self.snapshot.isChecked()
        flow["on_failure"] = failure
        flow["record"] = self.record.isChecked()
        flow["fail"] = self.fail.conditions()
        return flow


class SourceForm(Form):
    """An RTT source or a serial port; fields this form does not show stay as they are."""

    def __init__(self, ports: Callable[[], list[str]], elf: Callable[[], str], parent=None):
        super().__init__(parent)
        self._ports, self._elf = ports, elf
        self.heading = label("", "title")
        self.layout_.addWidget(self.heading)
        grid = self.grid()
        self.name = line_edit(mono=True)
        self.name.setToolTip("步骤用这个名字引用来源：小写字母开头，可含数字和下划线，最多 16 个字符")
        self.name.editingFinished.connect(self.edited)
        grid.addWidget(label("名称", "field"), 0, 0)
        grid.addWidget(self.name, 0, 1)
        # RTT
        self.rtt = QWidget()
        rtt = QGridLayout(self.rtt)
        rtt.setContentsMargins(0, 0, 0, 0)
        rtt.setHorizontalSpacing(12)
        rtt.setVerticalSpacing(10)
        rtt.setColumnStretch(1, 1)
        self.elf = line_edit(placeholder="可不填：在 RAM 中查找控制块")
        self.elf.setToolTip("固件的 ELF，用来直接找到 _SEGGER_RTT；与 RTT 页相同")
        self.elf.editingFinished.connect(self.edited)
        self.elf_browse = button("选择…", self._choose_elf)
        self.elf_same = button("用 RTT 页的", self._same_elf, variant="ghost")
        self.address = line_edit(mono=True, placeholder="可不填，例如 0x20000410")
        self.address.editingFinished.connect(self.edited)
        rtt.addWidget(label("ELF", "field"), 0, 0)
        rtt.addWidget(self.elf, 0, 1)
        rtt.addWidget(self.elf_browse, 0, 2)
        rtt.addWidget(self.elf_same, 0, 3)
        rtt.addWidget(label("控制块地址", "field"), 1, 0)
        rtt.addWidget(self.address, 1, 1)
        grid.addWidget(self.rtt, 1, 0, 1, 2)
        # Serial
        self.serial = QWidget()
        serial = QGridLayout(self.serial)
        serial.setContentsMargins(0, 0, 0, 0)
        serial.setHorizontalSpacing(12)
        serial.setVerticalSpacing(10)
        serial.setColumnStretch(1, 1)
        self.port = combo(editable=True)
        self.port.setToolTip("probe：当前探针的虚拟串口，项目在别的电脑上也能用；也可以写端口名，如 COM7")
        self.port.lineEdit().editingFinished.connect(self.edited)
        self.port.activated.connect(lambda _: self.edited())
        self.baud = combo(editable=True)
        self.baud.addItems(list(BAUDRATES))
        self.baud.lineEdit().editingFinished.connect(self.edited)
        self.baud.activated.connect(lambda _: self.edited())
        self.newline = combo()
        self.newline.addItem("LF（\\n）", "lf")
        self.newline.addItem("CR、LF 或 CRLF", "any")
        self.newline.currentIndexChanged.connect(lambda _: self.edited())
        self.encoding = combo()
        for name in ENCODINGS:
            self.encoding.addItem(name, name)
        self.encoding.currentIndexChanged.connect(lambda _: self.edited())
        serial.addWidget(label("端口", "field"), 0, 0)
        serial.addWidget(self.port, 0, 1)
        serial.addWidget(label("波特率", "field"), 1, 0)
        serial.addWidget(self.baud, 1, 1)
        serial.addWidget(label("分行", "field"), 2, 0)
        serial.addWidget(self.newline, 2, 1)
        serial.addWidget(label("编码", "field"), 3, 0)
        serial.addWidget(self.encoding, 3, 1)
        grid.addWidget(self.serial, 2, 0, 1, 2)
        self.note = label("", "muted", wrap=True)
        self.layout_.addWidget(self.note)
        self.original = ""

    def _choose_elf(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 ELF", self.elf.text(), "ELF (*.elf *.axf *.out);;所有文件 (*)"
        )
        if path:
            self.elf.setText(native_path(path))
            self.edited()

    def _same_elf(self) -> None:
        self.elf.setText(self._elf())
        self.edited()

    def load(self, name: str, source: dict) -> None:
        self._loading = True
        self.original = name
        self.data = source
        rtt = source.get("kind") == "rtt"
        self.heading.setText("RTT 来源" if rtt else "串口来源")
        self.name.setText(name)
        self.rtt.setVisible(rtt)
        self.serial.setVisible(not rtt)
        if rtt:
            self.elf.setText(str(source.get("elf") or ""))
            address = source.get("address")
            self.address.setText(f"0x{address:08X}" if isinstance(address, int) else str(address or ""))
            self.elf_same.setEnabled(bool(self._elf()))
            self.note.setText(
                "已在采集 RTT 时沿用当前采集；否则按这里的设置启动，流程结束时停止。"
                "其它设置（扫描范围、通道、编码）与 RTT 页的默认值相同。"
            )
        else:
            self.port.clear()
            self.port.addItem("probe（当前探针的串口）", "probe")
            for port in self._ports():
                self.port.addItem(port, port)
            port = str(source.get("port") or "probe")
            index = self.port.findData(port)
            if index >= 0:
                self.port.setCurrentIndex(index)
            else:
                self.port.setEditText(port)
            self.baud.setEditText(str(source.get("baudrate") or 115200))
            self.newline.setCurrentIndex(max(0, self.newline.findData(source.get("newline") or "lf")))
            self.encoding.setCurrentIndex(max(0, self.encoding.findData(source.get("encoding") or "utf-8")))
            self.note.setText(
                "端口已由本工具打开时沿用（设置不变）；否则按这里的设置打开，流程结束时关闭。运行时可在报告中看到实际设置。"
            )
        self._loading = False

    def port_value(self) -> str:
        index = self.port.currentIndex()
        text = self.port.currentText().strip()
        if index >= 0 and self.port.itemText(index) == text:
            return str(self.port.itemData(index))
        return text

    def collect(self) -> dict:
        source = dict(self.data)
        if source.get("kind") == "rtt":
            for key, value in (("elf", self.elf.text().strip()), ("address", self.address.text().strip())):
                if value:
                    source[key] = value
                else:
                    source.pop(key, None)
        else:
            source["port"] = self.port_value() or "probe"
            baud = self.baud.currentText().strip()
            source["baudrate"] = int(baud) if baud.isdigit() else baud
            source["newline"] = self.newline.currentData()
            source["encoding"] = self.encoding.currentData()
        return source


class StepForm(Form):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.sources: dict = {}
        head = QHBoxLayout()
        self.heading = label("", "title")
        head.addWidget(self.heading)
        head.addStretch(1)
        self.layout_.addLayout(head)
        self.hint = label("", "muted", wrap=True)
        self.layout_.addWidget(self.hint)
        grid = self.grid()
        self.label = line_edit()
        self.label.setMaxLength(64)
        self.label.textChanged.connect(lambda _: self.edited())
        grid.addWidget(label("显示名", "field"), 0, 0)
        grid.addWidget(self.label, 0, 1)
        self.parts = QStackedWidget()
        self.layout_.addWidget(self.parts)
        self._pages: dict[str, QWidget] = {}
        self._build_program()
        self._build_reset()
        self._build_source_step()
        self._build_delay()

    def _page(self, kind: str) -> QGridLayout:
        page = QWidget()
        grid = QGridLayout(page)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(1, 1)
        self._pages[kind] = page
        self.parts.addWidget(page)
        return grid

    def _build_program(self) -> None:
        grid = self._page("program")
        self.use_images = QCheckBox("使用烧录页的镜像")
        self.use_images.setToolTip("运行和导出时换成烧录页当前选择的文件和写入地址")
        self.use_images.toggled.connect(self._images_toggled)
        grid.addWidget(self.use_images, 0, 0, 1, 2)
        self.files = QPlainTextEdit()
        self.files.setFont(mono_font())
        self.files.setPlaceholderText("每行一个文件；BIN 文件在路径后加 @ 写入地址，例如 app.bin@0x10000")
        self.files.setFixedHeight(76)
        self.files.textChanged.connect(self.edited)
        grid.addWidget(self.files, 1, 0, 1, 2)
        self.files_browse = button("添加文件…", self._add_files, variant="ghost", icon_name="file")
        grid.addWidget(self.files_browse, 2, 0, 1, 2, Qt.AlignmentFlag.AlignLeft)
        self.preserve = QCheckBox("保留同一擦除块中镜像以外的数据")
        self.reset_before = QCheckBox("烧录前复位并暂停")
        self.run_after = QCheckBox("校验后复位运行")
        for row, box in enumerate((self.preserve, self.reset_before, self.run_after), start=3):
            box.toggled.connect(lambda _: self.edited())
            grid.addWidget(box, row, 0, 1, 2)

    def _images_toggled(self, checked: bool) -> None:
        self.files.setVisible(not checked)
        self.files_browse.setVisible(not checked)
        self.edited()

    def _add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择固件", "", "固件文件 (*.hex *.bin *.elf *.axf *.out);;所有文件 (*)"
        )
        if paths:
            text = self.files.toPlainText().rstrip("\n")
            lines = [native_path(path) for path in paths]
            self.files.setPlainText("\n".join(([text] if text else []) + lines))

    def _build_reset(self) -> None:
        grid = self._page("reset")
        self.halt = QCheckBox("复位后停在复位处（不运行）")
        self.halt.toggled.connect(lambda _: self.edited())
        grid.addWidget(self.halt, 0, 0, 1, 2)

    def _build_source_step(self) -> None:
        """wait, observe and send: a source, maybe a channel, then their own fields."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        for kind in ("wait", "observe", "send"):
            self._pages[kind] = page
        self.parts.addWidget(page)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        self.source = combo()
        self.source.currentIndexChanged.connect(lambda _: self._source_changed())
        self.channel = line_edit(mono=True, width=80)
        self.channel.textChanged.connect(lambda _: self.edited())
        self.channel_label = label("通道", "field")
        grid.addWidget(label("来源", "field"), 0, 0)
        row = QHBoxLayout()
        row.addWidget(self.source, 1)
        row.addSpacing(8)
        row.addWidget(self.channel_label)
        row.addWidget(self.channel)
        grid.addLayout(row, 0, 1)
        # wait: what to wait for and how long
        self.match_label = label("等待", "field")
        self.match_kind = combo()
        self.match_kind.addItem("包含", "contains")
        self.match_kind.addItem("正则", "regex")
        self.match_kind.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.match_kind.currentIndexChanged.connect(lambda _: self.edited())
        self.match_text = line_edit(mono=True, placeholder="例如 RTT ready")
        self.match_text.textChanged.connect(lambda _: self.edited())
        self.match_case = QCheckBox("忽略大小写")
        self.match_case.toggled.connect(lambda _: self.edited())
        self.match_row = QWidget()
        match = QHBoxLayout(self.match_row)
        match.setContentsMargins(0, 0, 0, 0)
        match.setSpacing(6)
        match.addWidget(self.match_kind)
        match.addWidget(self.match_text, 1)
        match.addWidget(self.match_case)
        grid.addWidget(self.match_label, 1, 0)
        grid.addWidget(self.match_row, 1, 1)
        self.time_label = label("超时", "field")
        self.time = seconds_box(1, 3_600_000, 3)
        self.time.valueChanged.connect(lambda _: self.edited())
        grid.addWidget(self.time_label, 2, 0)
        grid.addWidget(self.time, 2, 1, Qt.AlignmentFlag.AlignLeft)
        # send: text or bytes
        self.send_label = label("内容", "field")
        self.send_mode = combo()
        self.send_mode.addItem("文字", "text")
        self.send_mode.addItem("十六进制", "hex")
        self.send_mode.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.send_mode.currentIndexChanged.connect(lambda _: self._send_mode_changed())
        self.send_text = line_edit(mono=True)
        self.send_text.textChanged.connect(lambda _: self.edited())
        self.send_row = QWidget()
        send = QHBoxLayout(self.send_row)
        send.setContentsMargins(0, 0, 0, 0)
        send.setSpacing(6)
        send.addWidget(self.send_mode)
        send.addWidget(self.send_text, 1)
        grid.addWidget(self.send_label, 3, 0)
        grid.addWidget(self.send_row, 3, 1)
        self.fail_label = label("失败条件（只看这个来源）", "field")
        layout.addWidget(self.fail_label)
        self.fail = ConditionList("没有步骤自己的失败条件；流程级失败条件照常检查。")
        self.fail.changed.connect(self.edited)
        layout.addWidget(self.fail)

    def _build_delay(self) -> None:
        grid = self._page("delay")
        self.delay = seconds_box(0, 600_000, 3)
        self.delay.valueChanged.connect(lambda _: self.edited())
        grid.addWidget(label("时长", "field"), 0, 0)
        grid.addWidget(self.delay, 0, 1, Qt.AlignmentFlag.AlignLeft)

    def _is_rtt(self) -> bool:
        source = self.sources.get(self.source.currentData() or "")
        return isinstance(source, dict) and source.get("kind") == "rtt"

    def _source_changed(self) -> None:
        rtt = self._is_rtt()
        self.channel.setVisible(rtt)
        self.channel_label.setVisible(rtt)
        kind = self.data.get("type")
        self.channel.setPlaceholderText("0" if kind == "send" else "任一")
        self.channel.setToolTip(
            "RTT 下行通道，默认 0" if kind == "send" else "RTT 上行通道；不填表示任一通道"
        )
        self.edited()

    def _send_mode_changed(self) -> None:
        hex_mode = self.send_mode.currentData() == "hex"
        self.send_text.setPlaceholderText("例如 01 0A FF" if hex_mode else "例如 selftest\\r\\n")
        self.edited()

    def load(self, step: dict, sources: dict) -> None:
        self._loading = True
        self.data, self.sources = step, sources
        kind = str(step.get("type"))
        self.heading.setText(STEP_NAMES.get(kind, kind))
        self.hint.setText(STEP_HINTS.get(kind, ""))
        self.label.setText(str(step.get("label") or ""))
        self.label.setPlaceholderText(draft_label({**step, "label": ""}, sources))
        self.parts.setCurrentWidget(self._pages[kind])
        if kind == "program":
            use = step.get("use_program_images") is True
            self.use_images.setChecked(use)
            self.files.setVisible(not use)
            self.files_browse.setVisible(not use)
            lines = []
            for item in step.get("files") or []:
                if isinstance(item, dict):
                    base = item.get("base_address")
                    if isinstance(base, int):
                        base = f"0x{base:X}"
                    lines.append(f"{item.get('path', '')}" + (f"@{base}" if base not in (None, "") else ""))
            self.files.setPlainText("\n".join(lines))
            self.preserve.setChecked(step.get("preserve", True) is not False)
            self.reset_before.setChecked(step.get("reset_before", True) is not False)
            self.run_after.setChecked(step.get("run_after", True) is not False)
        elif kind == "reset":
            self.halt.setChecked(step.get("halt") is True)
        elif kind == "delay":
            self.delay.setValue(int(step.get("ms") or 0) / 1000)
        else:
            self.source.clear()
            for name, source in sources.items():
                what = "RTT" if isinstance(source, dict) and source.get("kind") == "rtt" else "串口"
                self.source.addItem(f"{name}（{what}）", name)
            index = self.source.findData(step.get("source"))
            if index < 0 and step.get("source"):
                self.source.addItem(f"{step['source']}（不存在）", step["source"])
                index = self.source.count() - 1
            self.source.setCurrentIndex(index)
            channel = step.get("channel")
            self.channel.setText("" if channel is None else str(channel))
            wait, observe, send = kind == "wait", kind == "observe", kind == "send"
            for widget in (self.match_label, self.match_row):
                widget.setVisible(wait)
            for widget in (self.time_label, self.time):
                widget.setVisible(wait or observe)
            for widget in (self.send_label, self.send_row):
                widget.setVisible(send)
            for widget in (self.fail_label, self.fail):
                widget.setVisible(not send)
            if wait:
                match = step.get("match") if isinstance(step.get("match"), dict) else {}
                regex = "regex" in match
                self.match_kind.setCurrentIndex(1 if regex else 0)
                self.match_text.setText(str(match.get("regex" if regex else "contains", "")))
                self.match_case.setChecked(match.get("ignore_case") is True)
                self.time_label.setText("超时")
                self.time.setRange(0.001, 3600)
                self.time.setValue(int(step.get("timeout_ms") or 10000) / 1000)
            if observe:
                self.time_label.setText("观察时长")
                self.time.setRange(0.001, 3600)
                self.time.setValue(int(step.get("duration_ms") or 3000) / 1000)
            if send:
                hex_mode = "hex" in step
                self.send_mode.setCurrentIndex(1 if hex_mode else 0)
                self.send_text.setText(
                    str(step["hex"]) if hex_mode else escape_text(str(step.get("text", "")))
                )
                self._send_mode_changed_quiet()
            if not send:
                self.fail.set_conditions(step.get("fail") or [])
            rtt = self._is_rtt()
            self.channel.setVisible(rtt)
            self.channel_label.setVisible(rtt)
            self.channel.setPlaceholderText("0" if send else "任一")
        self._loading = False

    def _send_mode_changed_quiet(self) -> None:
        hex_mode = self.send_mode.currentData() == "hex"
        self.send_text.setPlaceholderText("例如 01 0A FF" if hex_mode else "例如 selftest\\r\\n")

    def collect(self) -> dict:
        step = dict(self.data)
        kind = step.get("type")
        text = self.label.text().strip()
        if text:
            step["label"] = text
        else:
            step.pop("label", None)
        if kind == "program":
            if self.use_images.isChecked():
                step["use_program_images"] = True
                step.pop("files", None)
            else:
                step.pop("use_program_images", None)
                files = []
                for line in self.files.toPlainText().splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    path, at, base = line.rpartition("@") if "@" in line else (line, "", "")
                    entry = {"path": path.strip() if at else line}
                    if at and base.strip():
                        entry["base_address"] = base.strip()
                    files.append(entry)
                step["files"] = files
            step["preserve"] = self.preserve.isChecked()
            step["reset_before"] = self.reset_before.isChecked()
            step["run_after"] = self.run_after.isChecked()
        elif kind == "reset":
            if self.halt.isChecked():
                step["halt"] = True
            else:
                step.pop("halt", None)
        elif kind == "delay":
            step["ms"] = round(self.delay.value() * 1000)
        else:
            step["source"] = self.source.currentData() or ""
            channel = self.channel.text().strip()
            if channel and self._is_rtt():
                step["channel"] = int(channel) if channel.isdigit() else channel
            else:
                step.pop("channel", None)
            if kind == "wait":
                match = {self.match_kind.currentData(): self.match_text.text()}
                if self.match_case.isChecked():
                    match["ignore_case"] = True
                step["match"] = match
                step["timeout_ms"] = round(self.time.value() * 1000)
            if kind == "observe":
                step["duration_ms"] = round(self.time.value() * 1000)
            if kind == "send":
                step.pop("text", None)
                step.pop("hex", None)
                if self.send_mode.currentData() == "hex":
                    step["hex"] = self.send_text.text().strip()
                else:
                    step["text"] = unescape(self.send_text.text())
            if kind in ("wait", "observe"):
                step["fail"] = self.fail.conditions()
        return step


# --- the panel ---------------------------------------------------------------------------------------


class FlowPanel(QWidget):
    """Flows of the project: choose, edit, run, and read the result."""

    run_requested = Signal(dict)  # flow_run parameters: flow, base_dir, report_dir
    cancel_requested = Signal()
    snapshot_requested = Signal(str)  # Open in the diagnostics page.
    changed = Signal()

    def __init__(
        self,
        images: Callable[[], list[dict]],
        report_dir: str,
        parent=None,
    ):
        super().__init__(parent)
        self._images = images
        self.ports: Callable[[], list[str]] = lambda: []
        self.elf: Callable[[], str] = lambda: ""
        self.drafts: list[dict] = []
        self.bases: list[str] = []  # Where relative paths of each draft are read from.
        self.default_base = str(Path.home())
        self.reports: dict[int, dict] = {}  # The last report of each draft, in this session.
        self.statuses: dict[int, dict] = {}  # Step index → flow_step event, of the shown run.
        self.running = False
        self._allowed, self._why = True, ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        layout.addWidget(self._build_bar())
        self.banner = Banner()
        layout.addWidget(self.banner)
        body = QHBoxLayout()
        body.setSpacing(16)
        body.addWidget(self._build_list())
        body.addWidget(self._build_editor(), 1)
        layout.addLayout(body)
        layout.addWidget(self._build_result())
        self._default_report_dir = Path(report_dir)  # Saved as "": it follows when the tool moves.
        self.report_dir = report_dir
        self._show_report_dir()
        self._refresh_picker()
        self._select_flow(-1)

    # --- building ----------------------------------------------------------------------------------

    def _build_bar(self) -> QWidget:
        bar = QFrame()
        bar.setProperty("card", True)
        row = QHBoxLayout(bar)
        row.setContentsMargins(16, 12, 16, 12)
        row.setSpacing(8)
        row.addWidget(label("流程", "field"))
        self.picker = combo(elide=True)
        self.picker.setMinimumContentsLength(16)
        self.picker.setPlaceholderText("还没有流程")
        self.picker.currentIndexChanged.connect(self._select_flow)
        row.addWidget(self.picker, 1)
        self.new_button = button("新建", self._new_flow, variant="ghost", icon_name="file")
        row.addWidget(self.new_button)
        self.more_button = button(icon_name="more", variant="ghost", tooltip="复制、导入、导出、删除")
        self.more_menu = QMenu(self.more_button)
        self.copy_action = self.more_menu.addAction("复制流程", self._copy_flow)
        self.import_action = self.more_menu.addAction("导入流程文件…", self._import_flow)
        self.export_action = self.more_menu.addAction("导出为流程文件…", self._export_flow)
        self.more_menu.addSeparator()
        self.delete_action = self.more_menu.addAction("删除流程", self._delete_flow)
        self.more_button.setMenu(self.more_menu)
        row.addWidget(self.more_button)
        row.addSpacing(12)
        self.state_pill = Pill("", "neutral")
        self.state_pill.hide()
        row.addWidget(self.state_pill)
        self.cancel_button = button("取消", self.cancel_requested.emit, icon_name="stop")
        self.cancel_button.hide()
        row.addWidget(self.cancel_button)
        self.run_button = button("运行", self._run, variant="primary", icon_name="play")
        self.run_button.setMinimumWidth(96)
        row.addWidget(self.run_button)
        return bar

    def _build_list(self) -> QWidget:
        frame = QFrame()
        frame.setProperty("card", True)
        frame.setFixedWidth(320)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        self.items = QListWidget()
        self.items.setObjectName("flowItems")
        self.items.setMinimumHeight(360)
        self.items.setIconSize(QSize(16, 16))
        self.items.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.items.setTextElideMode(Qt.TextElideMode.ElideRight)  # The tooltip has the whole line.
        self.items.currentRowChanged.connect(lambda _: self._show_item())
        layout.addWidget(self.items, 1)
        row = QHBoxLayout()
        row.setSpacing(4)
        self.add_step_button = button("步骤", icon_name="plus", variant="ghost", tooltip="添加步骤")
        menu = QMenu(self.add_step_button)
        for kind in STEP_TYPES:
            menu.addAction(STEP_NAMES[kind], lambda kind=kind: self._add_step(kind))
        self.add_step_button.setMenu(menu)
        self.add_source_button = button("来源", icon_name="plus", variant="ghost", tooltip="添加数据来源")
        menu = QMenu(self.add_source_button)
        menu.addAction("RTT", lambda: self._add_source("rtt"))
        menu.addAction("串口", lambda: self._add_source("serial"))
        self.add_source_button.setMenu(menu)
        self.up_button = button(
            icon_name="up", variant="ghost", tooltip="上移步骤", callback=lambda: self._move(-1)
        )
        self.down_button = button(
            icon_name="down", variant="ghost", tooltip="下移步骤", callback=lambda: self._move(1)
        )
        self.remove_button = button(icon_name="trash", variant="ghost", tooltip="删除", callback=self._remove)
        for widget in (self.add_step_button, self.add_source_button):
            row.addWidget(widget)
        row.addStretch(1)
        for widget in (self.up_button, self.down_button, self.remove_button):
            row.addWidget(widget)
        layout.addLayout(row)
        return frame

    def _build_editor(self) -> QWidget:
        frame = QFrame()
        frame.setProperty("card", True)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        self.editors = QStackedWidget()
        self.empty = label("新建一个流程，或从流程文件导入。", "muted", wrap=True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.settings_form = SettingsForm()
        self.source_form = SourceForm(lambda: self.ports(), lambda: self.elf())
        self.step_form = StepForm()
        for widget in (self.empty, self.settings_form, self.source_form, self.step_form):
            self.editors.addWidget(widget)
        self.settings_form.changed.connect(self._settings_edited)
        self.source_form.changed.connect(self._source_edited)
        self.step_form.changed.connect(self._step_edited)
        layout.addWidget(self.editors)
        self.last_run = QFrame()
        last = QVBoxLayout(self.last_run)
        last.setContentsMargins(0, 0, 0, 0)
        last.setSpacing(6)
        last.addWidget(divider())
        head = QHBoxLayout()
        head.addWidget(label("上次运行", "field"))
        self.last_pill = Pill("", "neutral")
        head.addWidget(self.last_pill)
        head.addStretch(1)
        last.addLayout(head)
        self.last_text = QPlainTextEdit()
        self.last_text.setReadOnly(True)
        self.last_text.setFont(mono_font())
        self.last_text.setFixedHeight(120)
        last.addWidget(self.last_text)
        self.last_run.hide()
        layout.addWidget(self.last_run)
        layout.addStretch(1)
        return frame

    def _build_result(self) -> QWidget:
        frame = QFrame()
        frame.setProperty("card", True)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(20, 14, 20, 14)
        layout.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(label("结果", "title"))
        self.result_pill = Pill("尚未运行", "neutral")
        head.addWidget(self.result_pill)
        head.addStretch(1)
        self.open_report = button("打开报告", self._open_report, variant="ghost", icon_name="file")
        self.open_folder = button("打开文件夹", self._open_folder, variant="ghost", icon_name="folder")
        self.open_snapshot = button("在诊断页打开快照", self._snapshot, variant="ghost", icon_name="shield")
        for widget in (self.open_report, self.open_folder, self.open_snapshot):
            widget.hide()
            head.addWidget(widget)
        layout.addLayout(head)
        self.result_text = label("运行后在这里显示结果、失败原因和报告位置。", "secondary", wrap=True)
        self.result_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.result_text)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(label("报告目录", "field"))
        self.report_label = label("", "muted")
        self.report_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(self.report_label, 1)
        self.report_button = button("更改…", self._choose_report_dir, variant="ghost")
        row.addWidget(self.report_button)
        layout.addLayout(row)
        return frame

    # --- flows ---------------------------------------------------------------------------------------

    @property
    def current(self) -> int:
        return self.picker.currentIndex()

    def draft(self) -> dict | None:
        index = self.current
        return self.drafts[index] if 0 <= index < len(self.drafts) else None

    def _refresh_picker(self, select: int | None = None) -> None:
        keep = self.current if select is None else select
        self.picker.blockSignals(True)
        self.picker.clear()
        for draft in self.drafts:
            self.picker.addItem(str(draft.get("name") or "未命名流程"))
        self.picker.setCurrentIndex(min(keep, len(self.drafts) - 1) if self.drafts else -1)
        self.picker.blockSignals(False)
        has = bool(self.drafts)
        for action in (self.copy_action, self.export_action, self.delete_action):
            action.setEnabled(has)
        self._update_actions()

    def _select_flow(self, index: int) -> None:
        self.banner.clear()
        self.statuses = {}
        report = self.reports.get(index)
        if report is not None:
            self.statuses = {step["index"]: step for step in report.get("steps") or []}
        self._fill_items()
        self._show_result(report)

    def add_draft(self, draft: dict, base: str = "") -> None:
        self.drafts.append(copy.deepcopy(draft))
        self.bases.append(base or self.default_base)
        self._refresh_picker(len(self.drafts) - 1)
        self._select_flow(self.current)
        self.changed.emit()

    def _new_flow(self) -> None:
        names = {str(draft.get("name")) for draft in self.drafts}
        name = next(
            n for n in (f"启动检查{'' if i == 1 else f' {i}'}" for i in range(1, 1000)) if n not in names
        )
        self.add_draft(new_flow(name))

    def _copy_flow(self) -> None:
        draft = self.draft()
        if draft is not None:
            copied = copy.deepcopy(draft)
            copied["name"] = f"{draft.get('name', '')} 副本"[:64]
            self.add_draft(copied, self.bases[self.current])

    def _delete_flow(self) -> None:
        index = self.current
        if 0 <= index < len(self.drafts):
            del self.drafts[index]
            del self.bases[index]
            self.reports = {i - (i > index): r for i, r in self.reports.items() if i != index}
            self._refresh_picker(max(0, index - 1))
            self._select_flow(self.current)
            self.changed.emit()

    def _import_flow(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入流程文件", "", "流程文件 (*.json);;所有文件 (*)")
        if path:
            self.import_file(path)

    def import_file(self, path: str) -> bool:
        try:
            with open(path, encoding="utf-8") as handle:
                flow = validate(json.load(handle))
        except (OSError, ValueError) as exc:
            self.banner.show_message("error", "无法导入流程", f"{exc}\n{native_path(path)}")
            return False
        except ToolError as exc:
            self.banner.show_message("error", "流程文件无效", f"{exc}\n{native_path(path)}")
            return False
        # Its relative paths are read from its folder; in the project they become relative to the
        # project file when it is saved.
        folder = str(Path(path).resolve().parent)
        self.add_draft(flow_paths(flow, lambda item: absolute_path(item, folder)), folder)
        self.banner.show_message("success", "已导入流程", f"{flow['name']}：{len(flow['steps'])} 个步骤")
        return True

    def _export_flow(self) -> None:
        draft = self.draft()
        if draft is None:
            return
        try:
            flow = resolve(self.absolute_draft(self.current), self.images())
        except ToolError as exc:
            self._invalid(exc)
            return
        name = re.sub(r'[\\/:*?"<>|]+', "_", flow["name"]).strip() or "flow"
        path, _ = QFileDialog.getSaveFileName(self, "导出流程文件", f"{name}.json", "流程文件 (*.json)")
        if path:
            self.export_file(path, flow)

    def export_file(self, path: str, flow: dict) -> bool:
        """Write ``flow`` with its files relative to the flow file (paths.relative_path, "../" too): the
        command line reads them from there, so the folder can move with the files."""
        folder = str(Path(path).resolve().parent)
        flow = flow_paths(flow, lambda item: relative_path(item, folder, outside=True))
        try:
            Path(path).write_text(json.dumps(flow, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            self.banner.show_message("error", "导出失败", str(exc))
            return False
        self.banner.show_message(
            "success",
            "已导出流程",
            f'{native_path(path)}\n命令行：daplink-flow run "{native_path(path)}" --probe <序列号>',
        )
        return True

    def images(self) -> list[dict]:
        return self._images()

    # --- the list of the flow's parts --------------------------------------------------------------

    def _fill_items(self, select: tuple | None = None) -> None:
        draft = self.draft()
        wanted = select or (
            self.items.currentItem().data(ROLE) if self.items.currentItem() else ("settings",)
        )
        self.items.blockSignals(True)
        self.items.clear()
        if draft is not None:
            sources = draft.get("sources") if isinstance(draft.get("sources"), dict) else {}
            self._header("流程")
            self._item("设置与失败条件", ("settings",), "settings")
            self._header("数据来源")
            if not sources:
                self._hint("没有来源：等待、观察和发送步骤需要 RTT 或串口来源")
            for name, source in sources.items():
                kind = "RTT" if isinstance(source, dict) and source.get("kind") == "rtt" else "串口"
                detail = ""
                if kind == "串口" and isinstance(source, dict):
                    detail = f" · {source.get('port', 'probe')} · {source.get('baudrate', 115200)}"
                self._item(f"{name}（{kind}{detail}）", ("source", name), "terminal")
            self._header("步骤")
            for index, step in enumerate(draft.get("steps") or []):
                self._step_item(index, step, sources)
        target = 0
        for row in range(self.items.count()):
            if self.items.item(row).data(ROLE) == wanted:
                target = row
                break
        else:
            target = next((row for row in range(self.items.count()) if self.items.item(row).data(ROLE)), -1)
        self.items.setCurrentRow(target)
        self.items.blockSignals(False)
        self._show_item()

    def _header(self, text: str) -> None:
        item = QListWidgetItem(text)
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        self.items.addItem(item)

    def _hint(self, text: str) -> None:
        item = QListWidgetItem(text)
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        self.items.addItem(item)

    def _item(self, text: str, key: tuple, icon_name: str) -> QListWidgetItem:
        item = QListWidgetItem(icons.icon(icon_name, theme.current().text_secondary), text)
        item.setData(ROLE, key)
        item.setToolTip(text)
        self.items.addItem(item)
        return item

    def _step_item(self, index: int, step: dict, sources: dict) -> None:
        text = f"{index + 1}. {draft_label(step, sources)}"
        status = self.statuses.get(index)
        kind = str(step.get("type"))
        icon_name, role = STEP_ICONS.get(kind, "chevron"), "text_secondary"  # Not run yet: what it does.
        tip = f"{text}\n{STEP_NAMES.get(kind, '')}"
        if status is not None:
            state = status.get("status", "")
            icon_name, role = STATUS_LOOK.get(state, (icon_name, "text_secondary"))
            text += f"  ·  {STATUS_TEXT.get(state, state)}"
            if "duration_ms" in status:
                text += f" {format_seconds(status['duration_ms'])} 秒"
            tip = f"{tip}：{STATUS_TEXT.get(state, state)}"
        palette = theme.current()
        color = {
            "accent": palette.accent,
            "success": palette.success,
            "danger": palette.danger,
            "warning": palette.warning,
            "muted": palette.text_muted,
        }.get(role, palette.text_secondary)
        item = QListWidgetItem(icons.icon(icon_name, color), text)
        item.setData(ROLE, ("step", index))
        item.setToolTip(tip)
        self.items.addItem(item)

    def selected(self) -> tuple:
        item = self.items.currentItem()
        return item.data(ROLE) if item is not None and item.data(ROLE) else ()

    def _show_item(self) -> None:
        draft = self.draft()
        key = self.selected()
        self.last_run.hide()
        if draft is None or not key:
            self.editors.setCurrentWidget(self.empty)
        elif key[0] == "settings":
            self.settings_form.load(draft)
            self.editors.setCurrentWidget(self.settings_form)
        elif key[0] == "source":
            sources = draft.get("sources") or {}
            self.source_form.load(key[1], dict(sources.get(key[1]) or {}))
            self.editors.setCurrentWidget(self.source_form)
        else:
            steps = draft.get("steps") or []
            if key[1] < len(steps):
                self.step_form.load(dict(steps[key[1]]), dict(draft.get("sources") or {}))
                self.editors.setCurrentWidget(self.step_form)
                self._show_last_run(key[1])
        self._update_actions()

    def _show_last_run(self, index: int) -> None:
        status = self.statuses.get(index)
        if status is None:
            return
        state = status.get("status", "")
        _, role = STATUS_LOOK.get(state, ("", "neutral"))
        self.last_pill.set_state(STATUS_TEXT.get(state, state), {"muted": "neutral"}.get(role, role))
        self.last_text.setPlainText(step_detail(status))
        self.last_run.show()

    def _update_actions(self) -> None:
        draft = self.draft()
        key = self.selected()
        editable = draft is not None and not self.running
        steps = (draft or {}).get("steps") or []
        sources = (draft or {}).get("sources") or {}
        for widget in (self.add_step_button, self.add_source_button):
            widget.setEnabled(editable)
        step = key[1] if key and key[0] == "step" else None
        self.up_button.setEnabled(editable and step is not None and step > 0)
        self.down_button.setEnabled(editable and step is not None and step < len(steps) - 1)
        self.remove_button.setEnabled(
            editable and bool(key) and (key[0] == "source" or (key[0] == "step" and len(steps) > 1))
        )
        serials = sum(1 for s in sources.values() if isinstance(s, dict) and s.get("kind") == "serial")
        menu = self.add_source_button.menu()
        menu.actions()[0].setEnabled(
            not any(isinstance(s, dict) and s.get("kind") == "rtt" for s in sources.values())
        )
        menu.actions()[1].setEnabled(serials < MAX_SERIAL_SOURCES)
        for widget in (self.settings_form, self.source_form, self.step_form):
            widget.setEnabled(editable)
        self.new_button.setEnabled(not self.running)
        self.more_button.setEnabled(not self.running)
        self.picker.setEnabled(not self.running)
        self.run_button.setEnabled(draft is not None and not self.running and self._allowed)
        self.run_button.setToolTip("" if self._allowed else self._why)
        self.cancel_button.setVisible(self.running)

    # --- editing -----------------------------------------------------------------------------------

    def _store(self, draft: dict, select: tuple | None = None) -> None:
        self.drafts[self.current] = draft
        if select is not None or not self.running:
            self._refresh_labels(select)
        self.changed.emit()

    def _refresh_labels(self, select: tuple | None = None) -> None:
        """Item texts follow the edits; the list is rebuilt only when its shape changed."""
        draft = self.draft()
        if draft is None:
            return
        sources = draft.get("sources") or {}
        steps = draft.get("steps") or []
        shape = [self.items.item(row).data(ROLE) for row in range(self.items.count())]
        expected = (
            [("settings",)]
            + [("source", name) for name in sources]
            + [("step", index) for index in range(len(steps))]
        )
        if select is not None or [key for key in shape if key] != expected:
            self._fill_items(select)
            return
        for row in range(self.items.count()):
            key = self.items.item(row).data(ROLE)
            if key and key[0] == "step":
                item = self.items.item(row)
                text = f"{key[1] + 1}. {draft_label(steps[key[1]], sources)}"
                status = self.statuses.get(key[1])
                if status is not None:
                    state = status.get("status", "")
                    text += f"  ·  {STATUS_TEXT.get(state, state)}"
                    if "duration_ms" in status:
                        text += f" {format_seconds(status['duration_ms'])} 秒"
                item.setText(text)
        index = self.current
        if 0 <= index < self.picker.count():
            self.picker.setItemText(index, str(draft.get("name") or "未命名流程"))

    def _settings_edited(self, flow: dict) -> None:
        self._store(flow)

    def _source_edited(self, source: dict) -> None:
        draft = copy.deepcopy(self.draft())
        if draft is None:
            return
        old = self.source_form.original
        new = self.source_form.name.text().strip()
        sources = draft.setdefault("sources", {})
        select = None
        if new != old:
            if not SOURCE_NAME.fullmatch(new) or new in sources:
                self.banner.show_message(
                    "warning",
                    "来源名称无效",
                    f"“{new}”已被使用，或不符合规则：小写字母开头，可含小写字母、数字和下划线，最多 16 个字符。",
                )
                self.source_form.name.setText(old)
                new = old
            else:
                self.banner.clear()
                sources = {(new if key == old else key): value for key, value in sources.items()}
                for step in draft.get("steps") or []:
                    if isinstance(step, dict) and step.get("source") == old:
                        step["source"] = new
                draft["sources"] = sources
                self.source_form.original = new
                select = ("source", new)
        sources[new] = source
        draft["sources"] = sources
        self._store(draft, select)

    def _step_edited(self, step: dict) -> None:
        draft = copy.deepcopy(self.draft())
        key = self.selected()
        if draft is None or not key or key[0] != "step":
            return
        draft["steps"][key[1]] = step
        self._store(draft)

    def _add_step(self, kind: str) -> None:
        draft = copy.deepcopy(self.draft())
        if draft is None:
            return
        steps = draft.setdefault("steps", [])
        key = self.selected()
        at = key[1] + 1 if key and key[0] == "step" else len(steps)
        steps.insert(at, new_step(kind, draft.get("sources") or {}))
        self._forget_run()
        self._store(draft, ("step", at))

    def _add_source(self, kind: str) -> None:
        draft = copy.deepcopy(self.draft())
        if draft is None:
            return
        sources = draft.setdefault("sources", {})
        base = "rtt" if kind == "rtt" else "uart"
        name = next(n for n in (base if i == 1 else f"{base}{i}" for i in range(1, 100)) if n not in sources)
        sources[name] = (
            {"kind": "rtt"} if kind == "rtt" else {"kind": "serial", "port": "probe", "baudrate": 115200}
        )
        self._store(draft, ("source", name))

    def _move(self, offset: int) -> None:
        draft = copy.deepcopy(self.draft())
        key = self.selected()
        if draft is None or not key or key[0] != "step":
            return
        steps = draft["steps"]
        index, target = key[1], key[1] + offset
        if 0 <= target < len(steps):
            steps[index], steps[target] = steps[target], steps[index]
            self._forget_run()
            self._store(draft, ("step", target))

    def _remove(self) -> None:
        draft = copy.deepcopy(self.draft())
        key = self.selected()
        if draft is None or not key:
            return
        if key[0] == "source":
            draft.get("sources", {}).pop(key[1], None)
            self._store(draft, ("settings",))
        elif key[0] == "step" and len(draft.get("steps") or []) > 1:
            del draft["steps"][key[1]]
            self._forget_run()
            self._store(draft, ("step", max(0, key[1] - 1)))

    def _forget_run(self) -> None:
        """Steps moved: the statuses of the last run no longer belong to them."""
        self.statuses = {}
        self.reports.pop(self.current, None)
        self._show_result(None)

    # --- running ------------------------------------------------------------------------------------

    def show_banner(self, level: str, title: str, body: str = "", action=None) -> None:
        """A problem of the run, such as a connection that failed before it started."""
        self.banner.show_message(level, title, body, action)

    def clear_banner(self) -> None:
        self.banner.clear()

    def set_run_allowed(self, allowed: bool, reason: str = "") -> None:
        self._allowed, self._why = allowed, reason
        self._update_actions()

    def _run(self) -> None:
        params = self.run_params()
        if params is not None:
            self.run_requested.emit(params)

    def run_params(self) -> dict | None:
        """flow_run parameters for the shown flow, or None after saying what is wrong."""
        draft = self.draft()
        if draft is None:
            return None
        try:
            flow = resolve(draft, self.images())
        except ToolError as exc:
            self._invalid(exc)
            return None
        self.banner.clear()
        base = self.bases[self.current] if self.current < len(self.bases) else self.default_base
        return {"flow": flow, "base_dir": base, "report_dir": self.report_dir}

    def _invalid(self, exc: ToolError) -> None:
        """Show what is wrong and select the part of the flow it is in."""
        path = str((exc.details or {}).get("path") or "")
        self.banner.show_message("error", "流程需要修改", str(exc))
        match = re.match(r"steps\[(\d+)\]", path)
        if match:
            self._fill_items(("step", int(match.group(1))))
        elif path.startswith("sources."):
            self._fill_items(("source", path.split(".")[1].split("[")[0]))
        elif path:
            self._fill_items(("settings",))

    def run_started(self) -> None:
        self.running = True
        self.statuses = {}
        self.reports.pop(self.current, None)
        self.state_pill.set_state("运行中", "accent")
        self.state_pill.show()
        self.result_pill.set_state("运行中", "accent")
        self.result_text.setText("正在运行…")
        for widget in (self.open_report, self.open_folder, self.open_snapshot):
            widget.hide()
        self._fill_items()

    def step_event(self, event: dict) -> None:
        """A ``flow_step`` event of the running flow."""
        if not self.running or not isinstance(event.get("index"), int):
            return
        self.statuses[event["index"]] = event
        self._refresh_labels()
        key = self.selected()
        if key and key[0] == "step" and key[1] == event["index"]:
            self._show_last_run(key[1])

    def run_finished(self, report: dict | None) -> None:
        """The report of the run, or None when it could not start or the worker stopped."""
        self.running = False
        self.state_pill.hide()
        if report is not None:
            self.reports[self.current] = report
            self.statuses = {step["index"]: step for step in report.get("steps") or []}
        self._fill_items()
        self._show_result(report)
        if report is None:
            self.result_pill.set_state("没有运行", "neutral")
            self.result_text.setText("流程没有开始，原因见上方提示。")

    def _show_result(self, report: dict | None) -> None:
        self._report = report
        for widget in (self.open_report, self.open_folder, self.open_snapshot):
            widget.hide()
        if report is None:
            self.result_pill.set_state("尚未运行", "neutral")
            self.result_text.setText("运行后在这里显示结果、失败原因和报告位置。")
            self._update_actions()
            return
        result = report.get("result", "")
        self.result_pill.set_state(RESULT_TEXT.get(result, result), RESULT_LOOK.get(result, "neutral"))
        lines = []
        reason = report.get("reason")
        if reason:
            step = reason.get("step")
            where = f"第 {step + 1} 步：" if isinstance(step, int) else ""
            lines.append(f"{where}{reason.get('message', '')}（{reason.get('code', '')}）")
        lines.append(f"用时 {format_seconds(report.get('duration_ms') or 0)} 秒")
        files = report.get("files") or {}
        if files.get("report"):
            lines.append(f"报告：{native_path(files['report'])}")
            self.open_report.show()
            self.open_folder.show()
        snapshot = report.get("snapshot") or {}
        if snapshot.get("path"):
            lines.append(f"快照：{native_path(snapshot['path'])}")
            self.open_snapshot.show()
        elif snapshot.get("error"):
            lines.append(f"快照没有读取：{snapshot['error']}")
        self.result_text.setText("\n".join(lines))
        self._update_actions()

    def _open_report(self) -> None:
        path = ((self._report or {}).get("files") or {}).get("report")
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _open_folder(self) -> None:
        path = ((self._report or {}).get("files") or {}).get("report")
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))

    def _snapshot(self) -> None:
        path = ((self._report or {}).get("snapshot") or {}).get("path")
        if path:
            self.snapshot_requested.emit(path)

    def _choose_report_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择报告目录", self.report_dir)
        if path:
            self.report_dir = native_path(path)
            self._show_report_dir()
            self.changed.emit()

    def _show_report_dir(self) -> None:
        self.report_label.setText(native_path(self.report_dir))

    # --- settings ------------------------------------------------------------------------------------

    def absolute_draft(self, index: int) -> dict:
        """Draft ``index`` with relative paths read from the folder it came from."""
        base = self.bases[index] if index < len(self.bases) else self.default_base
        return flow_paths(self.drafts[index], lambda item: absolute_path(item, base))

    def config_data(self) -> list[dict]:
        """The project file's ``flows``: the drafts as edited, with absolute paths (the window keeps
        them relative to the project file or the tool folder when it saves)."""
        return [self.absolute_draft(index) for index in range(len(self.drafts))]

    def apply_config(self, data, base: str = "") -> None:
        """Drafts from a project file; ``base`` is that file's folder, for relative paths."""
        if not isinstance(data, list) or self.running:
            return
        drafts = [copy.deepcopy(item) for item in data if isinstance(item, dict)]
        self.drafts = drafts
        self.bases = [base or self.default_base] * len(drafts)
        self.reports, self.statuses = {}, {}
        self._refresh_picker(0)
        self._select_flow(self.current)

    def view_data(self) -> dict:
        # "" for the default folder, relative inside the tool folder: it follows when the tool moves.
        return {"flow": self.current, "report_dir": saved_dir(self.report_dir, self._default_report_dir)}

    def apply_view(self, data) -> None:
        if not isinstance(data, dict):
            return
        if isinstance(data.get("report_dir"), str):
            self.report_dir = native_path(folder_from(data["report_dir"], self._default_report_dir))
            self._show_report_dir()
        index = data.get("flow")
        if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(self.drafts):
            self.picker.setCurrentIndex(index)


def step_detail(status: dict) -> str:
    """What a step's ``detail`` says, for the "上次运行" box."""
    detail = status.get("detail") or {}
    lines = []
    if "duration_ms" in status:
        lines.append(f"用时 {format_seconds(status['duration_ms'])} 秒")
    error = detail.get("error")
    if isinstance(error, dict):
        lines.append(f"错误：{error.get('message', '')}（{error.get('code') or '—'}）")
    if detail.get("reason"):
        lines.append(
            f"原因：{detail['reason'].get('message', '') if isinstance(detail['reason'], dict) else detail['reason']}"
        )
    matched = detail.get("matched")
    if isinstance(matched, dict):
        partial = "（未结束的行）" if matched.get("partial") else ""
        lines.append(f"匹配：{matched.get('line', '')}{partial}")
        if matched.get("groups"):
            lines.append(f"分组：{', '.join(str(group) for group in matched['groups'])}")
    failed = detail.get("failed_by")
    if isinstance(failed, dict):
        condition = failed.get("condition") or {}
        what = condition.get("contains", condition.get("regex", ""))
        scope = "流程级" if failed.get("from") == "flow" else "步骤"
        lines.append(f"{scope}失败条件“{what}”满足：{failed.get('line', '')}")
    last = detail.get("last_lines")
    if isinstance(last, dict):
        for source, items in last.items():
            lines.append(f"{source} 最后的输出：" if items else f"{source} 没有新的输出")
            for line in (items or [])[-20:]:
                text = line.get("text", "") if isinstance(line, dict) else str(line)
                lines.append(f"  {text}")
    if status.get("type") == "program" and status.get("status") == "passed":
        lines.append(
            f"写入 {detail.get('bytes', 0)} 字节" + ("，已逐字节校验" if detail.get("verified") else "")
        )
    if status.get("type") == "send" and "bytes" in detail:
        lines.append(
            f"发送 {detail['bytes']} 字节" + ("" if detail.get("complete", True) else "（没有全部写出）")
        )
    if status.get("type") == "observe" and status.get("status") == "passed":
        lines.append(f"检查 {detail.get('lines', 0)} 行，没有失败条件")
    if status.get("status") == "running":
        lines.append("运行中…")
    if status.get("status") == "skipped":
        lines.append("前面的步骤没有通过，这一步没有执行。")
    return "\n".join(lines) or STATUS_TEXT.get(status.get("status", ""), "")
