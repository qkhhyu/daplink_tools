"""Reusable widgets and small formatting helpers shared by the pages."""

from __future__ import annotations

import os

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStackedLayout,
    QStyle,
    QStyleOptionComboBox,
    QStylePainter,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from . import icons, theme

# --- formatting -------------------------------------------------------------------------------


def native_path(path: str) -> str:
    """Qt dialogs and drops give forward slashes; show and store paths the way the OS writes them."""
    return os.path.normpath(path) if path else ""


def human_size(count: int) -> str:
    if count < 1024:
        return f"{count} B"
    for unit in ("KiB", "MiB", "GiB"):
        count /= 1024
        if count < 1024 or unit == "GiB":
            return f"{count:.1f} {unit}" if count < 100 else f"{count:.0f} {unit}"
    return f"{count:.0f} GiB"


def hex_address(value: int) -> str:
    return f"0x{value:08X}"


def range_text(address: int, length: int) -> str:
    return f"{hex_address(address)} – {hex_address(address + length - 1)}"


def mono_font(pixel_size: int = 12) -> QFont:
    font = QFont()
    font.setFamilies(theme.MONO_FAMILIES)
    font.setPixelSize(pixel_size)
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font


# --- small builders ---------------------------------------------------------------------------


def set_prop(widget: QWidget, name: str, value) -> None:
    """Change a stylesheet property and re-polish so the new rule applies immediately."""
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def label(text: str = "", role: str | None = None, wrap: bool = False) -> QLabel:
    result = QLabel(text)
    if role:
        result.setProperty("role", role)
    result.setWordWrap(wrap)
    return result


def button(
    text: str = "",
    callback=None,
    *,
    variant: str | None = None,
    icon_name: str | None = None,
    icon_role: str | None = None,
    tooltip: str = "",
    size: str | None = None,
) -> QPushButton:
    result = QPushButton(text)
    result.setCursor(Qt.CursorShape.PointingHandCursor)
    if variant:
        result.setProperty("variant", variant)
    if size:
        result.setProperty("size", size)
    if not text:
        result.setProperty("iconOnly", True)
    if icon_name:
        default_role = {"primary": "accent_text", "danger": "danger"}.get(variant or "", "text_secondary")
        icons.bind(result, icon_name, icon_role or default_role)
    if tooltip:
        result.setToolTip(tooltip)
        result.setAccessibleName(tooltip)
    if callback:
        result.clicked.connect(callback)
    return result


class ElidedCombo(QComboBox):
    """A list whose current text ends in "…" where it does not fit, rather than being cut off."""

    def shown_text(self) -> str:
        """The current text as drawn: elided to the text field, or the placeholder."""
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        return self._fit(option)

    def _fit(self, option: QStyleOptionComboBox) -> str:
        if self.currentIndex() < 0 and self.placeholderText():
            return self.placeholderText()
        field = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox, option, QStyle.SubControl.SC_ComboBoxEditField, self
        )
        room = field.width() - 4  # The label keeps a pixel or two from each edge.
        if not option.currentIcon.isNull():
            room -= option.iconSize.width() + 4
        return self.fontMetrics().elidedText(option.currentText, Qt.TextElideMode.ElideRight, max(room, 0))

    def paintEvent(self, event) -> None:  # noqa: N802
        # As QComboBox paints itself, with the text elided.
        painter = QStylePainter(self)
        painter.setPen(self.palette().color(QPalette.ColorRole.Text))
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        if self.currentIndex() < 0 and self.placeholderText():
            option.palette.setBrush(QPalette.ColorRole.ButtonText, option.palette.placeholderText())
        option.currentText = self._fit(option)
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, option)


def combo(editable: bool = False, *, elide: bool = False) -> QComboBox:
    """A drop-down list. ``elide``: a long current text ends in "…" (not for editable lists)."""
    result = ElidedCombo() if elide and not editable else QComboBox()
    result.setView(QListView())  # Lets the stylesheet style popup items.
    result.setEditable(editable)
    result.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    return result


def line_edit(
    text: str = "", *, mono: bool = False, placeholder: str = "", width: int | None = None
) -> QLineEdit:
    result = QLineEdit(text)
    if mono:
        result.setProperty("mono", True)
    if placeholder:
        result.setPlaceholderText(placeholder)
    if width:
        result.setFixedWidth(width)
    return result


def card(title: str = "", subtitle: str = "", margins=(20, 18, 20, 18), spacing: int = 14):
    frame = QFrame()
    frame.setProperty("card", True)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    if title:
        header = QVBoxLayout()
        header.setSpacing(3)
        header.addWidget(label(title, "title"))
        if subtitle:
            header.addWidget(label(subtitle, "muted", wrap=True))
        layout.addLayout(header)
    return frame, layout


def divider() -> QFrame:
    line = QFrame()
    line.setProperty("divider", True)
    return line


def vline() -> QFrame:
    line = QFrame()
    line.setObjectName("vline")
    line.setFixedHeight(20)
    return line


class _CurrentPageLayout(QStackedLayout):
    """Sized by the page on show only.

    QStackedLayout takes the largest page, and for the height at a given width it asks every page,
    hidden ones too. Next to wrapping text that height wins, so a one-line state stretched to the
    height of a table on another page.
    """

    def sizeHint(self) -> QSize:  # noqa: N802
        # As a layout item would: a page with a fixed height (a short table) asks for that height.
        page = self.currentWidget()
        if page is None:
            return QSize(0, 0)
        hint = page.sizeHint().expandedTo(page.minimumSizeHint())
        return hint.boundedTo(page.maximumSize()).expandedTo(page.minimumSize())

    def minimumSize(self) -> QSize:  # noqa: N802
        page = self.currentWidget()
        return page.minimumSizeHint().expandedTo(page.minimumSize()) if page else QSize(0, 0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        page = self.currentWidget()
        return page is not None and page.hasHeightForWidth()

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        page = self.currentWidget()
        return page.heightForWidth(width) if page else -1


class AutoStack(QWidget):
    """Pages on top of each other, sized by the one on show, so a one-line state does not reserve a
    table's height. Offers the QStackedWidget calls the pages use."""

    currentChanged = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pages = _CurrentPageLayout(self)
        self._pages.setContentsMargins(0, 0, 0, 0)
        self._pages.currentChanged.connect(self._changed)

    def _changed(self, index: int) -> None:
        self._pages.invalidate()
        self.updateGeometry()
        self.currentChanged.emit(index)

    def addWidget(self, page: QWidget) -> int:  # noqa: N802
        return self._pages.addWidget(page)

    def count(self) -> int:
        return self._pages.count()

    def currentIndex(self) -> int:  # noqa: N802
        return self._pages.currentIndex()

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        self._pages.setCurrentIndex(index)

    def currentWidget(self) -> QWidget | None:  # noqa: N802
        return self._pages.currentWidget()

    def widget(self, index: int) -> QWidget | None:
        return self._pages.widget(index)


class _ColumnLayout(QVBoxLayout):
    def __init__(self, max_width: int):
        super().__init__()
        self.max_width = max_width

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - wrap text at the column's real width
        return super().heightForWidth(min(width, self.max_width))


class _Column(QWidget):
    def __init__(self, max_width: int):
        super().__init__()
        self.setMaximumWidth(max_width)

    def sizeHint(self):  # noqa: N802 - with AlignHCenter this asks for the full column width
        return QSize(self.maximumWidth(), super().sizeHint().height())


def centered_column(host: QWidget, margins=(28, 22, 28, 22), max_width: int = 1120) -> QVBoxLayout:
    """Lay ``host`` out as a centred column, so wide windows do not stretch cards edge to edge."""
    row = QHBoxLayout(host)
    row.setContentsMargins(*margins)
    column = _Column(max_width)
    layout = _ColumnLayout(max_width)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(16)
    column.setLayout(layout)
    row.addWidget(column, 1, Qt.AlignmentFlag.AlignHCenter)
    return layout


class Pill(QLabel):
    def __init__(self, text: str = "", level: str = "neutral", parent=None):
        super().__init__(text, parent)
        self.setProperty("pill", level)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def set_state(self, text: str, level: str) -> None:
        self.setText(text)
        set_prop(self, "pill", level)


class LinkPill(Pill):
    """A pill that can be clicked, for example to open the page behind a background state."""

    clicked = Signal()

    def __init__(self, text: str = "", level: str = "neutral", parent=None):
        super().__init__(text, level, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class Dot(QLabel):
    def __init__(self, level: str = "neutral", parent=None):
        super().__init__(parent)
        self.setFixedSize(8, 8)
        self.setProperty("dot", level)

    def set_level(self, level: str) -> None:
        set_prop(self, "dot", level)


class ElidedLabel(QLabel):
    """Shows as much of a long path as fits; the full text stays available as a tooltip."""

    def __init__(
        self, text: str = "", role: str | None = None, mode=Qt.TextElideMode.ElideMiddle, parent=None
    ):
        super().__init__(parent)
        self._full = ""
        self._mode = mode
        if role:
            self.setProperty("role", role)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(60)
        self.setText(text)

    def setText(self, text: str) -> None:  # noqa: N802 - Qt naming
        self._full = text
        self.setToolTip(text)
        self._elide()
        self.updateGeometry()

    def full_text(self) -> str:
        return self._full

    def sizeHint(self):  # noqa: N802 - wants the whole text; the layout may give less.
        hint = super().sizeHint()
        return QSize(self.fontMetrics().horizontalAdvance(self._full) + 4, hint.height())

    def minimumSizeHint(self):  # noqa: N802
        return QSize(self.minimumWidth(), super().minimumSizeHint().height())

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._elide()

    def _elide(self) -> None:
        width = max(10, self.width())
        text = self.fontMetrics().elidedText(self._full, self._mode, width)
        # A lone "…" tells nothing: show nothing then (the tooltip keeps the whole text).
        super().setText("" if text == "\u2026" and self._full != text else text)


class Banner(QFrame):
    """Inline result or problem message, so routine failures never need a modal dialog."""

    ICONS = {"info": "info", "success": "success", "warning": "alert", "error": "error"}
    ROLES = {"info": "accent", "success": "success", "warning": "warning", "error": "danger"}

    def __init__(self, closable: bool = True, parent=None):
        super().__init__(parent)
        self.setObjectName("banner")
        self.setProperty("level", "info")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 10, 10)
        layout.setSpacing(10)
        self.icon = QLabel()
        self.icon.setFixedSize(18, 18)
        layout.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(2)
        self.title = QLabel()
        self.title.setObjectName("bannerTitle")
        self.title.setWordWrap(True)
        self.body = QLabel()
        self.body.setObjectName("bannerBody")
        self.body.setWordWrap(True)
        self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        text.addWidget(self.title)
        text.addWidget(self.body)
        layout.addLayout(text, 1)
        self._action = None
        self.action_button = button(callback=lambda: self._action and self._action())
        self.action_button.hide()
        layout.addWidget(self.action_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.close_button = button(callback=self.clear, icon_name="x", variant="ghost", tooltip="关闭提示")
        self.close_button.setVisible(closable)
        layout.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)
        self.hide()

    @property
    def level(self) -> str:
        return self.property("level")

    def show_message(self, level: str, title: str, body: str = "", action=None) -> None:
        """``action``: ``(text, callback)`` for a button beside the message, such as opening the details."""
        set_prop(self, "level", level)
        set_prop(self.title, "level", level)
        icons.rebind(self.icon, self.ICONS[level], self.ROLES[level])
        self.title.setText(title)
        self.body.setText(body)
        self.body.setVisible(bool(body))
        self._action = action[1] if action else None
        self.action_button.setText(action[0] if action else "")
        self.action_button.setVisible(bool(action))
        self.show()

    def text(self) -> str:
        return f"{self.title.text()}\n{self.body.text()}".strip()

    def clear(self) -> None:
        self.hide()


class Segmented(QFrame):
    changed = Signal(int)

    def __init__(self, labels: list[str], parent=None):
        super().__init__(parent)
        self.setObjectName("segmented")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(2)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons: list[QPushButton] = []
        for index, text in enumerate(labels):
            item = QPushButton(text)
            item.setObjectName("segment")
            item.setCheckable(True)
            item.setCursor(Qt.CursorShape.PointingHandCursor)
            self.group.addButton(item, index)
            layout.addWidget(item)
            self.buttons.append(item)
        self.buttons[0].setChecked(True)
        self.group.idClicked.connect(self.changed.emit)

    def currentIndex(self) -> int:  # noqa: N802
        return self.group.checkedId()

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        if index != self.currentIndex():
            self.buttons[index].setChecked(True)
            self.changed.emit(index)


class Popover(QWidget):
    """A floating panel anchored to a button; closes when the user clicks elsewhere."""

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.frame = QFrame()
        self.frame.setObjectName("popover")
        outer.addWidget(self.frame)
        self.body = QVBoxLayout(self.frame)
        self.body.setContentsMargins(18, 16, 18, 16)
        self.body.setSpacing(12)

    def show_below(self, anchor: QWidget) -> None:
        self.adjustSize()
        point = anchor.mapToGlobal(QPoint(anchor.width() - self.width(), anchor.height() + 6))
        screen = anchor.screen().availableGeometry()
        point.setX(max(screen.left() + 8, min(point.x(), screen.right() - self.width() - 8)))
        self.move(point)
        self.show()


class FileDropEdit(QLineEdit):
    file_dropped = Signal(str)

    def __init__(self, suffixes: tuple[str, ...], parent=None):
        super().__init__(parent)
        self.suffixes = suffixes
        self.setAcceptDrops(True)

    def _accepts(self, event) -> str | None:
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile() and urls[0].toLocalFile().lower().endswith(self.suffixes):
            return native_path(urls[0].toLocalFile())
        return None

    def dragEnterEvent(self, event):  # noqa: N802
        if self._accepts(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):  # noqa: N802
        path = self._accepts(event)
        if path:
            self.setText(path)
            self.file_dropped.emit(path)
            event.acceptProposedAction()


# --- memory visualisation ---------------------------------------------------------------------


# Several images on one map: distinct hues that read on both themes; overlaps use the danger colour.
IMAGE_COLORS = ("#2563EB", "#0D9488", "#9333EA", "#D97706", "#DB2777", "#0891B2", "#65A30D", "#7C3AED")


def image_color(index: int) -> str:
    return IMAGE_COLORS[index % len(IMAGE_COLORS)]


class MemoryMapBar(QWidget):
    """Shows where an image lands inside each memory region it touches."""

    ROW = 46
    BAR = 12

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self._rows: list[dict] = []
        self._names: list[str] = []
        self._overlaps: list[dict] = []
        self.setFixedHeight(0)

    def set_layout(
        self, segments: list[dict], regions: list[dict], names: list[str] = (), overlaps: list[dict] = ()
    ) -> None:
        """``names``: the images, when there are several; ``segments[*]["image"]`` picks the colour.
        ``overlaps``: ranges claimed by two images, drawn in red."""
        self._names = list(names)
        self._overlaps = list(overlaps)
        rows: dict = {}
        for segment in segments:
            start, end = segment["address"], segment["address"] + segment["length"]
            region = next((r for r in regions if r["start"] <= start < r["start"] + r["length"]), None)
            if region is None:
                key = ("image", 0)
                row = rows.setdefault(
                    key, {"name": "镜像范围", "start": start, "end": end, "spans": [], "exact": False}
                )
                row["start"], row["end"] = min(row["start"], start), max(row["end"], end)
            else:
                key = ("region", region["start"])
                row = rows.setdefault(
                    key,
                    {
                        "name": region["name"],
                        "start": region["start"],
                        "end": region["start"] + region["length"],
                        "spans": [],
                        "exact": True,
                    },
                )
            row["spans"].append((start, end, segment.get("image", 0)))
        for row in rows.values():
            if not row["exact"]:  # Without a memory map, frame the image itself on 4 KiB bounds.
                row["start"] = row["start"] // 4096 * 4096
                row["end"] = -(-row["end"] // 4096) * 4096
        self._rows = sorted(rows.values(), key=lambda row: row["start"])
        self.setFixedHeight(len(self._rows) * self.ROW)
        self.update()

    def rows(self) -> list[dict]:
        return self._rows

    def _bar_rect(self, index: int) -> QRectF:
        return QRectF(0.5, index * self.ROW + 20.5, self.width() - 1.0, self.BAR)

    def _x(self, row: dict, address: int, rect: QRectF) -> float:
        span = max(1, row["end"] - row["start"])
        return rect.left() + (address - row["start"]) / span * rect.width()

    def paintEvent(self, event):  # noqa: N802
        current = theme.current()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        small = QFont(self.font())
        small.setPixelSize(12)
        mono = mono_font(11)
        for index, row in enumerate(self._rows):
            rect = self._bar_rect(index)
            used = sum(end - start for start, end, _ in row["spans"])
            total = row["end"] - row["start"]
            painter.setFont(small)
            painter.setPen(QColor(current.text))
            title = row["name"]
            painter.drawText(
                QRectF(0, index * self.ROW, self.width() * 0.5, 18), Qt.AlignmentFlag.AlignLeft, title
            )
            name_width = painter.fontMetrics().horizontalAdvance(title)
            painter.setFont(mono)
            painter.setPen(QColor(current.text_muted))
            painter.drawText(
                QRectF(name_width + 10, index * self.ROW + 1, self.width() * 0.6, 18),
                Qt.AlignmentFlag.AlignLeft,
                range_text(row["start"], total),
            )
            painter.setFont(small)
            usage = f"{human_size(used)} / {human_size(total)}" + (
                f" · {used / total:.0%}" if row["exact"] and total else ""
            )
            painter.drawText(
                QRectF(0, index * self.ROW, self.width(), 18), Qt.AlignmentFlag.AlignRight, usage
            )
            clip = QPainterPath()
            clip.addRoundedRect(rect, 4, 4)
            painter.setClipPath(clip)
            painter.fillRect(rect, QColor(current.surface_alt))
            several = len(self._names) > 1
            for start, end, image in row["spans"]:
                left = self._x(row, start, rect)
                right = max(left + 2.0, self._x(row, end, rect))
                color = image_color(image) if several else current.accent
                painter.fillRect(QRectF(left, rect.top(), right - left, rect.height()), QColor(color))
            for overlap in self._overlaps:
                start, end = overlap["address"], overlap["address"] + overlap["length"]
                if start < row["end"] and end > row["start"]:
                    left = self._x(row, max(start, row["start"]), rect)
                    right = max(left + 3.0, self._x(row, min(end, row["end"]), rect))
                    painter.fillRect(
                        QRectF(left, rect.top(), right - left, rect.height()), QColor(current.danger)
                    )
            painter.setClipping(False)
            painter.setPen(QPen(QColor(current.border_strong), 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect, 4, 4)
        painter.end()

    def mouseMoveEvent(self, event):  # noqa: N802
        position = event.position()
        index = int(position.y() // self.ROW)
        if 0 <= index < len(self._rows):
            row = self._rows[index]
            rect = self._bar_rect(index)
            address = row["start"] + (position.x() - rect.left()) / max(1.0, rect.width()) * (
                row["end"] - row["start"]
            )
            slack = 0.01 * (row["end"] - row["start"])
            for overlap in self._overlaps:
                start, end = overlap["address"], overlap["address"] + overlap["length"]
                if start - slack <= address <= end:
                    names = " 与 ".join(self._name(index) for index in overlap["images"])
                    QToolTip.showText(
                        event.globalPosition().toPoint(),
                        f"重叠：{names}\n{range_text(start, end - start)}\n{end - start:,} 字节",
                        self,
                    )
                    return
            for start, end, image in row["spans"]:
                if start - slack <= address <= end:
                    owner = f"{self._name(image)}\n" if len(self._names) > 1 else ""
                    QToolTip.showText(
                        event.globalPosition().toPoint(),
                        f"{owner}{range_text(start, end - start)}\n{end - start:,} 字节",
                        self,
                    )
                    return
        QToolTip.hideText()

    def _name(self, index: int) -> str:
        return self._names[index] if 0 <= index < len(self._names) else f"镜像 {index + 1}"


class HexTableModel(QAbstractTableModel):
    """Virtual hex view; keeps the full read data but renders a bounded preview."""

    PREVIEW_BYTES = 65536

    def __init__(self, parent=None):
        super().__init__(parent)
        self.address = 0
        self.raw = b""
        self._font = mono_font(12)

    def set_data(self, address: int, data: bytes) -> None:
        self.beginResetModel()
        self.address, self.raw = address, data
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        if parent.isValid():
            return 0
        return (min(len(self.raw), self.PREVIEW_BYTES) + 15) // 16

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else 18

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation != Qt.Orientation.Horizontal:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return "地址" if section == 0 else "ASCII" if section == 17 else f"{section - 1:X}"
        if role == Qt.ItemDataRole.TextAlignmentRole and section == 17:
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        offset, column = index.row() * 16, index.column()
        if role == Qt.ItemDataRole.FontRole:
            return self._font
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if column == 17:
                return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignCenter)
        if role == Qt.ItemDataRole.ForegroundRole:
            current = theme.current()
            if column == 0:
                return QColor(current.text_muted)
            if column == 17:
                return QColor(current.text_secondary)
            at = offset + column - 1
            # Erased flash reads 0xFF; fading it makes written data stand out.
            if at < len(self.raw) and self.raw[at] == 0xFF:
                return QColor(current.border_hover)
            return QColor(current.text)
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if column == 0:
            return f"{self.address + offset:08X}"
        if column == 17:
            return "".join(chr(byte) if 32 <= byte < 127 else "·" for byte in self.raw[offset : offset + 16])
        at = offset + column - 1
        return f"{self.raw[at]:02X}" if at < len(self.raw) else ""

    def dump(self, limit: int | None = None) -> str:
        data = self.raw if limit is None else self.raw[:limit]
        lines = []
        for offset in range(0, len(data), 16):
            chunk = data[offset : offset + 16]
            lines.append(f"{self.address + offset:08X}  {' '.join(f'{byte:02X}' for byte in chunk)}")
        return "\n".join(lines)


class Console(QPlainTextEdit):
    """Operation log with coloured levels; keeps one terminal palette in both themes."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("console")
        self.setReadOnly(True)
        self.setMaximumBlockCount(5000)
        self.setFont(mono_font(12))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self._lines = 0

    @staticmethod
    def _format(color: str, bold: bool = False) -> QTextCharFormat:
        result = QTextCharFormat()
        result.setForeground(QColor(color))
        if bold:
            result.setFontWeight(QFont.Weight.DemiBold)
        return result

    def append_entry(self, timestamp: str, level: str, message: str) -> None:
        bar = self.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 4
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if self._lines:
            cursor.insertBlock()
        palette = theme.CONSOLE
        cursor.insertText(f"{timestamp}  ", self._format(palette["muted"]))
        cursor.insertText(f"{level:<7} ", self._format(palette.get(level, palette["text"]), bold=True))
        message_color = palette[level] if level in {"ERROR", "WARNING", "SUCCESS"} else palette["text"]
        if level == "DEBUG":
            message_color = palette["muted"]
        cursor.insertText(message, self._format(message_color))
        self._lines += 1
        if follow:
            bar.setValue(bar.maximum())

    def clear(self) -> None:
        super().clear()
        self._lines = 0
