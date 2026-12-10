from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QLineEdit


class FileDropEdit(QLineEdit):
    file_dropped = Signal(str)

    def __init__(self, suffixes: tuple[str, ...], parent=None):
        super().__init__(parent)
        self.suffixes = suffixes
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile() and urls[0].toLocalFile().lower().endswith(self.suffixes):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile():
            path = urls[0].toLocalFile()
            if path.lower().endswith(self.suffixes):
                self.setText(path)
                self.file_dropped.emit(path)
                event.acceptProposedAction()


class HexTableModel(QAbstractTableModel):
    """Virtual hex view; retains full read data but only renders a bounded preview."""

    PREVIEW_BYTES = 65536

    def __init__(self, parent=None):
        super().__init__(parent)
        self.address = 0
        self.raw = b""

    def set_data(self, address: int, data: bytes) -> None:
        self.beginResetModel()
        self.address, self.raw = address, data
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        if parent.isValid():
            return 0
        return (min(len(self.raw), self.PREVIEW_BYTES) + 15) // 16

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else 18

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            if section == 0:
                return "地址"
            if section == 17:
                return "ASCII"
            return f"{section - 1:02X}"
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        if role == Qt.ItemDataRole.FontRole:
            return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignCenter
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        offset, column = index.row() * 16, index.column()
        if column == 0:
            return f"{self.address + offset:08X}"
        if column == 17:
            return "".join(chr(byte) if 32 <= byte < 127 else "." for byte in self.raw[offset : offset + 16])
        at = offset + column - 1
        return f"{self.raw[at]:02X}" if at < len(self.raw) else ""
