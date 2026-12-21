"""Run file work (backups, comparisons) off the UI thread.

These calls never need the hardware worker, so they also run while the probe is busy or the backend
restarts. Callbacks run on the UI thread, in the order the jobs were queued.
"""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from daplink_tools.core.models import ToolError


class _Job(QRunnable):
    def __init__(self, owner: Tasks, token: int, function: Callable, args: tuple):
        super().__init__()
        self.owner, self.token, self.function, self.args = owner, token, function, args

    def run(self) -> None:
        try:
            result = self.function(*self.args)
        except ToolError as exc:
            self.owner._failed.emit(self.token, str(exc), exc.code or "")
        except Exception as exc:  # A file problem must never take the window down.
            self.owner._failed.emit(self.token, f"{type(exc).__name__}：{exc}", "")
        else:
            self.owner._finished.emit(self.token, result)


class Tasks(QObject):
    """One job at a time, so a listing never reads a backup that is still being written."""

    _finished = Signal(int, object)
    _failed = Signal(int, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._token = 0
        self._callbacks: dict[int, tuple[Callable | None, Callable | None]] = {}
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._finished.connect(self._done)
        self._failed.connect(self._error)

    def run(
        self, function: Callable, *args, done: Callable | None = None, failed: Callable | None = None
    ) -> int:
        """Queue ``function(*args)``. ``done(result)`` or ``failed(message, code)`` follows on the UI thread."""
        self._token += 1
        self._callbacks[self._token] = (done, failed)
        self._pool.start(_Job(self, self._token, function, args))
        return self._token

    @property
    def busy(self) -> bool:
        return bool(self._callbacks)

    def wait(self, msecs: int = 5000) -> bool:
        return self._pool.waitForDone(msecs)

    def _done(self, token: int, result) -> None:
        done, _ = self._callbacks.pop(token, (None, None))
        if done is not None:
            done(result)

    def _error(self, token: int, message: str, code: str) -> None:
        _, failed = self._callbacks.pop(token, (None, None))
        if failed is not None:
            failed(message, code)
