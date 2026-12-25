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
    QPixmap,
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

from daplink_tools.core.partitions import ROLE_NAMES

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
        default_role = {"primary": "accent_text", "danger": "danger"}.get(
            variant or "", icons.CONTROL_ROLES.get(icon_name, "text_secondary")
        )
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


class EmptyState(QWidget):
    """What goes where content will appear: an icon on the page's soft hue, and one or two lines."""

    def __init__(self, glyph: str, text: str, section: str = "", parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        layout.addStretch(1)
        self.badge = QLabel()
        self.badge.setObjectName("emptyBadge")
        self.badge.setFixedSize(48, 48)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if section:
            self.badge.setProperty("section", section)
        icons.bind(self.badge, glyph, f"section:{section}" if section else "text_muted", size=22)
        layout.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignHCenter)
        # Full width with centred lines: an alignment in the layout would give a wrapping label the
        # width of its size hint, and a height that cuts off its last line.
        self.text = label(text, "muted", wrap=True)
        self.text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.text)
        layout.addStretch(1)


def byte_color(value: int) -> QColor:
    """Hex views fade the bytes that are usually filler, so data stands out: erased Flash (0xFF) most,
    zeros less."""
    current = theme.current()
    if value == 0xFF:
        return QColor(current.border_hover)
    return QColor(current.text_muted if value == 0 else current.text)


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

# Partition roles (core/partitions.py): hues of the validated categorical palette, stepped for each
# theme's surface. In real layouts the neighbours are boot|app, app|secure, app|slot, slot|storage and
# app|storage; each pair clears CVD ΔE 11 and normal-vision ΔE 19 (docs/ui-design.md#烧录页).
PARTITION_COLORS = {
    "light": {
        "boot": "#ee7fac",
        "app": "#257de0",
        "secure": "#f47230",
        "slot": "#00b894",
        "storage": "#f2a600",
        "other": "#8790a1",
    },
    "dark": {
        "boot": "#e24d8b",
        "app": "#338ced",
        "secure": "#e76624",
        "slot": "#00a888",
        "storage": "#d28e05",
        "other": "#7e8797",
    },
}
PARTITION_TINT = {"light": 0.22, "dark": 0.32}  # How much of the hue an unwritten partition keeps.


def image_color(index: int) -> str:
    return IMAGE_COLORS[index % len(IMAGE_COLORS)]


def partition_color(role: str) -> str:
    colors = PARTITION_COLORS["dark" if theme.current().name == "dark" else "light"]
    return colors.get(role, colors["other"])


def partition_tint(role: str) -> QColor:
    """The role's hue mixed into the card surface: the part of a partition the image leaves alone."""
    current = theme.current()
    amount = PARTITION_TINT["dark" if current.name == "dark" else "light"]
    hue, surface = QColor(partition_color(role)), QColor(current.surface)
    return QColor(*(round(b + (a - b) * amount) for a, b in zip(hue.getRgb()[:3], surface.getRgb()[:3])))


def swatch(color, size: int = 10, ratio: float = 1.0) -> QPixmap:
    """A small rounded square of ``color``, for legends and table rows."""
    pixels = max(1, round(size * ratio))
    result = QPixmap(pixels, pixels)
    result.fill(Qt.GlobalColor.transparent)
    painter = QPainter(result)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    painter.drawRoundedRect(QRectF(0, 0, pixels, pixels), pixels * 0.3, pixels * 0.3)
    painter.end()
    result.setDevicePixelRatio(ratio)
    return result


def partition_areas(partitions: list[dict]) -> list[dict]:
    """Without the target's memory map: one area per partition region, framing its partitions. Ones
    with no region (inferred from the image) leave the image to frame itself."""
    areas: dict = {}
    for partition in partitions:
        if not partition["region"]:
            continue
        start, end = partition["address"], partition["address"] + partition["size"]
        area = areas.setdefault(partition["region"], {"start": start, "end": end})
        area["start"], area["end"] = min(area["start"], start), max(area["end"], end)
    return [{"name": name, **area} for name, area in areas.items()]


def union_size(ranges) -> int:
    """Bytes covered by ``(start, end)`` ranges, counting overlaps once."""
    total, reach = 0, None
    for start, end in sorted(ranges):
        if reach is None or start > reach:
            total += end - start
            reach = end
        elif end > reach:
            total += end - reach
            reach = end
    return total


def split_by_partitions(start: int, end: int, partitions: list[dict]) -> list[tuple]:
    """``(start, end, partition or None)`` pieces of a range, cut where ``partitions`` (in address
    order) begin and end."""
    pieces, cursor = [], start
    for partition in partitions:
        low, high = partition["address"], partition["address"] + partition["size"]
        if high <= cursor or low >= end:
            continue
        if low > cursor:
            pieces.append((cursor, low, None))
            cursor = low
        stop = min(end, high)
        pieces.append((cursor, stop, partition))
        cursor = stop
        if cursor >= end:
            break
    if cursor < end:
        pieces.append((cursor, end, None))
    return pieces


class MemoryMapBar(QWidget):
    """Shows where an image lands inside each memory region it touches.

    With partitions (the build's table, or ones inferred from the image), each partition is drawn in
    its role's colour: solid where the image writes, pale where it does not, with the partition names
    under the bar and a legend below. Several images then take the partitions' colours too; the table
    and the tooltip name the image.
    """

    TITLE = 20  # The row's title line; the bar starts below it.
    BAR = 12
    PARTITION_BAR = 18
    LABELS = 18  # Partition names under the bar.
    GAP = 14
    LEGEND = 24

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self._rows: list[dict] = []
        self._names: list[str] = []
        self._overlaps: list[dict] = []
        self._legend: list[str] = []
        self._legend_top = 0.0
        self.setFixedHeight(0)

    def set_layout(
        self,
        segments: list[dict],
        regions: list[dict],
        names: list[str] = (),
        overlaps: list[dict] = (),
        partitions: list[dict] = (),
    ) -> None:
        """``names``: the images, when there are several; ``segments[*]["image"]`` picks the colour.
        ``overlaps``: ranges claimed by two images, drawn in red. ``partitions``: the build's
        partition table (core/partitions.py), drawn under the image."""
        self._names = list(names)
        self._overlaps = list(overlaps)
        partitions = sorted(partitions, key=lambda item: item["address"])
        areas = [{"name": r["name"], "start": r["start"], "end": r["start"] + r["length"]} for r in regions]
        if not areas:
            areas = partition_areas(partitions)
        rows: dict = {}
        for segment in segments:
            start, end = segment["address"], segment["address"] + segment["length"]
            area = next((a for a in areas if a["start"] <= start < a["end"]), None)
            if area is None:
                key = ("image", 0)
                row = rows.setdefault(
                    key, {"name": "镜像范围", "start": start, "end": end, "spans": [], "exact": False}
                )
                row["start"], row["end"] = min(row["start"], start), max(row["end"], end)
            else:
                key = ("region", area["start"])
                row = rows.setdefault(
                    key,
                    {
                        "name": area["name"],
                        "start": area["start"],
                        "end": area["end"],
                        "spans": [],
                        "exact": True,
                    },
                )
            row["spans"].append((start, end, segment.get("image", 0)))
        top = 0.0
        self._rows = sorted(rows.values(), key=lambda row: row["start"])
        for row in self._rows:
            if not row["exact"]:  # Without a memory map, frame the image itself on 4 KiB bounds.
                row["start"] = row["start"] // 4096 * 4096
                row["end"] = -(-row["end"] // 4096) * 4096
            row["partitions"] = [
                p for p in partitions if p["address"] < row["end"] and p["address"] + p["size"] > row["start"]
            ]
            row["pieces"] = [
                (low, high, image, partition)
                for start, end, image in row["spans"]
                for low, high, partition in split_by_partitions(start, end, row["partitions"])
            ]
            row["top"] = top
            row["height"] = self.TITLE + (self.PARTITION_BAR + self.LABELS if row["partitions"] else self.BAR)
            top += row["height"] + self.GAP
        roles = {p["role"] for row in self._rows for p in row["partitions"]}
        if roles and any(p is None for row in self._rows for *_, p in row["pieces"]):
            roles.add("other")  # Data in no partition is drawn in the neutral hue.
        self._legend = [role for role in PARTITION_COLORS["light"] if role in roles]
        self._legend_top = top - self.GAP + 6
        height = (self._legend_top + self.LEGEND) if self._legend else max(0.0, top - self.GAP)
        self.setFixedHeight(round(height))
        self.update()

    def rows(self) -> list[dict]:
        return self._rows

    def partitions(self) -> list[dict]:
        """The partitions drawn, in address order."""
        return [p for row in self._rows for p in row["partitions"]]

    def _bar_rect(self, row: dict) -> QRectF:
        height = self.PARTITION_BAR if row["partitions"] else self.BAR
        return QRectF(0.5, row["top"] + self.TITLE + 0.5, self.width() - 1.0, height)

    def _x(self, row: dict, address: int, rect: QRectF) -> float:
        span = max(1, row["end"] - row["start"])
        offset = min(max(address, row["start"]), row["end"]) - row["start"]
        return rect.left() + offset / span * rect.width()

    def _color(self, image: int, partition: dict | None) -> QColor:
        """With partitions, the partition's role, so the map matches its legend; otherwise the image's
        colour when there are several, else the accent."""
        if self._legend:
            return QColor(partition_color(partition["role"] if partition else "other"))
        if len(self._names) > 1:
            return QColor(image_color(image))
        return QColor(theme.current().accent)

    def paintEvent(self, event):  # noqa: N802
        current = theme.current()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        small = QFont(self.font())
        small.setPixelSize(12)
        tiny = QFont(self.font())
        tiny.setPixelSize(11)
        mono = mono_font(11)
        for row in self._rows:
            rect = self._bar_rect(row)
            used = union_size((start, end) for start, end, _ in row["spans"])
            total = row["end"] - row["start"]
            painter.setFont(small)
            painter.setPen(QColor(current.text))
            title = row["name"]
            painter.drawText(QRectF(0, row["top"], self.width() * 0.5, 18), Qt.AlignmentFlag.AlignLeft, title)
            name_width = painter.fontMetrics().horizontalAdvance(title)
            painter.setFont(mono)
            painter.setPen(QColor(current.text_muted))
            painter.drawText(
                QRectF(name_width + 10, row["top"] + 1, self.width() * 0.6, 18),
                Qt.AlignmentFlag.AlignLeft,
                range_text(row["start"], total),
            )
            painter.setFont(small)
            usage = f"{human_size(used)} / {human_size(total)}" + (
                f" · {used / total:.0%}" if row["exact"] and total else ""
            )
            painter.drawText(QRectF(0, row["top"], self.width(), 18), Qt.AlignmentFlag.AlignRight, usage)
            clip = QPainterPath()
            clip.addRoundedRect(rect, 4, 4)
            painter.setClipPath(clip)
            painter.fillRect(rect, QColor(current.surface_alt))
            for partition in row["partitions"]:
                left = self._x(row, partition["address"], rect)
                right = self._x(row, partition["address"] + partition["size"], rect)
                painter.fillRect(
                    QRectF(left, rect.top(), right - left, rect.height()), partition_tint(partition["role"])
                )
            for start, end, image, partition in row["pieces"]:
                left = self._x(row, start, rect)
                right = max(left + 2.0, self._x(row, end, rect))
                painter.fillRect(
                    QRectF(left, rect.top(), right - left, rect.height()), self._color(image, partition)
                )
            for overlap in self._overlaps:
                start, end = overlap["address"], overlap["address"] + overlap["length"]
                if start < row["end"] and end > row["start"]:
                    left = self._x(row, start, rect)
                    right = max(left + 3.0, self._x(row, end, rect))
                    painter.fillRect(
                        QRectF(left, rect.top(), right - left, rect.height()), QColor(current.danger)
                    )
            # A 2 px gap of card surface where one partition ends and the next begins.
            edges = {p["address"] for p in row["partitions"]} | {
                p["address"] + p["size"] for p in row["partitions"]
            }
            for edge in sorted(edges):
                if row["start"] < edge < row["end"]:
                    x = self._x(row, edge, rect)
                    painter.fillRect(QRectF(x - 1.0, rect.top(), 2.0, rect.height()), QColor(current.surface))
            painter.setClipping(False)
            painter.setPen(QPen(QColor(current.border_strong), 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect, 4, 4)
            if row["partitions"]:
                self._paint_names(painter, row, rect, tiny)
        if self._legend:
            self._paint_legend(painter, tiny)
        painter.end()

    def _paint_names(self, painter: QPainter, row: dict, rect: QRectF, font: QFont) -> None:
        """Each partition's name under it, where it fits; the tooltip and the table name the rest."""
        current = theme.current()
        painter.setFont(font)
        metrics = painter.fontMetrics()
        written = {id(p) for *_, p in row["pieces"] if p is not None}
        for partition in row["partitions"]:
            left = self._x(row, partition["address"], rect)
            right = self._x(row, partition["address"] + partition["size"], rect)
            room = right - left - 4
            text = partition["name"]
            if metrics.horizontalAdvance(text) > room:
                if room < 56:
                    continue
                text = metrics.elidedText(text, Qt.TextElideMode.ElideRight, int(room))
            painter.setPen(QColor(current.text_secondary if id(partition) in written else current.text_muted))
            painter.drawText(
                QRectF(left + 2, rect.bottom() + 3, room, self.LABELS - 3),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                text,
            )

    def _paint_legend(self, painter: QPainter, font: QFont) -> None:
        current = theme.current()
        painter.setFont(font)
        metrics = painter.fontMetrics()
        top = self._legend_top
        x = 0.0
        for role in self._legend:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(partition_color(role)))
            painter.drawRoundedRect(QRectF(x, top + 4, 10, 10), 3, 3)
            painter.setPen(QColor(current.text_secondary))
            name = ROLE_NAMES[role]
            painter.drawText(
                QRectF(x + 15, top, 200, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, name
            )
            x += 15 + metrics.horizontalAdvance(name) + 16
        # The key to solid and pale, in a neutral hue so it is not read as one of the roles.
        keys = (("写入", QColor(partition_color("other"))), ("不写入", partition_tint("other")))
        right = float(self.width())
        for text, color in reversed(keys):
            width = metrics.horizontalAdvance(text)
            right -= width
            painter.setPen(QColor(current.text_muted))
            painter.drawText(
                QRectF(right, top, width + 1, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                text,
            )
            right -= 15
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(right, top + 4, 10, 10), 3, 3)
            right -= 14

    def mouseMoveEvent(self, event):  # noqa: N802
        position = event.position()
        row = next(
            (r for r in self._rows if r["top"] <= position.y() < r["top"] + r["height"] + self.GAP / 2), None
        )
        if row is not None:
            rect = self._bar_rect(row)
            address = row["start"] + (position.x() - rect.left()) / max(1.0, rect.width()) * (
                row["end"] - row["start"]
            )
            slack = 0.01 * (row["end"] - row["start"])
            for overlap in self._overlaps:
                start, end = overlap["address"], overlap["address"] + overlap["length"]
                if start - slack <= address <= end:
                    names = " 与 ".join(self._name(index) for index in overlap["images"])
                    self._tip(event, f"重叠：{names}\n{range_text(start, end - start)}\n{end - start:,} 字节")
                    return
            # Partitions are exact; image pieces get the slack so a thin one can still be pointed at.
            partition = next(
                (p for p in row["partitions"] if p["address"] <= address < p["address"] + p["size"]), None
            )
            for start, end, image, owner in row["pieces"]:
                if owner is partition and start - slack <= address <= end:
                    lines = [self._name(image)] if len(self._names) > 1 else []
                    if row["partitions"]:
                        lines.append(self._partition_text(owner))
                    lines += [range_text(start, end - start), f"写入 {end - start:,} 字节"]
                    self._tip(event, "\n".join(lines))
                    return
            if partition is not None:
                size = partition["size"]
                amount = union_size(
                    (start, end) for start, end, _, owner in row["pieces"] if owner is partition
                )
                self._tip(
                    event,
                    f"{self._partition_text(partition)}\n{range_text(partition['address'], size)}"
                    f"\n{human_size(size)} · " + (f"写入 {human_size(amount)}" if amount else "不写入"),
                )
                return
        QToolTip.hideText()

    def _tip(self, event, text: str) -> None:
        QToolTip.showText(event.globalPosition().toPoint(), text, self)

    @staticmethod
    def _partition_text(partition: dict | None) -> str:
        if partition is None:
            return "不在任何分区内"
        detail = partition.get("note") or ROLE_NAMES.get(partition["role"], "")
        return partition["name"] if detail == partition["name"] else f"{partition['name']} · {detail}"

    def _name(self, index: int) -> str:
        return self._names[index] if 0 <= index < len(self._names) else f"镜像 {index + 1}"


class HexTableModel(QAbstractTableModel):
    """Virtual hex view; keeps the full read data but renders a bounded preview.

    Reading addresses that the previous read covered marks the bytes that differ from it, the way a
    debugger's memory window does: ``changed_count`` over the whole read, the cells over the preview.
    """

    PREVIEW_BYTES = 65536

    def __init__(self, parent=None):
        super().__init__(parent)
        self.address = 0
        self.raw = b""
        self.previous: tuple[int, bytes] = (0, b"")
        self.compared = False  # Whether the previous read covered some of these addresses.
        self.changed_count = 0
        self._changed: frozenset[int] = frozenset()
        self._font = mono_font(12)
        self._bold = mono_font(12)
        self._bold.setWeight(QFont.Weight.Bold)

    def set_data(self, address: int, data: bytes) -> None:
        self.beginResetModel()
        if self.raw:
            self.previous = (self.address, self.raw)
        self.address, self.raw = address, data
        self.compared, self.changed_count, self._changed = False, 0, frozenset()
        before, old = self.previous
        low, high = max(address, before), min(address + len(data), before + len(old))
        if old and high > low:
            new, was = data[low - address : high - address], old[low - before : high - before]
            # Bytes that differ are the non-zero bytes of the XOR, which ints compute fast at any size.
            xor = (int.from_bytes(new, "little") ^ int.from_bytes(was, "little")).to_bytes(len(new), "little")
            start = low - address
            shown = xor[: max(0, self.PREVIEW_BYTES - start)]
            self.compared = True
            self.changed_count = len(xor) - xor.count(0)
            self._changed = frozenset(start + index for index, value in enumerate(shown) if value)
        self.endResetModel()

    def changed(self, offset: int) -> bool:
        """Whether the byte at ``offset`` of this read differs from the previous read."""
        return offset in self._changed

    def _previous_byte(self, address: int) -> int | None:
        before, old = self.previous
        return old[address - before] if 0 <= address - before < len(old) else None

    def _tooltip(self, at: int) -> str:
        """The byte's address and value, and the little-endian words that start there."""
        value, address = self.raw[at], self.address + at
        char = f" · '{chr(value)}'" if 32 <= value < 127 else ""
        lines = [f"0x{address:08X}", f"u8   0x{value:02X} · {value}{char}"]
        for size, name in ((2, "u16"), (4, "u32")):
            if at + size <= len(self.raw):
                word = int.from_bytes(self.raw[at : at + size], "little")
                lines.append(f"{name:<4} 0x{word:0{size * 2}X} · {word}")
        if self.changed(at):
            old = self._previous_byte(address)
            lines.append(f"上次读取为 0x{old:02X}" if old is not None else "与上次读取不同")
        return "\n".join(lines)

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
        at = offset + column - 1
        byte = 1 <= column <= 16 and at < len(self.raw)
        if role == Qt.ItemDataRole.FontRole:
            return self._bold if byte and self.changed(at) else self._font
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
            if not byte:
                return None
            return QColor(current.danger) if self.changed(at) else byte_color(self.raw[at])
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._tooltip(at) if byte else None
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if column == 0:
            return f"{self.address + offset:08X}"
        if column == 17:
            return "".join(
                chr(value) if 32 <= value < 127 else "·" for value in self.raw[offset : offset + 16]
            )
        return f"{self.raw[at]:02X}" if byte else ""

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
