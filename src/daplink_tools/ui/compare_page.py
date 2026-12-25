"""Compare page: two sides, each a firmware file, a backup or the chip, compared byte by byte.

The comparison itself runs in the window's process (core/compare.py). This page only collects the
two sources and shows a result: a summary, the difference runs a page at a time, and the bytes of
both sides next to each other.
"""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QProgressBar,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from daplink_tools.core.compare import MAX_MERGE_GAP, MERGE_GAP, PAGE_LIMIT, WINDOW_LIMIT
from daplink_tools.core.models import ToolError, number
from daplink_tools.core.probes import type_name

from . import theme
from .pages import (
    FIRMWARE_FILTER,
    FIRMWARE_SUFFIXES,
    Page,
    created_text,
    ranges_text,
    state_label,
    watch_number,
)
from .widgets import (
    AutoStack,
    Banner,
    EmptyState,
    FileDropEdit,
    Segmented,
    button,
    byte_color,
    card,
    divider,
    hex_address,
    human_size,
    label,
    line_edit,
    mono_font,
    native_path,
    range_text,
    set_prop,
)

KINDS = ("file", "backup", "chip")
KIND_NAMES = {"file": "文件", "backup": "备份", "chip": "芯片"}
BACKUP_SUFFIXES = (".json", ".hex", ".bin")
BACKUP_FILTER = "备份 (*.backup.json *.hex *.bin);;所有文件 (*)"
JUMP_WINDOW = 512  # Bytes shown around an address typed by hand.
CACHED_PAGES = 8


def run_window(address: int, length: int) -> tuple[int, int]:
    """Whole 16-byte rows around a run with a row of context on each side, at most WINDOW_LIMIT bytes."""
    start = max(0, (address - 16) // 16 * 16)
    end = min(1 << 32, -(-(address + length + 16) // 16) * 16)
    return start, min(WINDOW_LIMIT, end - start)


def source_text(letter: str, info: dict) -> str:
    kind = info.get("kind", "")
    if kind == "chip":
        target = info.get("target") or {}
        probe = info.get("probe") or {}
        parts = [f"{letter} · 芯片 {target.get('name') or target.get('id') or ''}".rstrip()]
        if probe.get("probe_id"):
            parts.append(f"探针 {type_name(probe.get('probe_type') or 'cmsisdap')} {probe['probe_id']}")
        if info.get("read_at"):
            parts.append(f"读取于 {created_text(info['read_at'], seconds=True)}")
        before = state_label(info["state_before"])[0] if info.get("state_before") else ""
        parts.append(
            ("读取时暂停了 CPU" if info.get("halted") else "读取时没有暂停 CPU")
            + (f"（之前{before}）" if before else "")
        )
        return " · ".join(parts)
    parts = [f"{letter} · {KIND_NAMES.get(kind, kind)} {info.get('name', '')}"]
    if info.get("base_address") is not None:
        parts.append(f"BIN 基地址 {hex_address(info['base_address'])}")
    if info.get("created"):
        parts.append(f"创建于 {created_text(info['created'], seconds=True)}")
    if info.get("sha256"):
        parts.append(f"SHA256 {info['sha256'][:16]}…")
    elif kind == "backup":
        parts.append(f"{len(info.get('segments', []))} 个 BIN 文件")
    return " · ".join(parts)


class SidePanel(QFrame):
    """One side of a comparison: which kind of source, and where it is."""

    changed = Signal()

    def __init__(self, letter: str, parent=None):
        super().__init__(parent)
        self.letter = letter
        self.setProperty("card", True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 16)
        layout.setSpacing(12)
        head = QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(label(letter, "title"))
        head.addStretch(1)
        self.kinds = Segmented([KIND_NAMES[kind] for kind in KINDS])
        head.addWidget(self.kinds)
        layout.addLayout(head)
        self.views = AutoStack()
        self.views.addWidget(self._build_file())
        self.views.addWidget(self._build_backup())
        self.views.addWidget(self._build_chip())
        self.kinds.changed.connect(self._kind_changed)
        layout.addWidget(self.views)
        layout.addStretch(1)

    def _path_row(self, edit: FileDropEdit, choose) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(edit, 1)
        row.addWidget(button("选择…", choose, icon_name="folder"))
        edit.textChanged.connect(lambda _: self.changed.emit())
        return row

    def _build_file(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.file = FileDropEdit(FIRMWARE_SUFFIXES)
        self.file.setPlaceholderText("拖入 HEX / BIN / ELF，或点击右侧选择")
        layout.addLayout(self._path_row(self.file, self._choose_file))
        self.base_row = QWidget()
        base = QHBoxLayout(self.base_row)
        base.setContentsMargins(0, 0, 0, 0)
        base.setSpacing(8)
        base.addWidget(label("BIN 基地址", "field"))
        self.base = line_edit("0x00000000", mono=True, width=130)
        watch_number(self.base, "BIN 基地址")
        base.addWidget(self.base)
        base.addStretch(1)
        self.base_row.hide()
        self.file.textChanged.connect(lambda text: self.base_row.setVisible(text.lower().endswith(".bin")))
        layout.addWidget(self.base_row)
        return page

    def _build_backup(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.backup = FileDropEdit(BACKUP_SUFFIXES)
        self.backup.setPlaceholderText("备份的 .backup.json，或它的 .hex、.bin 数据文件")
        layout.addLayout(self._path_row(self.backup, self._choose_backup))
        layout.addWidget(label("比较前先做完整性校验；被修改过的备份不参与比对。", "muted", wrap=True))
        return page

    def _build_chip(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(label("读取芯片上与另一侧相同的地址范围，需要连接目标。", "hint", wrap=True))
        self.halt = QCheckBox("读取时暂停 CPU")
        self.halt.setToolTip("比较代码区时不需要暂停；比较固件运行中会改写的数据时，暂停可以得到一致的快照")
        layout.addWidget(self.halt)
        return page

    def _choose_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, f"选择 {self.letter} 侧固件", self.file.text(), FIRMWARE_FILTER
        )
        if path:
            self.file.setText(native_path(path))

    def _choose_backup(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, f"选择 {self.letter} 侧备份", self.backup.text(), BACKUP_FILTER
        )
        if path:
            self.backup.setText(native_path(path))

    def _kind_changed(self, index: int) -> None:
        self.views.setCurrentIndex(index)
        self.changed.emit()

    def kind(self) -> str:
        return KINDS[self.kinds.currentIndex()]

    def set_kind(self, kind: str) -> None:
        self.kinds.setCurrentIndex(KINDS.index(kind))

    def set_chip_blocked(self, blocked: bool) -> None:
        self.kinds.buttons[2].setEnabled(not blocked)
        self.kinds.buttons[2].setToolTip("另一侧已经是芯片；只能有一侧是芯片" if blocked else "")

    def set_file(self, path: str, base: int | None = None) -> None:
        self.set_kind("file")
        self.file.setText(native_path(path))
        if base is not None:
            self.base.setText(hex_address(base))

    def set_backup(self, path: str) -> None:
        self.set_kind("backup")
        self.backup.setText(native_path(path))

    def spec(self) -> dict:
        kind = self.kind()
        if kind == "chip":
            return {"kind": "chip", "halt": self.halt.isChecked()}
        edit = self.file if kind == "file" else self.backup
        path = edit.text().strip()
        if not path:
            raise ToolError(f"请选择 {self.letter} 侧的{KIND_NAMES[kind]}")
        spec = {"kind": kind, "path": path}
        if kind == "file":
            spec["base_address"] = (
                number(self.base.text(), f"{self.letter} 侧的 BIN 基地址")
                if path.lower().endswith(".bin")
                else None
            )
        return spec

    def config_data(self) -> dict:
        return {
            "kind": self.kind(),
            "file": self.file.text(),
            "base_address": self.base.text(),
            "backup": self.backup.text(),
            "halt": self.halt.isChecked(),
        }

    def apply_config(self, data) -> None:
        data = data if isinstance(data, dict) else {}
        self.file.setText(str(data.get("file") or ""))
        self.base.setText(str(data.get("base_address") or "0x00000000"))
        self.backup.setText(str(data.get("backup") or ""))
        self.halt.setChecked(bool(data.get("halt", False)))
        kind = data.get("kind")
        self.set_kind(kind if kind in KINDS else "file")


class RunsModel(QAbstractTableModel):
    """Difference runs of a comparison, fetched from it a page at a time as rows come into view."""

    HEADERS = ("#", "起始地址", "结束地址", "长度", "不同字节")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.result = None
        self._pages: dict[int, list[dict]] = {}
        self._font = mono_font(12)

    def set_result(self, result) -> None:
        self.beginResetModel()
        self.result, self._pages = result, {}
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() or self.result is None else self.result.run_count

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def run(self, row: int) -> dict | None:
        if self.result is None or not 0 <= row < self.result.run_count:
            return None
        page = row // PAGE_LIMIT
        if page not in self._pages:
            if len(self._pages) >= CACHED_PAGES:
                self._pages.pop(next(iter(self._pages)))
            self._pages[page] = self.result.runs(page * PAGE_LIMIT, PAGE_LIMIT)
        return self._pages[page][row - page * PAGE_LIMIT]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        if role == Qt.ItemDataRole.FontRole:
            return self._font
        if role == Qt.ItemDataRole.ForegroundRole and index.column() == 0:
            return QColor(theme.current().text_muted)
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        run = self.run(index.row())
        if run is None:
            return None
        end = run["address"] + run["length"] - 1
        return [
            str(run["index"] + 1),
            hex_address(run["address"]),
            hex_address(end),
            f"{run['length']:,}",
            f"{run['diff_bytes']:,}",
        ][index.column()]


class DiffHexModel(QAbstractTableModel):
    """Both sides of a window next to each other: address, 16 bytes of A, a gap, 16 bytes of B."""

    GAP = 17

    def __init__(self, parent=None):
        super().__init__(parent)
        self.address = 0
        self.left: list[int | None] = []
        self.right: list[int | None] = []
        self._font = mono_font(12)
        self._bold = mono_font(12)
        self._bold.setWeight(QFont.Weight.Bold)

    def set_window(self, window: dict | None) -> None:
        self.beginResetModel()
        if window is None:
            self.address, self.left, self.right = 0, [], []
        else:
            self.address, self.left, self.right = window["address"], window["left"], window["right"]
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else (len(self.left) + 15) // 16

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else 34

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation != Qt.Orientation.Horizontal or role != Qt.ItemDataRole.DisplayRole:
            return None
        if section == 0:
            return "地址"
        if section == self.GAP:
            return ""
        return f"{(section - 1) % 17 if section < self.GAP else section - 18:X}"

    def _at(self, index) -> tuple[int | None, int | None, int] | None:
        column = index.column()
        if column in (0, self.GAP):
            return None
        offset = index.row() * 16 + (column - 1 if column < self.GAP else column - 18)
        if offset >= len(self.left):
            return None
        return self.left[offset], self.right[offset], column

    def differs(self, row: int, column: int) -> bool:
        cell = self._at(self.index(row, column))
        return cell is not None and None not in cell[:2] and cell[0] != cell[1]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        cell = self._at(index)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignCenter)
        if role == Qt.ItemDataRole.FontRole:
            return self._bold if cell and None not in cell[:2] and cell[0] != cell[1] else self._font
        current = theme.current()
        if index.column() == 0:
            if role == Qt.ItemDataRole.DisplayRole:
                return f"{self.address + index.row() * 16:08X}"
            if role == Qt.ItemDataRole.ForegroundRole:
                return QColor(current.text_muted)
            return None
        if cell is None:
            return None
        left, right, column = cell
        value = left if column < self.GAP else right
        different = left is not None and right is not None and left != right
        if role == Qt.ItemDataRole.DisplayRole:
            return "··" if value is None else f"{value:02X}"
        if role == Qt.ItemDataRole.ForegroundRole:
            if value is None:
                return QColor(current.border_hover)
            return QColor(current.danger) if different else byte_color(value)
        if role == Qt.ItemDataRole.BackgroundRole and different:
            return QColor(current.danger_soft)
        return None


class ComparePage(Page):
    compare_requested = Signal()
    export_requested = Signal()

    def __init__(self, parent=None):
        super().__init__("比对", "比较固件文件、备份或芯片中的内容，按地址列出每一处不同", parent)
        self._result = None
        self._chip_allowed = True
        self._busy = False
        sides = QHBoxLayout()
        sides.setSpacing(12)
        self.left = SidePanel("A")
        self.right = SidePanel("B")
        swap = button(icon_name="compare", variant="ghost", tooltip="交换 A、B 两侧")
        swap.clicked.connect(self._swap)
        sides.addWidget(self.left, 1)
        sides.addWidget(swap, 0, Qt.AlignmentFlag.AlignVCenter)
        sides.addWidget(self.right, 1)
        self.body.addLayout(sides)
        options = QHBoxLayout()
        options.setSpacing(8)
        options.addWidget(label("合并间隔", "field"))
        self.gap = line_edit(str(MERGE_GAP), mono=True, width=70)
        watch_number(self.gap, "合并间隔")
        self.gap.setToolTip(f"两处不同之间相等的字节不超过这个数时，算作同一个差异区（0–{MAX_MERGE_GAP}）")
        options.addWidget(self.gap)
        options.addWidget(label("字节", "field"))
        options.addStretch(1)
        self.compare_button = button(
            "开始比对", self.compare_requested.emit, variant="primary", icon_name="compare", size="large"
        )
        self.compare_button.setMinimumWidth(128)
        options.addWidget(self.compare_button)
        self.body.addLayout(options)
        self.results = AutoStack()
        self.results.addWidget(self._build_placeholder())
        self.results.addWidget(self._build_busy())
        self.results.addWidget(self._build_result())
        self.body.addWidget(self.results, 1)
        for side, other in ((self.left, self.right), (self.right, self.left)):
            side.changed.connect(lambda s=side, o=other: self._side_changed(s, o))
        self._side_changed(self.left, self.right)
        self.right.set_kind("chip")

    # building

    def _build_placeholder(self) -> QWidget:
        frame, layout = card(margins=(20, 22, 20, 22))
        empty = EmptyState(
            "compare",
            "两侧各选一份文件、备份或芯片后点“开始比对”。\n"
            "只比较两侧都有数据的地址；芯片一侧读取另一侧覆盖的地址。",
            "compare",
        )
        self.placeholder = empty.text
        layout.addWidget(empty, 1)
        return frame

    def _build_busy(self) -> QWidget:
        frame, layout = card(margins=(20, 18, 20, 18), spacing=10)
        self.busy_text = label("正在比对…", "secondary")
        layout.addWidget(self.busy_text)
        bar = QProgressBar()
        bar.setRange(0, 0)
        bar.setTextVisible(False)
        bar.setFixedHeight(6)
        layout.addWidget(bar)
        return frame

    def _build_result(self) -> QWidget:
        frame, layout = card(margins=(20, 16, 20, 18), spacing=12)
        self.summary = Banner(closable=False)
        layout.addWidget(self.summary)
        stats = QGridLayout()
        stats.setHorizontalSpacing(32)
        stats.setVerticalSpacing(3)
        self.stats = {}
        for column, (key, title) in enumerate(
            (
                ("overlap", "比对范围"),
                ("diff", "不同字节"),
                ("runs", "差异区"),
                ("first", "第一处不同"),
                ("only_left", "仅 A 有"),
                ("only_right", "仅 B 有"),
            )
        ):
            value = label("—", "statMono" if key == "first" else "stat")
            stats.addWidget(label(title, "key"), 0, column)
            stats.addWidget(value, 1, column)
            self.stats[key] = value
        stats.setColumnStretch(6, 1)
        layout.addLayout(stats)
        self.sources = label("", "muted", wrap=True)
        self.sources.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.sources)
        layout.addWidget(divider())
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(label("差异区", "title"))
        self.runs_note = label("", "muted")
        head.addWidget(self.runs_note)
        head.addStretch(1)
        self.export_button = button(
            "导出报告…",
            self.export_requested.emit,
            icon_name="save",
            tooltip="保存为文本报告，可用表格软件打开",
        )
        head.addWidget(self.export_button)
        layout.addLayout(head)
        self.runs_model = RunsModel(self)
        self.runs = QTableView()
        self.runs.setObjectName("diffRuns")
        self.runs.setModel(self.runs_model)
        self.runs.verticalHeader().hide()
        self.runs.verticalHeader().setDefaultSectionSize(26)
        self.runs.setShowGrid(False)
        self.runs.setWordWrap(False)
        self.runs.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.runs.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.runs.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.runs.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self.runs.horizontalHeader()
        header.setHighlightSections(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.runs.setFixedHeight(header.sizeHint().height() + 7 * 26 + 4)
        self.runs.selectionModel().currentRowChanged.connect(
            lambda current, _: self._run_chosen(current.row())
        )
        layout.addWidget(self.runs)
        view = QHBoxLayout()
        view.setSpacing(8)
        view.addWidget(label("对照", "title"))
        self.window_note = label("", "muted")
        view.addWidget(self.window_note, 1)
        view.addWidget(label("地址", "field"))
        self.jump = line_edit(mono=True, placeholder="0x0000C000", width=130)
        self.jump.returnPressed.connect(self._jump)
        view.addWidget(self.jump)
        view.addWidget(button("显示", self._jump, tooltip="显示这个地址附近两侧的内容"))
        layout.addLayout(view)
        self.legend = label("", "muted", wrap=True)
        layout.addWidget(self.legend)
        self.hex_model = DiffHexModel(self)
        self.hex = QTableView()
        self.hex.setObjectName("hexView")
        self.hex.setProperty("flat", True)
        self.hex.setModel(self.hex_model)
        self.hex.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.hex.verticalHeader().hide()
        self.hex.verticalHeader().setDefaultSectionSize(24)
        self.hex.setShowGrid(False)
        self.hex.setWordWrap(False)
        self.hex.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.hex.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        hex_header = self.hex.horizontalHeader()
        hex_header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        hex_header.setHighlightSections(False)
        hex_header.setMinimumSectionSize(10)
        self.hex.setColumnWidth(0, 88)
        for column in range(1, 34):
            self.hex.setColumnWidth(column, 14 if column == DiffHexModel.GAP else 25)
        layout.addWidget(self.hex, 1)
        return frame

    # sides

    def _side_changed(self, side: SidePanel, other: SidePanel) -> None:
        other.set_chip_blocked(side.kind() == "chip")
        side.set_chip_blocked(other.kind() == "chip")
        self._sync_button()

    def _swap(self) -> None:
        left, right = self.left.config_data(), self.right.config_data()
        for panel in (self.left, self.right):
            panel.set_chip_blocked(False)
        self.left.apply_config(right)
        self.right.apply_config(left)
        self._side_changed(self.left, self.right)

    def uses_chip(self) -> bool:
        return "chip" in (self.left.kind(), self.right.kind())

    def request(self) -> dict:
        left, right = self.left.spec(), self.right.spec()
        if left["kind"] == right["kind"] == "chip":
            raise ToolError("只能有一侧是芯片")
        gap = number(self.gap.text(), "合并间隔")
        if not 0 <= gap <= MAX_MERGE_GAP:
            raise ToolError(f"合并间隔须在 0 到 {MAX_MERGE_GAP} 字节之间")
        return {"left": left, "right": right, "merge_gap": gap}

    def set_chip_allowed(self, allowed: bool) -> None:
        self._chip_allowed = allowed
        self._sync_button()

    def set_busy(self, busy: bool, text: str = "正在比对…") -> None:
        self._busy = busy
        if busy:
            self.busy_text.setText(text)
            self.results.setCurrentIndex(1)
        elif self.results.currentIndex() == 1:
            self.results.setCurrentIndex(2 if self._result is not None else 0)
        self._sync_button()

    def _sync_button(self) -> None:
        self.compare_button.setEnabled(not self._busy and (self._chip_allowed or not self.uses_chip()))

    # result

    def result(self):
        return self._result

    def show_result(self, result) -> None:
        self._result = result
        summary = result.summary()
        if result.equal:
            self.summary.show_message(
                "success", "两侧完全一致", f"比较了 {human_size(summary['overlap_bytes'])}，没有不同的字节。"
            )
        elif not result.diff_bytes:
            self.summary.show_message(
                "info",
                "比对范围内一致",
                "两侧都有数据的地址内容相同，但覆盖的地址不同，见下方“仅 A 有 / 仅 B 有”。",
            )
        else:
            self.summary.show_message("warning", "发现差异", result.result_text())
        self.stats["overlap"].setText(human_size(summary["overlap_bytes"]))
        self.stats["overlap"].setToolTip(ranges_text(summary["overlap"]) or "两侧没有共同的地址")
        self.stats["diff"].setText(f"{summary['diff_bytes']:,}")
        self.stats["runs"].setText(f"{summary['run_count']:,}" + ("+" if summary["runs_truncated"] else ""))
        first = summary["first_difference"]
        self.stats["first"].setText(hex_address(first) if first is not None else "—")
        for key in ("only_left", "only_right"):
            self.stats[key].setText(human_size(summary[f"{key}_bytes"]))
            self.stats[key].setToolTip(ranges_text(summary[key]) or "没有")
        self.sources.setText(
            f"{source_text('A', summary['left'])}\n{source_text('B', summary['right'])}\n"
            f"比对时间 {created_text(summary['compared_at'], seconds=True)} · 合并间隔 {summary['merge_gap']} 字节"
        )
        self.runs_note.setText(
            f"共 {summary['run_count']:,} 个"
            + ("，只记录了前 1,000,000 个" if summary["runs_truncated"] else "")
        )
        self.legend.setText(
            f"左 16 列为 A（{summary['left']['name']}），右 16 列为 B（{summary['right']['name']}）。"
            "不同的字节标红，·· 表示该侧没有这个地址的数据。"
        )
        self.runs_model.set_result(result)
        self.runs.setVisible(result.run_count > 0)
        rows = max(1, min(result.run_count, 7))
        self.runs.setFixedHeight(self.runs.horizontalHeader().sizeHint().height() + rows * 26 + 4)
        self.export_button.setEnabled(True)
        self.results.setCurrentIndex(2)
        if result.run_count:
            self.runs.selectRow(0)
        else:
            first_overlap = summary["overlap"][0]["address"] if summary["overlap"] else 0
            self.show_window(first_overlap // 16 * 16, JUMP_WINDOW)

    def show_failure(self, title: str, message: str) -> None:
        self.set_busy(False)
        self.show_banner("error", title, message)

    def _run_chosen(self, row: int) -> None:
        run = self.runs_model.run(row)
        if run is None:
            return
        start, length = run_window(run["address"], run["length"])
        self.show_window(start, length)
        if run["length"] + 32 > WINDOW_LIMIT:
            self.window_note.setText(
                f"{self.window_note.text()} · 差异区较长，只显示前 {human_size(WINDOW_LIMIT)}，可输入地址查看其它部分"
            )

    def show_window(self, address: int, length: int) -> None:
        if self._result is None:
            return
        length = max(1, min(length, WINDOW_LIMIT, (1 << 32) - address))
        self.hex_model.set_window(self._result.window(address, length))
        rows = max(4, min(self.hex_model.rowCount(), 16))
        self.hex.setFixedHeight(self.hex.horizontalHeader().sizeHint().height() + rows * 24 + 6)
        self.window_note.setText(range_text(address, length))
        self.hex.scrollToTop()

    def _jump(self) -> None:
        if self._result is None:
            return
        try:
            address = number(self.jump.text(), "地址")
        except ToolError as exc:
            set_prop(self.jump, "invalid", True)
            self.jump.setToolTip(str(exc))
            return
        set_prop(self.jump, "invalid", False)
        index = self._result.locate(address)
        if index < self._result.run_count:
            blocker = self.runs.selectionModel().blockSignals(True)
            self.runs.selectRow(index)
            self.runs.selectionModel().blockSignals(blocker)
            self.runs.scrollTo(self.runs_model.index(index, 0))
        start = address // 16 * 16
        self.show_window(start, min(JUMP_WINDOW, (1 << 32) - start))

    def refresh_colors(self) -> None:
        self.runs.viewport().update()
        self.hex.viewport().update()

    # settings

    def config_data(self) -> dict:
        return {
            "left": self.left.config_data(),
            "right": self.right.config_data(),
            "merge_gap": self.gap.text(),
        }

    def apply_config(self, data) -> None:
        data = data if isinstance(data, dict) else {}
        for panel in (self.left, self.right):
            panel.set_chip_blocked(False)
        if isinstance(data.get("left"), dict):
            self.left.apply_config(data["left"])
        if isinstance(data.get("right"), dict):
            self.right.apply_config(data["right"])
        if self.left.kind() == self.right.kind() == "chip":
            self.left.set_kind("file")
        self.gap.setText(str(data.get("merge_gap") or MERGE_GAP))
        self._side_changed(self.left, self.right)


def report_name(when: datetime | None = None) -> str:
    return f"compare-{(when or datetime.now()):%Y%m%d-%H%M%S}.txt"
