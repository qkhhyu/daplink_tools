"""Records of a variable watch: a CSV of the samples and a description (docs/watch-api.md#记录).

Written by the window on a background thread, never by the worker. The display history has a limit;
a record does not. Each record is two files with one stem, ``watch-YYYYMMDD-HHMMSS``:

- ``.csv``: UTF-8 with a BOM (Excel opens it as is), CRLF. ``seq``, ``time_s``, ``wall_time``, ``cpu``,
  ``span_ms``, then the columns of each item (core/watch.py ``columns`` and ``cells``).
- ``.watch.json``: what was watched (ELF, target, probe, period, each item's address, type, source and
  columns); ``closed`` is added when the record ends.
"""

from __future__ import annotations

import base64
import csv
import json
from datetime import datetime, timedelta
from pathlib import Path

from daplink_tools import __version__

from .models import ToolError
from .watch import cells, columns, decode, split

FORMAT = "daplink-tools/watch-record"
VERSION = 1
CSV_SUFFIX, META_SUFFIX = ".csv", ".watch.json"
FIXED_COLUMNS = ["seq", "time_s", "wall_time", "cpu", "span_ms"]


def record_name(created: datetime) -> str:
    return created.strftime("watch-%Y%m%d-%H%M%S")


def unique_stem(folder: str | Path, name: str) -> Path:
    """A stem in ``folder`` that no record uses yet: name, name-2, name-3, …"""
    folder = Path(folder)
    candidate, number = folder / name, 1
    while any(candidate.with_name(candidate.name + suffix).exists() for suffix in (CSV_SUFFIX, META_SUFFIX)):
        number += 1
        candidate = folder / f"{name}-{number}"
    return candidate


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds")


class WatchRecord:
    """One record being written. Not thread-safe: write and close it from one thread."""

    def __init__(
        self,
        folder: str | Path,
        items: list[dict],
        *,
        started: str,
        interval_ms: int,
        elf: dict | None = None,
        target: str = "",
        probe: dict | None = None,
        created: datetime | None = None,
    ):
        """``started`` is the watch's ``started`` (the wall time of its sample 0): ``wall_time`` of a
        row is that plus the row's ``t``."""
        if not items:
            raise ToolError("没有观察项，无法记录")
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        created = created or datetime.now().astimezone()
        stem = unique_stem(folder, record_name(created))
        self.csv_path = stem.with_name(stem.name + CSV_SUFFIX)
        self.meta_path = stem.with_name(stem.name + META_SUFFIX)
        self.items = items
        self._started = datetime.fromisoformat(started)
        self.rows = 0
        self.first_t: float | None = None
        self.last_t: float | None = None
        self.metadata = {
            "format": FORMAT,
            "version": VERSION,
            "created": _iso(created),
            "tool": f"daplink-tools {__version__}",
            "csv": self.csv_path.name,
            "elf": elf,
            "target": target,
            "probe": probe or {},
            "interval_ms": interval_ms,
            "items": [
                {"expression": item["expression"], "columns": columns(item)}
                | {key: value for key, value in item.items() if key != "expression"}
                for item in items
            ],
        }
        self._write_metadata()
        self._file = open(self.csv_path, "w", encoding="utf-8-sig", newline="")
        try:
            self._csv = csv.writer(self._file, lineterminator="\r\n")
            self._csv.writerow(FIXED_COLUMNS + [name for item in items for name in columns(item)])
            self._file.flush()
        except BaseException:
            self._file.close()
            raise

    @property
    def stem(self) -> str:
        return self.csv_path.name[: -len(CSV_SUFFIX)]

    def write(self, samples: list[dict]) -> None:
        """Append samples as watch_data carries them (``data`` in Base64, or bytes)."""
        for sample in samples:
            data = sample["data"]
            raw = base64.b64decode(data) if isinstance(data, str) else bytes(data)
            values = [decode(item, part) for item, part in zip(self.items, split(self.items, raw))]
            t = float(sample["t"])
            self._csv.writerow(
                [
                    str(sample["seq"]),
                    f"{t:.4f}",
                    _iso(self._started + timedelta(seconds=t)),
                    sample.get("cpu", ""),
                    f"{float(sample.get('span_ms', 0)):.1f}",
                    *[cell for item, value in zip(self.items, values) for cell in cells(item, value)],
                ]
            )
            self.rows += 1
            self.first_t = t if self.first_t is None else self.first_t
            self.last_t = t
        self._file.flush()

    def close(self, reason: str, missed: int = 0) -> dict:
        """Finish the record; ``missed`` is how many periods the watch skipped while it was written."""
        if not self._file.closed:
            self._file.close()
        self.metadata["closed"] = {
            "samples": self.rows,
            "missed": missed,
            "duration_s": round((self.last_t or 0.0) - (self.first_t or 0.0), 4),
            "reason": reason,
        }
        self._write_metadata()
        return self.summary()

    def summary(self) -> dict:
        return {
            "csv": str(self.csv_path),
            "metadata": str(self.meta_path),
            "rows": self.rows,
            "bytes": self.csv_path.stat().st_size if self.csv_path.exists() else 0,
        }

    def _write_metadata(self) -> None:
        temporary = self.meta_path.with_name(self.meta_path.name + ".tmp")
        temporary.write_text(json.dumps(self.metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.meta_path)


def load_record(path: str | Path) -> dict:
    """The description of a record (its ``.watch.json``, or the ``.csv`` beside it)."""
    path = Path(path)
    if path.name.endswith(CSV_SUFFIX):
        path = path.with_name(path.name[: -len(CSV_SUFFIX)] + META_SUFFIX)
    try:
        if path.stat().st_size > 4 * 1024 * 1024:
            raise ToolError("记录描述文件超过 4 MiB")
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ToolError(f"无法读取记录描述：{exc}") from exc
    if not isinstance(data, dict) or data.get("format") != FORMAT or data.get("version") != VERSION:
        raise ToolError("不是本工具的变量记录，或版本不支持")
    return data
