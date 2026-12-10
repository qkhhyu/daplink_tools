STYLE = """
QWidget { font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; font-size: 13px; color: #253247; }
QMainWindow, QDialog { background: #f1f4f8; }
QGroupBox { background: #ffffff; border: 1px solid #dce3ed; border-radius: 8px;
            margin-top: 12px; padding: 15px 12px 10px; font-weight: 600; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 12px;
                   padding: 0 6px; color: #31445f; }
QLabel { background: transparent; }
QLabel[muted="true"] { color: #6b788e; font-size: 12px; }
QLabel#appTitle { font-size: 25px; font-weight: 700; color: #182e50; }
QLabel#modeBadge { background: #e1eaf9; color: #315486; border-radius: 6px; padding: 7px 12px; }
QLabel#modeBadge[demo="true"] { background: #fff1cf; color: #805c13; }
QPushButton { background: #ffffff; border: 1px solid #cbd5e3; border-radius: 5px; padding: 6px 13px; }
QPushButton:hover { background: #eaf1fc; border-color: #7ba4df; }
QPushButton:pressed { background: #dce8fc; }
QPushButton[primary="true"] { background: #2863c5; color: #ffffff; border-color: #2863c5; font-weight: 600; }
QPushButton[primary="true"]:hover { background: #1d52ab; }
QPushButton[danger="true"] { color: #b33f37; border-color: #dca49e; }
QPushButton:disabled { color: #9ba5b5; background: #eef1f5; border-color: #dce1e9; }
QLineEdit, QComboBox, QPlainTextEdit, QTableView, QTableWidget { background: white;
    border: 1px solid #d5deea; border-radius: 4px; padding: 5px; selection-background-color: #cee0fd; }
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus { border-color: #568bdb; }
QLineEdit:disabled, QComboBox:disabled { color: #8793a6; background: #f1f4f8; }
QComboBox { min-height: 23px; padding-right: 18px; }
QComboBox QAbstractItemView { background: white; selection-background-color: #d9e7fd; }
QCheckBox { spacing: 8px; font-weight: 400; }
QWidget#navigationColumn { background: #e7edf5; border-radius: 8px; }
QListWidget#navigation { background: transparent; border: none; outline: none; font-size: 14px; }
QListWidget#navigation::item { padding: 13px 12px; margin-bottom: 6px; border-radius: 5px; }
QListWidget#navigation::item:selected { background: #d1dff3; color: #204c8d; font-weight: 600; }
QListWidget#navigation::item:hover { background: #dae4f1; }
QPlainTextEdit#operationLog { background: #172335; color: #d1ddec; border-color: #172335; font-size: 12px; }
QHeaderView::section { background: #e9eef5; border: none; padding: 7px; font-weight: 500; }
QTableView { alternate-background-color: #f6f8fc; gridline-color: #e6ebf2; }
QProgressBar { background: #e2e8f2; border: none; border-radius: 4px; text-align: center; }
QProgressBar::chunk { background: #4b83d4; border-radius: 4px; }
QStatusBar { background: #e8edf5; color: #52657e; }
QSplitter::handle { background: transparent; width: 8px; height: 8px; }
QTabWidget::pane { border: 1px solid #dce3ed; background: #f5f7fb; border-radius: 5px; }
QTabBar::tab { background: #e9eef5; padding: 9px 22px; border: 1px solid #dce3ed; }
QTabBar::tab:selected { background: #ffffff; color: #245caa; border-bottom-color: #ffffff; }
"""
