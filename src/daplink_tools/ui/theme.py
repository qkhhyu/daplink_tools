"""Shared visual tokens: quiet surfaces, one accent, predictable control hierarchy."""

STYLE = """
QWidget { font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; font-size: 13px; color: #25324a; }
QMainWindow, QDialog, QWidget#appSurface, QWidget#workspace { background: #f5f7fb; }
QLabel { background: transparent; }
QLabel[muted="true"] { color: #8993a6; font-size: 12px; }
QLabel[role="fieldLabel"] { color: #8993a6; font-size: 11px; }
QLabel[role="cardTitle"] { color: #34415b; font-weight: 600; font-size: 14px; }
QLabel[role="fileTitle"] { color: #34415b; font-weight: 600; font-size: 16px; }
QLabel[role="emptyTitle"] { color: #7c89a2; font-size: 14px; }
QLabel#pageTitle { color: #202d48; font-size: 23px; font-weight: 700; }
QLabel#modeBadge { color: #657391; background: #e9edf5; border-radius: 5px; padding: 5px 10px; font-size: 11px; }
QLabel#modeBadge[demo="true"] { color: #a47624; background: #fff1d6; }
QFrame#sidebar { background: #19243b; border: none; }
QLabel#brandLogo { background: #5668e9; border-radius: 10px; }
QLabel#brandTitle { color: #ffffff; font-size: 20px; font-weight: 700; }
QLabel#brandCaption { color: #7d8ca9; font-size: 8px; }
QLabel#navCaption { color: #71819d; font-size: 11px; padding-left: 8px; }
QLabel#backendStatus { color: #91a3c6; font-size: 11px; padding-left: 8px; }
QLabel#sidebarVersion { color: #637493; font-size: 10px; padding-left: 8px; }
QListWidget#navigation { background: transparent; border: none; outline: none; color: #a6b3ce; }
QListWidget#navigation::item { padding: 0 12px; border-radius: 7px; }
QListWidget#navigation::item:selected { background: #2c3b5c; color: #ffffff; font-weight: 600; }
QListWidget#navigation::item:hover { background: #23314d; }
QPushButton#sidebarButton { color: #91a3c6; border: 1px solid #344260; background: transparent; }
QPushButton#sidebarButton:hover { background: #2c3b5c; }
QPushButton#sidebarButton:disabled { color: #4f607e; border-color: #26344f; background: transparent; }
QFrame#card, QFrame#fileDropCard, QGroupBox#connectionCard {
    background: #ffffff; border: 1px solid #e5e9f2; border-radius: 10px;
}
QFrame#fileDropCard { border: 1px dashed #cbd4ed; background: #fdfdff; }
QLabel#fileIcon { background: #eef0ff; border-radius: 12px; }
QGroupBox { background: #ffffff; border: 1px solid #e5e9f2; border-radius: 10px;
            margin-top: 14px; padding: 20px 18px 16px; font-weight: 600; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 18px;
                  padding: 0 5px; color: #34415b; }
QGroupBox#connectionCard { margin: 0; padding: 0; }
QPushButton { background: #ffffff; border: 1px solid #dfe5ef; border-radius: 6px; padding: 6px 13px; }
QPushButton:hover { background: #f5f6ff; border-color: #b5bfed; }
QPushButton:pressed { background: #e9edff; }
QPushButton:focus { border-color: #7a88e8; }
QPushButton[primary="true"] { color: #ffffff; background: #5668e9; border-color: #5668e9; font-weight: 600; }
QPushButton[primary="true"]:hover { background: #4658d6; border-color: #4658d6; }
QPushButton[quiet="true"] { background: transparent; border-color: transparent; color: #7c88a0; padding: 5px 8px; }
QPushButton[quiet="true"]:hover { background: #eaeef8; color: #4d5e82; }
QPushButton:checked { background: #edf0ff; border-color: #bfc8f7; }
QPushButton[danger="true"] { color: #c15757; background: #fff7f7; border-color: #efcece; }
QPushButton[danger="true"]:hover { background: #ffeded; }
QPushButton:disabled { color: #aab2c2; background: #f0f2f7; border-color: #e5e9f1; }
QPushButton[quiet="true"]:disabled { background: transparent; border-color: transparent; }
QLineEdit, QComboBox { background: #fafbfd; border: 1px solid #e2e7f0; border-radius: 6px; padding: 7px 10px; }
QLineEdit:focus, QComboBox:focus { background: #ffffff; border-color: #8997ef; }
QLineEdit:disabled, QComboBox:disabled { color: #71809a; background: #f5f7fa; border-color: #edf0f5; }
QComboBox { padding-right: 24px; }
QComboBox::drop-down { border: none; width: 24px; }
QComboBox QAbstractItemView { background: #ffffff; color: #34415b; selection-background-color: #edf0ff; border: 1px solid #dfe5ef; }
QCheckBox { spacing: 10px; font-weight: 400; }
QCheckBox:disabled { color: #a2acc0; }
QPlainTextEdit { background: #ffffff; border: 1px solid #e2e7f0; border-radius: 7px; padding: 10px; selection-background-color: #dfe4ff; }
QPlainTextEdit#imageSummary { border: none; background: #fbfcff; color: #60708c; }
QFrame#logPanel { background: #ffffff; border: 1px solid #e5e9f2; border-radius: 8px; }
QPlainTextEdit#operationLog { background: #19243b; color: #becbe1; border: none; border-radius: 6px; font-size: 11px; }
QLabel#taskPhase { color: #60708c; font-size: 12px; }
QTableView, QTableWidget { background: #ffffff; alternate-background-color: #f8faff;
                         border: 1px solid #e5e9f2; border-radius: 7px; gridline-color: #eef1f6;
                         selection-background-color: #e7ecff; }
QHeaderView::section { background: #f4f6fb; color: #8290aa; border: none; padding: 10px 5px; font-size: 11px; }
QTabWidget::pane { border: none; background: transparent; }
QTabBar::tab { color: #8c97ad; background: transparent; border: none; border-bottom: 2px solid transparent;
              padding: 10px 18px; margin-right: 10px; }
QTabBar::tab:selected { color: #5668e9; border-bottom-color: #5668e9; font-weight: 600; }
QTabBar::tab:hover { color: #5668e9; }
QScrollArea#pageScroll, QScrollArea#pageScroll > QWidget > QWidget { background: transparent; border: none; }
QProgressBar { background: #e8ecf5; border: none; border-radius: 2px; }
QProgressBar::chunk { background: #7786ed; border-radius: 2px; }
QStatusBar { background: #edf1f7; color: #8b97ae; font-size: 11px; padding: 2px 12px; }
QStatusBar::item { border: none; }
QScrollBar:vertical { background: transparent; width: 7px; margin: 0; }
QScrollBar::handle:vertical { background: #d3daea; min-height: 28px; border-radius: 3px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QToolTip { color: #e1e8f5; background: #25324a; border: none; padding: 6px 10px; }
"""
