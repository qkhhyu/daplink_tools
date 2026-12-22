import pytest

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.core.models import ConnectionConfig, OperationContext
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


@pytest.fixture
def context():
    return OperationContext()


@pytest.fixture
def service():
    backend = DemoBackend()
    backend.connect(ConnectionConfig(probe_id="DEMO-CMSIS-DAP-001"))
    return OperationService(backend)
