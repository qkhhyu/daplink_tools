"""Small, consistent vector icons rendered by Qt; no font or icon pack dependency.

Icons bound with ``bind`` take their colour from a theme role and are redrawn by ``refresh``
when the theme changes.
"""

from __future__ import annotations

import weakref
from functools import lru_cache

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QLabel

from . import theme

PATHS = {
    "chip": '<rect x="6" y="6" width="12" height="12" rx="3"/><path d="M9 2v4m6-4v4M9 18v4m6-4v4M2 9h4m-4 6h4m12-6h4m-4 6h4"/><rect x="10" y="10" width="4" height="4" rx="1"/>',
    "download": '<path d="M12 3v12m-4-4 4 4 4-4M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/>',
    "upload": '<path d="M12 15V3m-4 4 4-4 4 4M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/>',
    "memory": '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 9h2m3 0h2m3 0h0M7 13h2m3 0h2m3 0h0M7 19v3m5-3v3m5-3v3"/>',
    "erase": '<path d="m15 3 6 6-10 12H6l-4-4L15 3Z"/><path d="m7 11 8 8m-4 2h10"/>',
    "device": '<rect x="3" y="3" width="18" height="14" rx="2"/><path d="M8 21h8m-4-4v4M7 10h3l2-4 2 8 2-4h2"/>',
    "file": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8l-6-6Z"/><path d="M14 2v6h6M8 13h8m-8 4h5"/>',
    "folder": '<path d="M3 7V5a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z"/>',
    "refresh": '<path d="M20 7v5h-5M4 17v-5h5"/><path d="M6 6a8 8 0 0 1 13 2l1 4M4 12l1 4a8 8 0 0 0 13 2"/>',
    "settings": '<path d="M4 6h3m4 0h9M4 12h9m4 0h3M4 18h3m4 0h9"/><circle cx="9" cy="6" r="2"/><circle cx="15" cy="12" r="2"/><circle cx="9" cy="18" r="2"/>',
    "save": '<path d="M4 3h13l4 4v14H3V3h1Z"/><path d="M7 3v6h10V3M7 21v-8h10v8"/>',
    "eye": '<path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/>',
    "check": '<path d="m5 12 4 4L19 6"/>',
    "play": '<path d="m8 4 12 8-12 8V4Z"/>',
    "pause": '<rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/>',
    "reset": '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>',
    "log": '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="m7 9 3 3-3 3m6 0h4"/>',
    "chevron": '<path d="m9 5 7 7-7 7"/>',
    "down": '<path d="m6 9 6 6 6-6"/>',
    "up": '<path d="m6 15 6-6 6 6"/>',
    "plug": '<path d="M8 2v5m8-5v5M5 7h14v3a7 7 0 0 1-14 0V7Zm7 10v5"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4M2 12h2m16 0h2M4.9 19.1l1.4-1.4m11.4-11.4 1.4-1.4"/>',
    "moon": '<path d="M20.5 13.5A8.5 8.5 0 1 1 10.5 3.5a6.6 6.6 0 0 0 10 10Z"/>',
    "monitor": '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8m-4-4v4"/>',
    "history": '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/>',
    "copy": '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/>',
    "x": '<path d="M18 6 6 18M6 6l12 12"/>',
    "alert": '<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4m0 4h.01"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 16v-4m0-4h.01"/>',
    "success": '<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>',
    "error": '<circle cx="12" cy="12" r="9"/><path d="m15 9-6 6m0-6 6 6"/>',
    "stop": '<rect x="6" y="6" width="12" height="12" rx="2"/>',
    "shield": '<path d="M12 3 5 6v6c0 4.4 3 7.5 7 9 4-1.5 7-4.6 7-9V6l-7-3Z"/><path d="m9 12 2 2 4-4"/>',
    "more": '<circle cx="5" cy="12" r=".9" stroke-width="2.6"/><circle cx="12" cy="12" r=".9" stroke-width="2.6"/><circle cx="19" cy="12" r=".9" stroke-width="2.6"/>',
    "map": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M9 10v10"/>',
    "terminal": '<rect x="2.5" y="4" width="19" height="16" rx="2"/><path d="M2.5 8.5h19M6.5 12.5l2.5 2-2.5 2m4.5 0h5"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.6-3.6"/>',
    "send": '<path d="M21 3 10.5 13.5"/><path d="m21 3-6.5 18-4-7.5L3 9.5 21 3Z"/>',
    "trash": '<path d="M4 7h16M10 11v6m4-6v6M6 7l1 13h10l1-13M9 7V4h6v3"/>',
    "follow": '<path d="M12 4v11m-5-5 5 5 5-5M5 20h14"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "record": '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="1.8" stroke-width="4.4"/>',
    "eye_off": '<path d="m3 3 18 18M10.6 5.1A10 10 0 0 1 12 5c7 0 10 7 10 7a17 17 0 0 1-3 4M6.6 6.6C3.8 8.4 2 12 2 12s3 7 10 7a9.6 9.6 0 0 0 5.4-1.6M9.9 9.9a3 3 0 0 0 4.2 4.2"/>',
    "hex": '<path d="M7 4 3 12l4 8M17 4l4 8-4 8"/><path d="m10 16 4-8"/>',
    "popout": '<path d="M14 3h7v7m0-7-9 9"/><path d="M19 14v5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h5"/>',
    "archive": '<rect x="2.5" y="3.5" width="19" height="5" rx="1"/><path d="M4.5 8.5V19a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2V8.5M10 12.5h4"/>',
    "compare": '<circle cx="6" cy="6" r="3"/><circle cx="18" cy="18" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7M11 18H8a2 2 0 0 1-2-2V9"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "dock": '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="m17 7-7 7m0-5v5h5"/>',
    "chart": '<path d="M3.5 3.5v17h17"/><path d="m7.5 15 3.5-4.5 3 3 5-6.5"/>',
    "pulse": '<path d="M2.5 12h4l2.5-6.5 4.5 13 3-8.5 1.5 2h3.5"/>',
    "capture": '<path d="M4 8h3l1.8-2.5h6.4L17 8h3v11H4z"/><circle cx="12" cy="13.5" r="3.3"/>',
}

SIZES = (16, 20, 24, 32, 40, 48, 64)
# Run controls keep the colours debuggers use: run green, pause amber, stop red, reset blue.
CONTROL_ROLES = {"play": "success", "pause": "warning", "stop": "danger", "reset": "accent"}


def _render(name: str, color: str, size: int) -> QPixmap:
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        f'stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        f"{PATHS[name]}</svg>"
    )
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    return pixmap


APP_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def app_pixmap(size: int) -> QPixmap:
    """The program's icon at ``size`` pixels: the chip of the navigation's mark, on the brand gradient."""
    result = QPixmap(size, size)
    result.fill(Qt.GlobalColor.transparent)
    painter = QPainter(result)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    gradient = QLinearGradient(0, 0, size, size)
    gradient.setColorAt(0, QColor(theme.BRAND[0]))
    gradient.setColorAt(1, QColor(theme.BRAND[1]))
    painter.setBrush(gradient)
    radius = size * 0.22
    painter.drawRoundedRect(QRectF(0, 0, size, size), radius, radius)
    glyph = max(1, round(size * 0.7))
    offset = (size - glyph) // 2
    painter.drawPixmap(offset, offset, _render("chip", theme.LIGHT.accent_text, glyph))
    painter.end()
    return result


def app_icon() -> QIcon:
    """The window and taskbar icon; the packaged executable carries the same picture."""
    result = QIcon()
    for size in APP_SIZES:
        result.addPixmap(app_pixmap(size))
    return result


@lru_cache(maxsize=512)
def icon(name: str, color: str = "#64748b", checked: str | None = None) -> QIcon:
    result = QIcon()
    for size in SIZES:
        result.addPixmap(_render(name, color, size), QIcon.Mode.Normal, QIcon.State.Off)
        if checked:
            result.addPixmap(_render(name, checked, size), QIcon.Mode.Normal, QIcon.State.On)
    return result


def pixmap(name: str, color: str, size: int, ratio: float = 1.0) -> QPixmap:
    result = _render(name, color, max(1, round(size * ratio)))
    result.setDevicePixelRatio(ratio)
    return result


_bindings: list[tuple] = []


def bind(widget, name: str, role: str = "text_secondary", checked_role: str | None = None, size: int = 16):
    """Give a button or label an icon coloured by a theme role (see ``theme.color``); it follows theme
    changes."""
    entry = (weakref.ref(widget), name, role, checked_role, size)
    _bindings.append(entry)
    _apply(widget, *entry[1:])
    return widget


def rebind(widget, name: str, role: str | None = None) -> None:
    """Change the icon (and optionally the colour role) of a widget bound earlier."""
    for index, entry in enumerate(_bindings):
        if entry[0]() is widget:
            new = (entry[0], name, role or entry[2], entry[3], entry[4])
            _bindings[index] = new
            _apply(widget, *new[1:])
            return
    bind(widget, name, role or "text_secondary")


def _apply(widget, name: str, role: str, checked_role: str | None, size: int) -> None:
    color = theme.color(role)
    if isinstance(widget, QLabel):
        widget.setPixmap(pixmap(name, color, size, widget.devicePixelRatioF()))
    else:
        widget.setIcon(icon(name, color, theme.color(checked_role) if checked_role else None))


def refresh() -> None:
    alive = []
    for entry in _bindings:
        widget = entry[0]()
        if widget is None:
            continue
        try:
            _apply(widget, *entry[1:])
        except RuntimeError:  # The C++ widget is gone.
            continue
        alive.append(entry)
    _bindings[:] = alive
