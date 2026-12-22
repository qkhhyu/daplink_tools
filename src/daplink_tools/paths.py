"""Locations relative to the tool installation, independent of the launch directory."""

from __future__ import annotations

import sys
from pathlib import Path


def tool_root() -> Path:
    """Use the checkout for source runs, or the executable directory for installed/frozen runs."""
    if not getattr(sys, "frozen", False):
        root = Path(__file__).resolve().parents[2]
        if (root / "pyproject.toml").is_file() and (root / "src" / "daplink_tools").is_dir():
            return root
    return Path(sys.executable).resolve().parent


def default_record_dir() -> Path:
    """The recorder creates this directory when recording starts, including missing parents."""
    return tool_root() / "rtt"


def default_backup_dir() -> Path:
    """Memory backups (docs/storage-api.md); beside the RTT logs, created on the first backup."""
    return tool_root() / "backups"


def default_watch_dir() -> Path:
    """Variable watch records (docs/watch-api.md#记录); created when the first record starts."""
    return tool_root() / "watch"


def default_snapshot_dir() -> Path:
    """Fault snapshots (docs/fault-api.md#快照文件); created when the first snapshot is saved."""
    return tool_root() / "snapshots"


def default_serial_dir() -> Path:
    """Serial port logs (docs/serial-api.md#记录); beside the RTT logs, created on the first open."""
    return tool_root() / "serial"


def default_report_dir() -> Path:
    """Reports of automated checks (docs/flow-api.md); created by the first run."""
    return tool_root() / "reports"
