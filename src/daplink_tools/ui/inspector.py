"""Parse firmware files off the UI thread for preview.

Preview never needs the hardware worker, so it works while the probe is busy or the backend
restarts. Programming still re-reads the file in the worker and uses that snapshot.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from daplink_tools.core.images import load_image, load_images
from daplink_tools.core.models import ToolError
from daplink_tools.core.partitions import partitions_for


class _Task(QRunnable):
    def __init__(self, owner: ImageInspector, token: int, path: str, base: int | None, specs: list | None):
        super().__init__()
        self.owner, self.token, self.path, self.base, self.specs = owner, token, path, base, specs

    def run(self) -> None:
        try:
            if self.specs is not None:
                # Several images: overlaps are reported, not refused, so the page can show them.
                image_set = load_images(self.specs, strict=False)
                summary = {**image_set.summary(), "overlaps": list(image_set.overlaps)}
                for image in summary["images"]:
                    image["mtime"] = Path(image["path"]).stat().st_mtime
                summary.update(path=self.specs[0]["path"], mtime=summary["images"][0]["mtime"])
                data = image_set.segments
            else:
                image = load_image(self.path, self.base)
                summary = image.summary()
                stat = Path(self.path).stat()
                summary.update(path=self.path, mtime=stat.st_mtime, file_size=stat.st_size)
                data = image.segments
            paths = [image["path"] for image in summary["images"]] if self.specs is not None else [self.path]
            try:
                summary.update(partitions_for(paths, summary["segments"], data))
            except Exception:  # The partition table only adds detail to the preview.
                pass
        except ToolError as exc:
            self.owner.failed.emit(self.token, str(exc))
        except Exception as exc:  # A preview must never take the window down.
            self.owner.failed.emit(self.token, f"解析失败：{exc}")
        else:
            self.owner.finished.emit(self.token, summary)


class ImageInspector(QObject):
    finished = Signal(int, dict)
    failed = Signal(int, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._token = 0
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)

    def inspect(self, path: str, base: int | None = None) -> int:
        """Queue a parse; results carry the returned token so stale ones can be ignored."""
        self._token += 1
        self._pool.start(_Task(self, self._token, path, base, None))
        return self._token

    def inspect_images(self, specs: list[dict]) -> int:
        """Several images (``{"path", "base_address"}``), as one summary with their overlaps."""
        self._token += 1
        self._pool.start(_Task(self, self._token, "", None, [dict(spec) for spec in specs]))
        return self._token

    def wait(self, msecs: int = 5000) -> bool:
        return self._pool.waitForDone(msecs)
