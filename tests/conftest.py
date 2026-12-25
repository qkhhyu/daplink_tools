import struct

import pytest

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.core.models import ConnectionConfig, OperationContext
from daplink_tools.core.partitions import MCUBOOT_MAGIC
from daplink_tools.core.service import OperationService


@pytest.fixture(autouse=True)
def rtt_log_dir(tmp_path, monkeypatch):
    """Keep automatic GUI recordings in tmp_path instead of the tool installation."""
    folder = tmp_path / "rtt-logs"
    monkeypatch.setattr("daplink_tools.ui.rtt_page.default_record_dir", lambda: str(folder))
    return folder


@pytest.fixture(autouse=True)
def backup_dir(tmp_path, monkeypatch):
    """Keep backups made by GUI tests in tmp_path instead of the tool installation."""
    folder = tmp_path / "backups"
    monkeypatch.setattr("daplink_tools.ui.main_window.default_backup_dir", lambda: folder)
    return folder


@pytest.fixture(autouse=True)
def watch_dir(tmp_path, monkeypatch):
    """Keep variable records made by GUI tests in tmp_path instead of the tool installation."""
    folder = tmp_path / "watch"
    monkeypatch.setattr("daplink_tools.ui.watch_page.default_watch_dir", lambda: folder)
    return folder


@pytest.fixture(autouse=True)
def snapshot_dir(tmp_path, monkeypatch):
    """Keep fault snapshots saved by GUI tests in tmp_path instead of the tool installation."""
    folder = tmp_path / "snapshots"
    monkeypatch.setattr("daplink_tools.ui.diagnostics_page.default_snapshot_dir", lambda: folder)
    return folder


def _signed_image(code: bytes, version=(1, 2, 3, 4), header_size=0x200, protected: bytes = b"") -> bytes:
    protected_area = struct.pack("<HH", 0x6908, 4 + len(protected)) + protected if protected else b""
    header = struct.pack("<IIHHII", MCUBOOT_MAGIC, 0, header_size, len(protected_area), len(code), 0)
    header += struct.pack("<BBHI", *version)
    tlvs = struct.pack("<HH", 0x10, 32) + bytes(32)  # The SHA-256 of the image.
    unprotected = struct.pack("<HH", 0x6907, 4 + len(tlvs)) + tlvs
    return header.ljust(header_size, b"\0") + code + protected_area + unprotected


@pytest.fixture
def signed_image():
    """Builds an image as imgtool signs it for MCUboot: header, code, protected TLVs, TLV area."""
    return _signed_image


@pytest.fixture
def context():
    return OperationContext()


@pytest.fixture
def service():
    backend = DemoBackend()
    backend.connect(ConnectionConfig(probe_id="DEMO-CMSIS-DAP-001"))
    return OperationService(backend)
