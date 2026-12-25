"""Design tokens and the stylesheet generated from them.

Light and dark share one template, so both modes get the same structure. Custom-painted widgets
read colours from ``current()`` at paint time; the log console keeps one dark palette in both.
"""

from __future__ import annotations

import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from string import Template

from PySide6.QtGui import QColor, QPalette

UI_FONT = '"Microsoft YaHei UI", "Segoe UI", sans-serif'
MONO_FAMILIES = ["Cascadia Mono", "Consolas", "Courier New"]
MONO_FONT = '"Cascadia Mono", "Consolas", "Courier New", monospace'


@dataclass(frozen=True)
class Theme:
    name: str
    window: str
    surface: str
    surface_alt: str
    surface_hover: str
    border: str
    border_strong: str
    border_hover: str
    text: str
    text_secondary: str
    text_muted: str
    accent: str
    accent_hover: str
    accent_pressed: str
    accent_soft: str
    accent_text: str
    accent_disabled: str
    accent_text_disabled: str
    success: str
    success_soft: str
    warning: str
    warning_soft: str
    danger: str
    danger_soft: str
    danger_border: str
    rail: str
    rail_text: str
    rail_active: str
    rail_active_text: str
    selection: str
    scroll: str
    scroll_hover: str


LIGHT = Theme(
    name="light",
    window="#f3f5f9",
    surface="#ffffff",
    surface_alt="#f6f8fb",
    surface_hover="#eef2f8",
    border="#e3e7ee",
    border_strong="#d2d8e3",
    border_hover="#b9c2d3",
    text="#1c2331",
    text_secondary="#4d586b",
    text_muted="#8790a1",
    accent="#3b63f3",
    accent_hover="#3256db",
    accent_pressed="#2949c0",
    accent_soft="#ebf0ff",
    accent_text="#ffffff",
    accent_disabled="#c9d4fb",
    accent_text_disabled="#f4f6ff",
    success="#178548",
    success_soft="#e6f6ec",
    warning="#b45d09",
    warning_soft="#fdf2e2",
    danger="#d3362b",
    danger_soft="#fdeceb",
    danger_border="#efb7b2",
    rail="#151b2a",
    rail_text="#8c98b0",
    rail_active="#252f47",
    rail_active_text="#ffffff",
    selection="#d6e0ff",
    scroll="#cfd5e0",
    scroll_hover="#aeb7c6",
)

DARK = Theme(
    name="dark",
    window="#111418",
    surface="#191d24",
    surface_alt="#20252d",
    surface_hover="#272d37",
    border="#2a303a",
    border_strong="#363d49",
    border_hover="#4a5262",
    text="#e5e8ee",
    text_secondary="#b0b8c6",
    text_muted="#7e8797",
    accent="#5b7cfa",
    accent_hover="#6c8afb",
    accent_pressed="#4b6cea",
    accent_soft="#1f2944",
    accent_text="#ffffff",
    accent_disabled="#2b3657",
    accent_text_disabled="#7d89aa",
    success="#3fcf76",
    success_soft="#15291d",
    warning="#f0a535",
    warning_soft="#30250f",
    danger="#f26b61",
    danger_soft="#371b1b",
    danger_border="#6a2d2a",
    rail="#0b0d11",
    rail_text="#7d889a",
    rail_active="#1d222b",
    rail_active_text="#ffffff",
    selection="#2c3b66",
    scroll="#363d49",
    scroll_hover="#4a5262",
)

THEMES = {"light": LIGHT, "dark": DARK}

# Each page's hue: its navigation entry when selected and the badge by its title. The first step is
# for light surfaces, the second for dark ones and for the rail, which is dark in both themes.
SECTIONS = {
    "program": ("#2563eb", "#60a5fa"),
    "memory": ("#0d9488", "#2dd4bf"),
    "erase": ("#ea580c", "#fb923c"),
    "backup": ("#16a34a", "#4ade80"),
    "compare": ("#7c3aed", "#a78bfa"),
    "device": ("#0284c7", "#38bdf8"),
    "terminal": ("#d97706", "#fbbf24"),
    "watch": ("#db2777", "#f472b6"),
    "diagnostics": ("#e11d48", "#fb7185"),
}
# The brand mark and the progress bars run from the accent into violet.
BRAND = ("#4f7cff", "#8b5cf6")
PROGRESS_END = {"light": "#8b5cf6", "dark": "#a78bfa"}

# The console reads like a terminal in both modes.
CONSOLE = {
    "background": "#11151c",
    "text": "#c9d1df",
    "muted": "#6f7a8c",
    "hover": "#1e2430",
    "selection": "#2c3b66",
    "INFO": "#8ab4ff",
    "DEBUG": "#6f7a8c",
    "WARNING": "#f0b452",
    "ERROR": "#ff7b72",
    "SUCCESS": "#56d38a",
}

# The RTT terminal shares the console's dark surface. ANSI colours are tuned for it, so firmware
# that prints coloured logs (Zephyr, nRF Connect SDK) stays readable in both modes.
TERMINAL = {
    "background": CONSOLE["background"],
    "text": "#d4dae5",
    "muted": "#6f7a8c",
    "time": "#5d687a",
    "tx": "#8ab4ff",
    "highlight": "#5b4a12",
    "info": "#8ab4ff",
    "success": "#56d38a",
    "warning": "#f0b452",
    "error": "#ff7b72",
    "debug": "#7d889a",
    "channels": ["#8ab4ff", "#c4a7ff", "#5fd3c8", "#f3a86b", "#f78fb3", "#a8d8a0", "#ffd866", "#9fc5ff"],
    "black": "#6b7383",
    "red": "#ff7b72",
    "green": "#56d38a",
    "yellow": "#f0c674",
    "blue": "#79b8ff",
    "magenta": "#d2a8ff",
    "cyan": "#56d4dd",
    "white": "#d4dae5",
    "bright_black": "#8b93a3",
    "bright_red": "#ffa198",
    "bright_green": "#7ee2a8",
    "bright_yellow": "#ffdf8a",
    "bright_blue": "#a5d0ff",
    "bright_magenta": "#e2c5ff",
    "bright_cyan": "#8ee8ef",
    "bright_white": "#ffffff",
}

_current = LIGHT


def current() -> Theme:
    return _current


def mix(color: str, base: str, amount: float) -> str:
    """``amount`` of ``color`` over ``base``, as an opaque colour."""
    a, b = QColor(color), QColor(base)
    channels = (round(y + (x - y) * amount) for x, y in zip(a.getRgb()[:3], b.getRgb()[:3]))
    return "#{:02x}{:02x}{:02x}".format(*channels)


def section_color(section: str, theme: Theme | None = None, rail: bool = False) -> str:
    light, dark = SECTIONS[section]
    return dark if rail or (theme or _current).name == "dark" else light


def section_soft(section: str, theme: Theme | None = None) -> str:
    """The badge background: a little of the page's hue on the card surface."""
    theme = theme or _current
    dark = theme.name == "dark"
    return mix(section_color(section, theme), theme.surface, 0.16 if dark else 0.10)


def color(role: str) -> str:
    """A theme role's colour by name; ``section:<page>`` and ``section:<page>:rail`` give a page's hue."""
    if role.startswith("section:"):
        _, section, *place = role.split(":")
        return section_color(section, rail=place == ["rail"])
    return getattr(_current, role)


def resolve(mode: str, system_dark: bool) -> Theme:
    return DARK if mode == "dark" or (mode == "system" and system_dark) else LIGHT


def _asset(name: str, body: str, color: str, width: float = 2.4) -> str:
    """Write a small SVG the stylesheet can reference with url(); Qt has no inline images."""
    folder = Path(tempfile.gettempdir()) / "daplink-tools-ui"
    folder.mkdir(exist_ok=True)
    path = folder / f"{name}-{color.lstrip('#')}.svg"
    if not path.exists():
        path.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
            f'stroke="{color}" stroke-width="{width}" stroke-linecap="round" stroke-linejoin="round">'
            f"{body}</svg>",
            encoding="utf-8",
        )
    return path.as_posix()


_TEMPLATE = Template(
    """
* { outline: none; }
QWidget { font-family: $ui_font; font-size: 13px; color: $text; }
QMainWindow, QDialog, QWidget#central, QWidget#content, QStackedWidget#pages, QWidget#rttWindow {
    background: $window;
}
QLabel { background: transparent; }
QToolTip { color: $text; background: $surface; border: 1px solid $border_strong; padding: 5px 8px; }

/* Navigation rail */
QFrame#rail { background: $rail; }
QLabel#brandMark {
    background: qlineargradient(x1: 0, y1: 0, x2: 1, y2: 1, stop: 0 $brand_start, stop: 1 $brand_end);
    border-radius: 11px;
}
QToolButton#navButton {
    color: $rail_text; background: transparent; border: none; border-radius: 10px;
    padding: 8px 0 6px 0; font-size: 12px;
}
QToolButton#navButton:hover { background: $rail_active; color: $rail_active_text; }
QToolButton#navButton:checked { background: $rail_active; color: $rail_active_text; font-weight: 600; }
QToolButton#railButton { background: transparent; border: none; border-radius: 10px; padding: 7px; }
QToolButton#railButton:hover { background: $rail_active; }
QToolButton#railButton::menu-indicator { image: none; width: 0; }

/* Header and status bar */
QFrame#header { background: $surface; border: none; border-bottom: 1px solid $border; }
QFrame#statusBar { background: $surface; border: none; border-top: 1px solid $border; }
QFrame#statusBar QLabel { color: $text_secondary; font-size: 12px; }
QLabel#statusTask { color: $text; }
QFrame#connState { background: $surface_alt; border: 1px solid $border; border-radius: 14px; }
QFrame#connState[level="success"] { background: $success_soft; border-color: transparent; }
QFrame#connState[level="accent"] { background: $accent_soft; border-color: transparent; }
QFrame#connState[level="warning"] { background: $warning_soft; border-color: transparent; }
QFrame#connState[level="danger"] { background: $danger_soft; border-color: transparent; }
QFrame#connState QLabel { color: $text; }
QFrame#vline { background: $border; border: none; min-width: 1px; max-width: 1px; }

/* Cards and text roles */
QFrame[card="true"] { background: $surface; border: 1px solid $border; border-radius: 12px; }
QFrame[divider="true"] { background: $border; border: none; min-height: 1px; max-height: 1px; }
QLabel[role="title"] { font-size: 14px; font-weight: 600; color: $text; }
QLabel[role="heading"] { font-size: 17px; font-weight: 600; color: $text; }
QLabel[role="display"] { font-size: 22px; font-weight: 700; color: $text; }
QLabel[role="secondary"] { color: $text_secondary; }
QLabel[role="muted"] { color: $text_muted; font-size: 12px; }
QLabel[role="field"] { color: $text_secondary; font-size: 12px; }
QLabel[role="mono"] { font-family: $mono_font; color: $text_secondary; }
QLabel[role="monoStrong"] { font-family: $mono_font; color: $text; }
QLabel[role="key"] { color: $text_muted; font-size: 12px; }
QLabel[role="kbd"] {
    color: $text_muted; font-size: 11px; border: 1px solid $border_strong; border-radius: 4px; padding: 0 4px;
}
QLabel[role="danger"] { color: $danger; font-size: 12px; }
QLabel[role="hint"] { color: $text_secondary; font-size: 12px; }
QLabel[role="stat"] { font-size: 15px; font-weight: 600; color: $text; }
QLabel[role="statMono"] { font-family: $mono_font; font-size: 13px; color: $text; }
QLabel[role="name"] { font-size: 16px; font-weight: 600; color: $text; }

/* Pills and dots */
QLabel[pill="neutral"], QLabel[pill="accent"], QLabel[pill="success"], QLabel[pill="warning"],
QLabel[pill="danger"] {
    border-radius: 9px; padding: 1px 8px; font-size: 11px; font-weight: 600; border: 1px solid transparent;
}
QLabel[pill="neutral"] { background: $surface_alt; color: $text_secondary; border-color: $border; }
QLabel[pill="accent"] { background: $accent_soft; color: $accent; }
QLabel[pill="success"] { background: $success_soft; color: $success; }
QLabel[pill="warning"] { background: $warning_soft; color: $warning; }
QLabel[pill="danger"] { background: $danger_soft; color: $danger; }
QLabel[dot="neutral"] { background: $border_hover; border-radius: 4px; }
QLabel[dot="accent"] { background: $accent; border-radius: 4px; }
QLabel[dot="success"] { background: $success; border-radius: 4px; }
QLabel[dot="warning"] { background: $warning; border-radius: 4px; }
QLabel[dot="danger"] { background: $danger; border-radius: 4px; }

/* Buttons */
QPushButton {
    background: $surface; color: $text; border: 1px solid $border_strong; border-radius: 8px;
    padding: 6px 14px; min-height: 18px;
}
QPushButton:hover { background: $surface_hover; border-color: $border_hover; }
QPushButton:pressed { background: $surface_alt; }
QPushButton:disabled { color: $text_muted; background: $surface_alt; border-color: $border; }
QPushButton::menu-indicator { image: none; width: 0; }
QPushButton[variant="primary"] { background: $accent; border-color: $accent; color: $accent_text; font-weight: 600; }
QPushButton[variant="primary"]:hover { background: $accent_hover; border-color: $accent_hover; }
QPushButton[variant="primary"]:pressed { background: $accent_pressed; border-color: $accent_pressed; }
QPushButton[variant="primary"]:disabled {
    background: $accent_disabled; border-color: $accent_disabled; color: $accent_text_disabled;
}
QPushButton[variant="danger"] { color: $danger; border-color: $danger_border; }
QPushButton[variant="danger"]:hover { background: $danger_soft; border-color: $danger; }
QPushButton[variant="danger"]:disabled { color: $text_muted; border-color: $border; background: $surface_alt; }
QPushButton[variant="ghost"] { background: transparent; border-color: transparent; color: $text_secondary; padding: 5px 9px; }
QPushButton[variant="ghost"]:hover { background: $surface_hover; color: $text; }
QPushButton[variant="ghost"]:disabled { background: transparent; color: $text_muted; }
QPushButton[size="large"] { padding: 8px 22px; font-size: 14px; border-radius: 9px; min-height: 22px; }
QPushButton[iconOnly="true"] { padding: 6px; min-width: 20px; }
QPushButton[compact="true"] { padding: 0; min-width: 0; min-height: 0; border-radius: 6px; }

/* Inputs */
QLineEdit, QComboBox, QPlainTextEdit#dataInput {
    background: $surface; color: $text; border: 1px solid $border_strong; border-radius: 8px;
    padding: 5px 10px; selection-background-color: $selection; selection-color: $text;
}
QLineEdit:hover, QComboBox:hover, QPlainTextEdit#dataInput:hover { border-color: $border_hover; }
QLineEdit:focus, QComboBox:focus, QPlainTextEdit#dataInput:focus { border-color: $accent; }
QLineEdit:disabled, QComboBox:disabled { background: $surface_alt; color: $text_muted; border-color: $border; }
QLineEdit[mono="true"], QPlainTextEdit#dataInput { font-family: $mono_font; }
QLineEdit[invalid="true"] { border-color: $danger; }
QComboBox { padding-right: 28px; combobox-popup: 0; }
QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: center right; width: 26px; border: none; }
QComboBox::down-arrow { image: url($arrow); width: 12px; height: 12px; }
QComboBox::down-arrow:disabled { image: url($arrow_disabled); }
QAbstractSpinBox {
    background: $surface; color: $text; border: 1px solid $border_strong; border-radius: 8px;
    padding: 5px 24px 5px 10px; selection-background-color: $selection; selection-color: $text;
}
QAbstractSpinBox:hover { border-color: $border_hover; }
QAbstractSpinBox:focus { border-color: $accent; }
QAbstractSpinBox:disabled { background: $surface_alt; color: $text_muted; border-color: $border; }
QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {
    subcontrol-origin: border; width: 22px; border: none; background: transparent;
}
QAbstractSpinBox::up-button { subcontrol-position: top right; margin-top: 3px; }
QAbstractSpinBox::down-button { subcontrol-position: bottom right; margin-bottom: 3px; }
QAbstractSpinBox::up-arrow { image: url($arrow_up); width: 10px; height: 10px; }
QAbstractSpinBox::down-arrow { image: url($arrow); width: 10px; height: 10px; }
QAbstractSpinBox::up-arrow:disabled, QAbstractSpinBox::up-arrow:off { image: url($arrow_up_disabled); }
QAbstractSpinBox::down-arrow:disabled, QAbstractSpinBox::down-arrow:off { image: url($arrow_disabled); }
QComboBox QAbstractItemView {
    background: $surface; color: $text; border: 1px solid $border_strong; padding: 4px;
    selection-background-color: $accent_soft; selection-color: $text;
}
QComboBox QAbstractItemView::item { min-height: 26px; padding: 0 8px; border-radius: 6px; }
QComboBox QAbstractItemView::item:selected { background: $accent_soft; color: $text; }

/* Check boxes */
QCheckBox { spacing: 8px; color: $text; background: transparent; }
QCheckBox:disabled { color: $text_muted; }
QCheckBox::indicator { width: 16px; height: 16px; border-radius: 5px; border: 1px solid $border_strong; background: $surface; }
QCheckBox::indicator:hover { border-color: $accent; }
QCheckBox::indicator:checked { background: $accent; border-color: $accent; image: url($check); }
QCheckBox::indicator:disabled { background: $surface_alt; border-color: $border; }
QCheckBox::indicator:checked:disabled { background: $border_strong; border-color: $border_strong; }

/* Tables and lists */
QTableView {
    background: $surface; alternate-background-color: $surface_alt; border: 1px solid $border;
    border-radius: 10px; gridline-color: $border; selection-background-color: $accent_soft; selection-color: $text;
}
QTableView::item { border: none; padding: 0 6px; }
QTableView[flat="true"] { border: none; border-radius: 0; background: transparent; }
QTableView#hexView::item { padding: 0; }
QTableView#hexView::item:hover { background: $accent_soft; border-radius: 4px; }
QHeaderView { background: transparent; border: none; }
QHeaderView::section {
    background: $surface_alt; color: $text_muted; border: none; border-bottom: 1px solid $border;
    padding: 6px 8px; font-size: 12px; font-weight: 600;
}
QTableCornerButton::section { background: $surface_alt; border: none; }
QTreeView {
    background: $surface; alternate-background-color: $surface_alt; border: 1px solid $border;
    border-radius: 10px; selection-background-color: $accent_soft; selection-color: $text; show-decoration-selected: 1;
}
QTreeView::item { min-height: 24px; border: none; padding: 0 4px; }
QTreeView::item:hover { background: $surface_hover; }
QTreeView::item:selected { background: $accent_soft; color: $text; }
QTreeView::branch { background: transparent; }
QTreeView::branch:hover { background: $surface_hover; }
QTreeView::branch:selected { background: $accent_soft; }
QTreeView::branch:has-children:closed { image: url($branch_closed); }
QTreeView::branch:has-children:open { image: url($branch_open); }
QTreeView[flat="true"] { border: none; border-radius: 0; background: transparent; }
QListWidget#recentList { background: transparent; border: none; }
QListWidget#recentList::item { padding: 7px 10px; border-radius: 8px; color: $text; }
QListWidget#recentList::item:hover { background: $surface_hover; }
QListWidget#recentList::item:selected { background: $accent_soft; color: $text; }
QListWidget#flowItems { background: transparent; border: none; outline: none; }
QListWidget#flowItems::item { padding: 5px 8px; border-radius: 6px; color: $text; }
QListWidget#flowItems::item:hover { background: $surface_hover; }
QListWidget#flowItems::item:selected { background: $accent_soft; color: $text; }
QListWidget#flowItems::item:disabled { color: $text_muted; background: transparent; padding-top: 10px; }

/* Progress */
QProgressBar { background: $surface_alt; border: none; border-radius: 3px; }
QProgressBar::chunk {
    background: qlineargradient(x1: 0, y1: 0, x2: 1, y2: 0, stop: 0 $accent, stop: 1 $progress_end);
    border-radius: 3px;
}

/* Banners */
QFrame#banner { border-radius: 10px; border: 1px solid transparent; }
QFrame#banner[level="info"] { background: $accent_soft; }
QFrame#banner[level="success"] { background: $success_soft; }
QFrame#banner[level="warning"] { background: $warning_soft; }
QFrame#banner[level="error"] { background: $danger_soft; }
QLabel#bannerTitle { font-weight: 600; }
QLabel#bannerTitle[level="info"] { color: $accent; }
QLabel#bannerTitle[level="success"] { color: $success; }
QLabel#bannerTitle[level="warning"] { color: $warning; }
QLabel#bannerTitle[level="error"] { color: $danger; }
QLabel#bannerBody { color: $text_secondary; font-size: 12px; }

/* Segmented control */
QFrame#segmented { background: $surface_alt; border: 1px solid $border; border-radius: 9px; }
QPushButton#segment {
    background: transparent; border: 1px solid transparent; border-radius: 7px; padding: 4px 16px;
    color: $text_secondary; min-height: 18px;
}
QPushButton#segment:hover { color: $text; background: transparent; }
QPushButton#segment:checked { background: $surface; border-color: $border; color: $accent; font-weight: 600; }

/* Firmware drop zone */
QFrame#dropZone { background: $surface_alt; border: 2px dashed $border_strong; border-radius: 12px; }
QFrame#dropZone[active="true"] { background: $accent_soft; border-color: $accent; }
QFrame#fileCard[active="true"] { border: 2px dashed $accent; }
QLabel#fileBadge { background: $accent_soft; border-radius: 12px; }
QLabel#pageBadge { border-radius: 11px; }
QLabel#emptyBadge { background: $surface_alt; border-radius: 14px; }
QLabel#dropBadge {
    background: qlineargradient(x1: 0, y1: 0, x2: 1, y2: 1, stop: 0 $brand_start, stop: 1 $brand_end);
    border-radius: 16px;
}
QLabel#fileBadge[tone="danger"] { background: $danger_soft; }

/* Console */
QFrame#consolePanel { background: $console_bg; border: none; border-top: 1px solid $border; }
QFrame#consolePanel QLabel { color: $console_muted; font-size: 12px; }
QPlainTextEdit#console {
    background: $console_bg; color: $console_text; border: none; font-family: $mono_font; font-size: 12px;
    selection-background-color: $console_selection; padding: 2px 6px;
}
QPushButton[variant="console"] {
    background: transparent; border: none; color: $console_muted; padding: 3px 8px; border-radius: 6px; min-height: 16px;
}
QPushButton[variant="console"]:hover { background: $console_hover; color: $console_text; }

/* RTT terminal */
QLabel#sessionState { font-size: 14px; font-weight: 600; color: $text; }
QFrame#rttBar { background: transparent; border: none; border-bottom: 1px solid $border; }
QFrame#rttSend { background: transparent; border: none; border-top: 1px solid $border; }
QFrame#rttBar QFrame#segmented, QFrame#rttSend QFrame#segmented { border-radius: 8px; }
QFrame#rttBar QPushButton#segment, QFrame#rttSend QPushButton#segment { padding: 2px 12px; border-radius: 6px; }
QFrame#rttSend QPushButton { padding-top: 5px; padding-bottom: 5px; }
QPlainTextEdit#rttTerminal {
    background: $console_bg; color: $terminal_text; border: none; font-family: $mono_font; font-size: 13px;
    selection-background-color: $console_selection; selection-color: #ffffff; padding: 6px 4px 6px 10px;
}
QPlainTextEdit#rttTerminal QScrollBar::handle:vertical { background: #2a3140; }
QPlainTextEdit#rttTerminal QScrollBar::handle:vertical:hover { background: #3a4356; }
QPushButton#jumpLatest {
    background: $accent; color: $accent_text; border: none; border-radius: 13px; padding: 4px 12px;
    font-size: 12px; font-weight: 600; min-height: 18px;
}
QPushButton#jumpLatest:hover { background: $accent_hover; }
QPushButton[variant="toggle"] {
    background: transparent; border: 1px solid transparent; color: $text_secondary; padding: 5px 9px;
}
QPushButton[variant="toggle"]:hover { background: $surface_hover; color: $text; }
QPushButton[variant="toggle"]:checked { background: $accent_soft; color: $accent; border-color: transparent; }
QPushButton[variant="toggle"]:disabled { background: transparent; color: $text_muted; }
QPushButton[variant="toggle"]:checked:disabled { background: $surface_alt; color: $text_muted; }
QPushButton[variant="toggle"][iconOnly="true"] { padding: 6px; }
QLineEdit#rttInput { font-family: $mono_font; }
QWidget#rttSettingsBody, QWidget#watchPanelBody, QWidget#diagReportBody, QWidget#diagPanelBody {
    background: transparent;
}
QSplitter#watchSplit::handle { background: transparent; }
QSplitter#watchSplit::handle:vertical { height: 14px; }
QListView#watchCompleter {
    background: $surface; color: $text; border: 1px solid $border_strong; padding: 4px; outline: none;
}
QListView#watchCompleter::item { min-height: 24px; padding: 0 8px; border-radius: 6px; }
QListView#watchCompleter::item:selected { background: $accent_soft; color: $text; }
QTableView::indicator { width: 14px; height: 14px; border-radius: 4px; border: 1px solid $border_strong; background: $surface; }
QTableView::indicator:hover { border-color: $accent; }
QTableView::indicator:checked { background: $accent; border-color: $accent; image: url($check); }
QLabel[role="section"] { font-size: 12px; font-weight: 600; color: $text; }

/* Menus and popovers */
QMenu { background: $surface; color: $text; border: 1px solid $border_strong; padding: 4px; }
QMenu::item { padding: 6px 26px 6px 12px; border-radius: 6px; background: transparent; }
QMenu::item:selected { background: $accent_soft; color: $text; }
QMenu::item:disabled { color: $text_muted; }
QMenu::separator { height: 1px; background: $border; margin: 4px 6px; }
QMenu::indicator { width: 14px; height: 14px; margin-left: 6px; }
QMenu::indicator:checked { image: url($menu_check); }
QFrame#popover { background: $surface; border: 1px solid $border_strong; border-radius: 12px; }

/* Scrolling */
QScrollArea, QScrollArea > QWidget > QWidget#scrollBody { background: transparent; border: none; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: $scroll; border-radius: 3px; min-height: 30px; }
QScrollBar::handle:vertical:hover { background: $scroll_hover; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: $scroll; border-radius: 3px; min-width: 30px; }
QScrollBar::handle:horizontal:hover { background: $scroll_hover; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QPlainTextEdit#console QScrollBar::handle:vertical { background: #2a3140; }
QSplitter::handle { background: $border; }
QSplitter::handle:vertical { height: 1px; }

QDialog QPlainTextEdit { background: $surface_alt; border: 1px solid $border; border-radius: 8px; padding: 8px; }
"""
)


def _section_rules(theme: Theme) -> str:
    """Per page: the selected navigation entry, the title badge and empty states, in the page's hue."""
    rules = []
    for section in SECTIONS:
        rail = mix(section_color(section, rail=True), theme.rail, 0.2)
        soft = section_soft(section, theme)
        rules.append(f'QToolButton#navButton[section="{section}"]:checked {{ background: {rail}; }}')
        rules.append(
            f'QLabel#pageBadge[section="{section}"], QLabel#emptyBadge[section="{section}"] '
            f"{{ background: {soft}; }}"
        )
    return "\n".join(rules) + "\n"


def stylesheet(theme: Theme) -> str:
    return _section_rules(theme) + _TEMPLATE.substitute(
        asdict(theme),
        ui_font=UI_FONT,
        mono_font=MONO_FONT,
        arrow=_asset("chevron", '<path d="m6 9 6 6 6-6"/>', theme.text_muted),
        arrow_disabled=_asset("chevron", '<path d="m6 9 6 6 6-6"/>', theme.border_strong),
        arrow_up=_asset("chevron-up", '<path d="m6 15 6-6 6 6"/>', theme.text_muted),
        arrow_up_disabled=_asset("chevron-up", '<path d="m6 15 6-6 6 6"/>', theme.border_strong),
        branch_closed=_asset("branch-closed", '<path d="m10 8 4 4-4 4"/>', theme.text_muted),
        branch_open=_asset("branch-open", '<path d="m8 10 4 4 4-4"/>', theme.text_muted),
        check=_asset("check", '<path d="m5 12.5 4.5 4.5L19 7"/>', theme.accent_text, 3),
        menu_check=_asset("check", '<path d="m5 12.5 4.5 4.5L19 7"/>', theme.accent, 3),
        console_bg=CONSOLE["background"],
        console_text=CONSOLE["text"],
        console_muted=CONSOLE["muted"],
        console_hover=CONSOLE["hover"],
        console_selection=CONSOLE["selection"],
        terminal_text=TERMINAL["text"],
        brand_start=BRAND[0],
        brand_end=BRAND[1],
        progress_end=PROGRESS_END[theme.name],
    )


def palette(theme: Theme) -> QPalette:
    """Fusion paints some parts (combo popups, focus frames, placeholder text) from the palette."""
    result = QPalette()
    roles = {
        QPalette.ColorRole.Window: theme.window,
        QPalette.ColorRole.WindowText: theme.text,
        QPalette.ColorRole.Base: theme.surface,
        QPalette.ColorRole.AlternateBase: theme.surface_alt,
        QPalette.ColorRole.Text: theme.text,
        QPalette.ColorRole.Button: theme.surface,
        QPalette.ColorRole.ButtonText: theme.text,
        QPalette.ColorRole.Highlight: theme.accent,
        QPalette.ColorRole.HighlightedText: theme.accent_text,
        QPalette.ColorRole.ToolTipBase: theme.surface,
        QPalette.ColorRole.ToolTipText: theme.text,
        QPalette.ColorRole.PlaceholderText: theme.text_muted,
        QPalette.ColorRole.Link: theme.accent,
        QPalette.ColorRole.Mid: theme.border_strong,
        QPalette.ColorRole.Midlight: theme.border,
    }
    for role, color in roles.items():
        result.setColor(role, QColor(color))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        result.setColor(QPalette.ColorGroup.Disabled, role, QColor(theme.text_muted))
    return result


def apply(app, theme: Theme) -> None:
    global _current
    _current = theme
    app.setPalette(palette(theme))
    app.setStyleSheet(stylesheet(theme))
