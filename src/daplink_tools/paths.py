"""Locations relative to the tool installation, independent of the launch directory.

How paths are written to files, so that a project folder or the tool folder can move to another place
or another computer (docs/ui-design.md#路径的保存方式):

- Files a project names (firmware, ELF, SVD, …) are written relative to the project file's folder, see
  ``relative_path``/``absolute_path`` and ``settings.profile_paths``.
- Folders the tool writes to (logs, backups, records, …) are written as "" for the default folder and
  relative to the tool folder inside it, see ``saved_dir``/``folder_from``.
"""

from __future__ import annotations

import os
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


# --- paths written to files -------------------------------------------------------------------------


def relative_path(path: str, base: str | Path, *, outside: bool = False) -> str:
    """``path`` as written to a file kept in ``base``: relative, with "/", when it can be.

    ``outside``: also paths beside ``base`` ("../"), for project files, which travel with the folder
    they sit in; only below a folder the two share, never up to the root of the drive. Without it only
    paths inside ``base`` become relative. Paths on another drive, paths that share only the drive, and
    paths that are relative already come back as they are.
    """
    text = (path or "").strip()
    if not text or not os.path.isabs(text):
        return text
    target, folder = os.path.normpath(text), os.path.normpath(os.path.abspath(str(base)))
    try:
        relative = os.path.relpath(target, folder)
    except ValueError:  # Another drive or share: only the absolute path names it.
        return text
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        shared = os.path.commonpath([target, folder])
        if not outside or os.path.dirname(shared) == shared:  # Up to the root: no folder in common.
            return text
    return Path(relative).as_posix()


def absolute_path(path: str, base: str | Path) -> str:
    """A path read from a file kept in ``base``: relative ones are taken from ``base``."""
    text = (path or "").strip()
    if not text or os.path.isabs(text):
        return text
    return os.path.normpath(os.path.join(os.path.abspath(str(base)), text))


def _same_path(first: str | Path, second: str | Path) -> bool:
    def key(path):
        return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))

    return key(first) == key(second)


def saved_dir(path: str, default: str | Path) -> str:
    """An output folder as written to settings and project files: "" for ``default``, relative to the
    tool folder inside it, otherwise absolute. Read back with ``folder_from``."""
    text = (path or "").strip()
    if not text:
        return ""
    if os.path.isabs(text) and _same_path(text, default):
        return ""
    return relative_path(text, tool_root())


def folder_from(saved, default: str | Path) -> str:
    """The output folder a saved value (or a folder typed in a page) names: ``default`` for "", a
    relative one inside the tool folder, an absolute one as it is."""
    text = saved.strip() if isinstance(saved, str) else ""
    if not text:
        return str(default)
    return absolute_path(text, tool_root())
