"""Backup page: save Flash ranges as HEX or BIN plus a description, list a folder's backups, restore one.

Like the other pages it never talks to the worker. MainWindow reads the target, writes and checks the
files in the background, and restores through prepare and the confirmation dialog (docs/storage-api.md).
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QStyledItemDelegate,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from daplink_tools.core.backup import plan_ranges
from daplink_tools.core.models import ToolError, address_range, number
from daplink_tools.core.probes import type_name

from . import theme
from .pages import DATA_FORMAT_NAMES, Page, created_text, state_label, watch_number
from .widgets import (
    AutoStack,
    ElidedLabel,
    Pill,
    Segmented,
    button,
    card,
    divider,
    human_size,
    label,
    line_edit,
    mono_font,
    native_path,
    range_text,
    set_prop,
)

LIST_STATES = {
    "ok": ("完整", "success"),
    "modified": ("已修改", "danger"),
    "missing": ("缺少数据", "danger"),
    "invalid": ("无法识别", "warning"),
}
DATA_FORMATS = ("ihex", "bin")  # In the order of the format buttons.
FORMAT_HINTS = {
    "ihex": "一个 .hex 文件，自带地址，其它烧录工具可以直接使用",
    "bin": "每段一个 .bin 原始文件，多段时文件名带起始地址",
}
MAX_CUSTOM_RANGES = 16
LIST_ROWS = 6
NOTE_COLUMN, STATE_COLUMN = 5, 6


def data_text(entry: dict) -> str:
    """``HEX``, ``BIN``, or ``BIN × 3`` for a backup kept as three files."""
    files = entry.get("data_files") or []
    name = DATA_FORMAT_NAMES.get(entry.get("format", ""), "—")
    return f"{name} × {len(files)}" if len(files) > 1 else name


class ColoredSelection(QStyledItemDelegate):
    """Keeps an item's own colour on a selected row; the style sheet would paint it in the plain text colour,
    which turns a red "已修改" into ordinary text exactly when the row is being looked at."""

    def initStyleOption(self, option, index) -> None:  # noqa: N802
        super().initStyleOption(option, index)
        color = index.data(Qt.ItemDataRole.ForegroundRole)
        if isinstance(color, QColor):
            option.palette.setColor(QPalette.ColorRole.HighlightedText, color)


def regions_text(ranges: list[dict]) -> str:
    """``RRAM+UICR``; with more ranges than regions the count follows, as in ``RRAM · 3 段``."""
    names = list(dict.fromkeys(str(item.get("region", "")) for item in ranges))
    text = "+".join(names) or "—"
    return f"{text} · {len(ranges)} 段" if len(ranges) > len(names) else text


def read_text(read: dict) -> str:
    before = state_label(read.get("state_before", ""))[0] if read.get("state_before") else "状态未知"
    return f"读取前{before}，" + ("读取时暂停了 CPU" if read.get("halted") else "读取时没有暂停 CPU")


class RangeRows(QWidget):
    """Address ranges typed by hand, one row each: start, length and a remove button."""

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list[tuple[QWidget, object, object]] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(8)
        layout.addLayout(self.rows)
        self.add_button = button(
            "添加范围",
            lambda: self.add_row(),
            variant="ghost",
            icon_name="plus",
            tooltip="按起始地址和长度备份",
        )
        layout.addWidget(self.add_button, 0, Qt.AlignmentFlag.AlignLeft)

    def add_row(self, address: str = "0x00000000", length: str = "0x1000") -> None:
        if len(self._rows) >= MAX_CUSTOM_RANGES:
            return
        row = QWidget()
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(8)
        start = line_edit(address, mono=True, width=130)
        watch_number(start, "起始地址")
        size = line_edit(length, mono=True, width=110)
        watch_number(size, "长度")
        line.addWidget(label("起始", "field"))
        line.addWidget(start)
        line.addSpacing(4)
        line.addWidget(label("长度", "field"))
        line.addWidget(size)
        remove = button(icon_name="x", variant="ghost", tooltip="移除这个范围")
        remove.clicked.connect(lambda: self._remove(row))
        line.addWidget(remove)
        line.addStretch(1)
        for edit in (start, size):
            edit.textChanged.connect(lambda _: self.changed.emit())
        self._rows.append((row, start, size))
        self.rows.addWidget(row)
        self.add_button.setEnabled(len(self._rows) < MAX_CUSTOM_RANGES)
        self.changed.emit()

    def _remove(self, row: QWidget) -> None:
        self._rows = [item for item in self._rows if item[0] is not row]
        row.setParent(None)
        row.deleteLater()
        self.add_button.setEnabled(True)
        self.changed.emit()

    def clear(self) -> None:
        for row, _, _ in list(self._rows):
            self._remove(row)

    def count(self) -> int:
        return len(self._rows)

    def ranges(self) -> list[tuple[int, int]]:
        result = []
        for index, (_, start, size) in enumerate(self._rows, 1):
            address = number(start.text(), f"第 {index} 个自定义范围的起始地址")
            length = number(size.text(), f"第 {index} 个自定义范围的长度")
            address_range(address, length)
            result.append((address, length))
        return result

    def texts(self) -> list[dict]:
        return [{"address": start.text(), "length": size.text()} for _, start, size in self._rows]


class BackupListModel(QAbstractTableModel):
    """What ``list_backups`` found; colours come from the theme when painted, so they follow it."""

    HEADERS = ("创建时间", "目标", "范围", "大小", "格式", "备注", "完整性")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.entries: list[dict] = []

    def set_entries(self, entries: list[dict]) -> None:
        self.beginResetModel()
        self.entries = list(entries)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.entries)

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def _text(self, entry: dict, column: int) -> str:
        if entry.get("state") == "invalid":
            texts = [entry["name"], "—", "—", "—", "—", entry.get("message", ""), LIST_STATES["invalid"][0]]
            return texts[column]
        target = entry.get("target") or {}
        return [
            created_text(entry.get("created", "")),
            target.get("id") or target.get("name") or "—",
            regions_text(entry.get("ranges", [])),
            human_size(entry.get("size", 0)),
            data_text(entry),
            entry.get("note", "") or "—",
            LIST_STATES.get(entry.get("state", ""), ("—", "neutral"))[0],
        ][column]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        entry, column = self.entries[index.row()], index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            return self._text(entry, column)
        if role == Qt.ItemDataRole.ToolTipRole:
            lines = [entry["name"], entry["path"]]
            files = entry.get("data_files") or []
            lines += [item["path"] for item in files[:4]]
            if len(files) > 4:
                lines.append(f"… 另有 {len(files) - 4} 个数据文件")
            if entry.get("message"):
                lines.append(entry["message"])
            return "\n".join(lines)
        if role == Qt.ItemDataRole.ForegroundRole:
            current = theme.current()
            if column == STATE_COLUMN:
                level = LIST_STATES.get(entry.get("state", ""), ("", "neutral"))[1]
                return QColor(
                    {"success": current.success, "danger": current.danger}.get(level, current.warning)
                )
            if column == NOTE_COLUMN and not entry.get("note"):
                return QColor(current.text_muted)
            return QColor(current.text)
        return None

    def entry(self, row: int) -> dict | None:
        return self.entries[row] if 0 <= row < len(self.entries) else None

    def row_of(self, path: str) -> int:
        return next((row for row, entry in enumerate(self.entries) if entry["path"] == path), -1)


class BackupPage(Page):
    backup_requested = Signal()
    restore_requested = Signal()
    compare_requested = Signal()
    refresh_requested = Signal()
    folder_changed = Signal(str)
    selection_changed = Signal(str)  # The chosen backup's description file, or "" for none.

    def __init__(self, parent=None):
        super().__init__(
            "备份与恢复",
            "把 Flash 中的区域保存为 HEX 或 BIN 和描述文件；恢复前完整校验，写入后逐字节读回",
            parent,
        )
        self._regions: list[dict] = []
        self._region_checks: list[tuple[QCheckBox, dict]] = []
        self._wanted: set[str] | None = None  # Region names to tick once the memory map is known.
        self._remembered: set[str] | None = None  # What was ticked before the map went away.
        self._folder = ""
        self._loaded: dict | None = None
        self._range_checks: list[tuple[QCheckBox, dict]] = []
        self._allowed = {"backup": True, "restore": True, "compare": True}
        self.body.addWidget(self._build_new())
        self.body.addWidget(self._build_list())
        self.body.addStretch(1)
        self._update_plan()
        self._sync_actions()

    # building

    def _build_new(self) -> QWidget:
        frame, layout = card(
            "新建备份", "选择要保存的 Flash 区域或地址范围。配置区（如 UICR）可以备份，恢复时不会写入。"
        )
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(1, 1)
        top = Qt.AlignmentFlag.AlignTop
        regions = QWidget()
        self.region_rows = QVBoxLayout(regions)
        self.region_rows.setContentsMargins(0, 3, 0, 0)
        self.region_rows.setSpacing(8)
        self.no_regions = label(
            "连接目标后在这里列出 Flash 区域；也可以只备份下面的自定义范围。", "muted", wrap=True
        )
        self.region_rows.addWidget(self.no_regions)
        grid.addWidget(label("区域", "field"), 0, 0, top)
        grid.addWidget(regions, 0, 1)
        self.custom = RangeRows()
        self.custom.changed.connect(self._update_plan)
        grid.addWidget(label("自定义范围", "field"), 1, 0, top)
        grid.addWidget(self.custom, 1, 1)
        self.note = line_edit(placeholder="可选，例如：升级前、出厂校准数据")
        grid.addWidget(label("备注", "field"), 2, 0)
        grid.addWidget(self.note, 2, 1)
        self.halt = QCheckBox("读取时暂停 CPU")
        self.halt.setChecked(True)
        self.halt.setToolTip(
            "目标运行时先暂停，读完恢复运行，避免读到固件正在改写的数据。\n目标原本就暂停时保持暂停。"
        )
        grid.addWidget(self.halt, 3, 1)
        kept = QHBoxLayout()
        kept.setSpacing(12)
        self.format = Segmented([DATA_FORMAT_NAMES[name] for name in DATA_FORMATS])
        self.format.setToolTip("备份数据的文件格式；两种格式的描述文件和完整性校验相同，都可以恢复和比对")
        self.format.changed.connect(lambda _: self._update_plan())
        kept.addWidget(self.format)
        self.format_hint = label("", "muted")
        kept.addWidget(self.format_hint, 1)
        grid.addWidget(label("格式", "field"), 4, 0)
        grid.addLayout(kept, 4, 1)
        folder = QHBoxLayout()
        folder.setSpacing(8)
        self.folder_label = ElidedLabel("", "secondary")
        folder.addWidget(self.folder_label, 1)
        folder.addWidget(
            button("更改…", self._choose_folder, icon_name="folder", tooltip="选择保存备份的目录")
        )
        folder.addWidget(
            button("打开", self._open_folder, variant="ghost", tooltip="在资源管理器中打开备份目录")
        )
        grid.addWidget(label("保存到", "field"), 5, 0)
        grid.addLayout(folder, 5, 1)
        layout.addLayout(grid)
        layout.addWidget(divider())
        footer = QHBoxLayout()
        footer.setSpacing(12)
        self.plan = label("", "hint", wrap=True)
        footer.addWidget(self.plan, 1)
        self.backup_button = button(
            "备份",
            self.backup_requested.emit,
            variant="primary",
            icon_name="archive",
            tooltip="读取所选范围并保存",
        )
        self.backup_button.setMinimumWidth(96)
        footer.addWidget(self.backup_button)
        layout.addLayout(footer)
        return frame

    def _build_list(self) -> QWidget:
        frame, layout = card(margins=(20, 16, 20, 18), spacing=12)
        head = QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(label("已有备份", "title"))
        self.count = label("", "muted")
        head.addWidget(self.count)
        head.addStretch(1)
        self.refresh_button = button(
            "刷新",
            self.refresh_requested.emit,
            variant="ghost",
            icon_name="refresh",
            tooltip="重新读取备份目录",
        )
        head.addWidget(self.refresh_button)
        layout.addLayout(head)
        self.list_views = AutoStack()
        self.list_empty = label("", "muted", wrap=True)
        self.list_views.addWidget(self.list_empty)
        self.model = BackupListModel(self)
        self.table = QTableView()
        self.table.setObjectName("backupList")
        self.table.setModel(self.model)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setItemDelegate(ColoredSelection(self.table))
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        for column in range(len(BackupListModel.HEADERS)):
            header.setSectionResizeMode(
                column,
                QHeaderView.ResizeMode.Stretch
                if column == NOTE_COLUMN
                else QHeaderView.ResizeMode.ResizeToContents,
            )
        self.table.selectionModel().currentRowChanged.connect(
            lambda current, _: self._row_chosen(current.row())
        )
        self.list_views.addWidget(self.table)
        layout.addWidget(self.list_views)

        self.detail = QWidget()
        detail = QVBoxLayout(self.detail)
        detail.setContentsMargins(0, 4, 0, 0)
        detail.setSpacing(10)
        detail.addWidget(divider())
        title = QHBoxLayout()
        title.setSpacing(8)
        self.detail_name = ElidedLabel("", "name")
        title.addWidget(self.detail_name, 1)
        self.detail_state = Pill("", "neutral")
        title.addWidget(self.detail_state)
        detail.addLayout(title)
        self.detail_info = label("", "muted", wrap=True)
        self.detail_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        detail.addWidget(self.detail_info)
        self.detail_note = label("", "hint", wrap=True)
        detail.addWidget(self.detail_note)
        self.check = label("", "hint", wrap=True)
        detail.addWidget(self.check)
        ranges = QWidget()
        self.range_rows = QVBoxLayout(ranges)
        self.range_rows.setContentsMargins(0, 0, 0, 0)
        self.range_rows.setSpacing(6)
        detail.addWidget(ranges)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.run_after = QCheckBox("完成后复位运行")
        self.run_after.setChecked(True)
        self.run_after.setToolTip(
            "恢复并校验后复位目标，固件重新启动并读取恢复的数据。\n"
            "不勾选时目标保持暂停，可以先检查；之后请用复位而不是继续运行，\n"
            "否则固件可能把内存中的旧数据写回 Flash。"
        )
        actions.addWidget(self.run_after)
        actions.addStretch(1)
        self.compare_button = button(
            "与芯片比对",
            self.compare_requested.emit,
            icon_name="compare",
            tooltip="读取芯片上相同的地址，与这份备份逐字节比较",
        )
        self.restore_button = button(
            "恢复…",
            self.restore_requested.emit,
            variant="primary",
            icon_name="upload",
            tooltip="把勾选的范围写回芯片：先确认，再擦写并逐字节读回校验",
        )
        actions.addWidget(self.compare_button)
        actions.addWidget(self.restore_button)
        detail.addLayout(actions)
        self.detail.hide()
        layout.addWidget(self.detail)
        return frame

    # new backup

    def set_regions(self, regions: list[dict]) -> None:
        flash = [region for region in regions if region.get("kind") == "flash"]
        if [r["name"] for r in flash] == [r["name"] for _, r in self._region_checks]:
            self._regions = list(regions)
            return
        if self._region_checks:
            self._remembered = set(self.checked_regions())
        if self._wanted is not None:
            checked, self._wanted = self._wanted, None
        elif self._remembered is not None:
            checked = self._remembered
        else:
            # The first memory map: offer the whole erasable Flash, the usual "back up the chip".
            checked = {r["name"] for r in flash if r.get("erasable", True)}
        for box, _ in self._region_checks:
            box.parentWidget().setParent(None)
        self._region_checks = []
        self._regions = list(regions)
        for region in flash:
            row = QWidget()
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(10)
            box = QCheckBox(region["name"])
            box.setChecked(region["name"] in checked)
            box.toggled.connect(lambda _: self._update_plan())
            line.addWidget(box)
            line.addWidget(
                label(
                    f"{range_text(region['start'], region['length'])} · {human_size(region['length'])}",
                    "mono",
                )
            )
            if not region.get("erasable", True):
                note = Pill("配置区 · 只备份、不恢复", "warning")
                note.setToolTip("配置区可以备份和比对；恢复时不会写入，与烧录的规则相同")
                line.addWidget(note)
            line.addStretch(1)
            self.region_rows.addWidget(row)
            self._region_checks.append((box, region))
        self.no_regions.setVisible(not flash)
        self._update_plan()

    def checked_regions(self) -> list[str]:
        return [region["name"] for box, region in self._region_checks if box.isChecked()]

    def set_folder(self, folder: str) -> None:
        self._folder = native_path(folder)
        self.folder_label.setText(self._folder)

    def folder(self) -> str:
        return self._folder

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择备份目录", self._folder)
        if folder and native_path(folder) != self._folder:
            self.set_folder(folder)
            self.folder_changed.emit(self._folder)

    def _open_folder(self) -> None:
        try:
            Path(self._folder).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.show_banner("error", "无法打开备份目录", str(exc))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(self._folder))

    def backup_request(self) -> dict:
        ranges = [
            (region["start"], region["length"]) for box, region in self._region_checks if box.isChecked()
        ]
        ranges += self.custom.ranges()
        if not ranges:
            raise ToolError("请勾选要备份的区域，或添加自定义范围")
        if not self._folder:
            raise ToolError("请先选择保存备份的目录")
        return {
            "ranges": ranges,
            "halt": self.halt.isChecked(),
            "note": self.note.text().strip(),
            "format": self.data_format(),
        }

    def data_format(self) -> str:
        return DATA_FORMATS[max(0, self.format.currentIndex())]

    def _update_plan(self) -> None:
        kept = self.data_format()
        self.format_hint.setText(FORMAT_HINTS[kept])
        try:
            request = self.backup_request()
            # With the memory map known, show what the backup will really be: ranges split where regions
            # meet, one BIN file each; mistakes such as RAM or overlaps show before anything is read.
            pieces = len(plan_ranges(request["ranges"], self._regions)) if self._regions else None
        except ToolError as exc:
            self.plan.setText(str(exc))
            set_prop(self.plan, "role", "danger" if self.custom.count() else "hint")
            return
        ranges = request["ranges"]
        names = self.checked_regions()
        custom = self.custom.count()
        parts = ["、".join(names)] if names else []
        if custom:
            parts.append(f"{custom} 段自定义范围")
        total = sum(length for _, length in ranges)
        if kept == "ihex":
            files = "保存为一个 HEX 文件"
        elif pieces is None:
            files = "保存为 BIN 文件，每段一个"
        else:
            files = f"保存为 {pieces} 个 BIN 文件" if pieces > 1 else "保存为一个 BIN 文件"
        self.plan.setText(f"将读取 {' 和 '.join(parts)}，共 {human_size(total)}（{total:,} 字节），{files}。")
        set_prop(self.plan, "role", "hint")

    # list and details

    def show_scanning(self) -> None:
        if not self.model.entries:
            self.list_empty.setText("正在读取备份目录…")
            self.list_views.setCurrentIndex(0)

    def show_list(self, entries: list[dict]) -> None:
        selected = self.selected_path()
        self.model.set_entries(entries)
        self.count.setText(f"{len(entries)} 份" if entries else "")
        if not entries:
            self.list_empty.setText("这个目录中还没有备份。新建的备份会出现在这里。")
            self.list_views.setCurrentIndex(0)
        else:
            self.list_views.setCurrentIndex(1)
            rows = min(len(entries), LIST_ROWS)
            header = self.table.horizontalHeader().sizeHint().height()
            self.table.setFixedHeight(header + rows * self.table.verticalHeader().defaultSectionSize() + 4)
        row = self.model.row_of(selected) if selected else -1
        if row >= 0:
            self.table.selectRow(row)
        else:
            self.table.clearSelection()
            self.table.setCurrentIndex(QModelIndex())
            if selected:
                self._row_chosen(-1)

    def select(self, path: str) -> None:
        row = self.model.row_of(path)
        if row >= 0:
            self.table.selectRow(row)
            self.table.scrollTo(self.model.index(row, 0))

    def selected_path(self) -> str:
        entry = (
            self.model.entry(self.table.currentIndex().row()) if self.table.currentIndex().isValid() else None
        )
        return entry["path"] if entry else ""

    def _row_chosen(self, row: int) -> None:
        entry = self.model.entry(row)
        self._loaded = None
        self._clear_ranges()
        if entry is None:
            self.detail.hide()
            self.selection_changed.emit("")
            self._sync_actions()
            return
        self.detail.show()
        self.detail_name.setText(entry["name"])
        level = LIST_STATES.get(entry.get("state", ""), ("", "neutral"))
        self.detail_state.set_state(*level)
        if entry.get("state") == "invalid":
            self.detail_info.setText(entry["path"])
            self.detail_note.hide()
        else:
            self._describe(entry)
        self.show_checking()
        self.selection_changed.emit(entry["path"])
        self._sync_actions()

    def _describe(self, entry: dict) -> None:
        target = entry.get("target") or {}
        probe = entry.get("probe") or {}
        parts = [f"创建于 {created_text(entry.get('created', ''), seconds=True)}"]
        if target.get("id") or target.get("name"):
            parts.append(f"目标 {target.get('name') or target.get('id')}（{target.get('id', '')}）")
        if probe.get("probe_id"):
            parts.append(f"探针 {type_name(probe.get('probe_type') or 'cmsisdap')} {probe['probe_id']}")
        parts.append(read_text(entry.get("read") or {}))
        files = entry.get("data_files") or []
        if entry.get("sha256"):
            data = f"{data_text(entry)}，SHA256 {entry['sha256'][:16]}…"
        else:
            data = f"{len(files)} 个 BIN 文件，每段一个"
        parts.append(f"{human_size(entry.get('size', 0))}，{data}")
        self.detail_info.setText(" · ".join(parts))
        self.detail_note.setText(f"备注：{entry['note']}" if entry.get("note") else "")
        self.detail_note.setVisible(bool(entry.get("note")))

    def show_checking(self) -> None:
        self.check.setText("正在校验完整性：数据文件、覆盖的地址和每一段的 SHA256…")
        set_prop(self.check, "role", "hint")

    def show_backup(self, summary: dict) -> None:
        """The fully checked backup: its ranges can now be chosen for restoring."""
        self._loaded = summary
        self._describe(summary)
        self.detail_state.set_state("完整", "success")
        files = summary.get("data_files") or []
        if summary.get("format") == "bin":
            checked = f"{len(files)} 个 BIN 文件" if len(files) > 1 else "BIN 文件"
            self.check.setText(f"完整性校验通过：{checked}的大小和 SHA256 都与描述一致。")
        else:
            self.check.setText(
                f"完整性校验通过：数据文件和 {len(summary['ranges'])} 段内容的 SHA256 都与描述一致。"
            )
        set_prop(self.check, "role", "hint")
        self._clear_ranges()
        split = summary.get("format") == "bin" and len(files) == len(summary["ranges"])
        for position, item in enumerate(summary["ranges"]):
            row = QWidget()
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(10)
            box = QCheckBox(range_text(item["address"], item["length"]))
            box.setFont(mono_font(12))
            if split:
                box.setToolTip(f"数据文件：{files[position]['file']}")
            box.setChecked(not item["config"])
            box.setEnabled(not item["config"])
            box.toggled.connect(lambda _: self._sync_actions())
            line.addWidget(box)
            line.addWidget(label(f"{human_size(item['length'])} · {item['region']}", "muted"))
            if item["config"]:
                line.addWidget(Pill("配置区 · 不恢复", "warning"))
            line.addStretch(1)
            self.range_rows.addWidget(row)
            self._range_checks.append((box, item))
        self._sync_actions()

    def show_backup_error(self, message: str) -> None:
        self._loaded = None
        self._clear_ranges()
        self.detail_state.set_state("不能使用", "danger")
        self.check.setText(message)
        set_prop(self.check, "role", "danger")
        self._sync_actions()

    def _clear_ranges(self) -> None:
        for box, _ in self._range_checks:
            box.parentWidget().setParent(None)
        self._range_checks = []

    def loaded(self) -> dict | None:
        return self._loaded

    def restore_params(self) -> dict:
        if self._loaded is None:
            raise ToolError("请先选择一份通过完整性校验的备份")
        chosen = [item["index"] for box, item in self._range_checks if box.isChecked()]
        if not chosen:
            raise ToolError("请至少勾选一段要恢复的范围；配置区不会被恢复")
        return {
            "kind": "restore",
            "path": self._loaded["path"],
            "ranges": chosen,
            "run_after": self.run_after.isChecked(),
        }

    def set_actions(self, backup: bool, restore: bool, compare: bool) -> None:
        self._allowed = {"backup": backup, "restore": restore, "compare": compare}
        self._sync_actions()

    def _sync_actions(self) -> None:
        loaded = self._loaded is not None
        self.backup_button.setEnabled(self._allowed["backup"])
        self.restore_button.setEnabled(
            self._allowed["restore"] and loaded and any(box.isChecked() for box, _ in self._range_checks)
        )
        self.compare_button.setEnabled(self._allowed["compare"] and loaded)

    def refresh_colors(self) -> None:
        self.table.viewport().update()

    # settings

    def config_data(self) -> dict:
        return {
            "regions": self.checked_regions(),
            "ranges": self.custom.texts(),
            "halt": self.halt.isChecked(),
            "format": self.data_format(),
            "run_after": self.run_after.isChecked(),
        }

    def apply_config(self, data) -> None:
        data = data if isinstance(data, dict) else {}
        regions = data.get("regions")
        if isinstance(regions, list):
            wanted = {str(name) for name in regions}
            if self._region_checks:
                for box, region in self._region_checks:
                    box.setChecked(region["name"] in wanted)
            else:
                self._wanted = wanted
        self.custom.clear()
        for item in data.get("ranges") or []:
            if isinstance(item, dict):
                self.custom.add_row(str(item.get("address", "0x00000000")), str(item.get("length", "0x1000")))
        self.halt.setChecked(bool(data.get("halt", True)))
        kept = data.get("format")
        self.format.setCurrentIndex(DATA_FORMATS.index(kept) if kept in DATA_FORMATS else 0)
        self.run_after.setChecked(bool(data.get("run_after", True)))
        self._update_plan()
