from __future__ import annotations

import glob
import json
import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable

from daplink_tools import __version__

from .textlog import Line, TextLog, format_text_header

SPACE_INTERVAL = 1 << 20


class RenameError(OSError):
    """Retention rename failed, but append handles have been restored."""


class SpaceError(OSError):
    pass


@dataclass
class Volume:
    kind: str
    path: Path
    index: int
    size: int = 0
    has_events: bool = False
    handle: BinaryIO | None = None


class RotatingCapture:
    """One capture's append-only text/raw files, retained even after acquisition stops."""

    _live: set[Path] = set()

    def __init__(
        self,
        directory: str,
        stream_id: str,
        max_bytes: int,
        max_files: int = 0,
        *,
        keep: bool = True,
        text: bool = True,
        raw: bool = True,
        min_free_bytes: int = 512 * 1024 * 1024,
        config: dict | None = None,
        connection: dict | None = None,
        started_at: datetime | None = None,
        prefix: str = "rtt",
        header_event: str = "rtt_record_header",
        header_version: int = 2,
        header_fields: dict | None = None,
        textlog: TextLog | None = None,
        text_header: Callable[[dict], str] | None = None,
        label: str = "RTT",
    ):
        """``prefix`` … ``label`` let other sources (serial ports, docs/serial-api.md#记录) share the files'
        rules: ``header_fields`` replace the RTT ``connection`` in the header, ``textlog`` and ``text_header``
        format the text files, ``label`` names the source in error messages."""
        self.directory = Path(directory).expanduser().resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.started_at = (started_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
        self.prefix = f"{prefix}-{self.started_at.astimezone():%Y%m%d-%H%M%S}-{stream_id[:8]}"
        self.stream_id, self.config, self.connection = stream_id, config or {}, connection or {}
        self.header_event, self.header_version, self.header_fields = (
            header_event,
            header_version,
            header_fields,
        )
        self.text_header, self.label = text_header or format_text_header, label
        self.keep, self.text, self.raw = keep, text, raw
        self.max_bytes, self.max_files, self.min_free_bytes = max_bytes, max_files, min_free_bytes
        self.volumes: list[Volume] = []
        self.current: dict[str, Volume] = {}
        self.indices = {"log": 0, "jsonl": 0}
        self.bytes = self._since_check = 0
        self.active = True
        self.changed = False
        self.textlog = textlog or TextLog()
        self._lease_path = self.directory / f"{self.prefix}.lock"
        self._lease = None
        self._owns_lease = False
        self.error = ""
        # Also protect stopped temporary captures: Save remains available until the next start.
        try:
            self._check_space()
            self._lease = self._lease_path.open("xb+")
            self._owns_lease = True
            self._lease.write(b"1")
            self._lease.flush()
            self._lock(self._lease)
            self._save_intent()
            self._live.add(self._lease_path)
            if text:
                self._rotate("log")
            if raw:
                self._rotate("jsonl")
        except SpaceError as exc:
            self.error = str(exc)
            self.close(flush=False)
        except OSError:
            self.close(flush=False)
            for volume in self.volumes:
                volume.path.unlink(missing_ok=True)
            self.release()
            raise

    @staticmethod
    def _lock(handle):
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @classmethod
    def clean_stale(cls, directory: str, prefix: str = "rtt") -> None:
        """Remove abandoned temporary logs of ``prefix`` only; live captures are locked."""
        root = Path(directory).expanduser().resolve()
        if not root.is_dir():
            return
        parts = prefix.count("-") + 4  # prefix, date, time, ID; a later volume adds "-002".
        groups: dict[Path, list[Path]] = {}
        for path in root.glob(f"{glob.escape(prefix)}-*.part"):
            base = path.name.split(".", 1)[0]
            if len(base.split("-")) > parts and base.rsplit("-", 1)[-1].isdigit():
                base = base.rsplit("-", 1)[0]
            groups.setdefault(root / f"{base}.lock", []).append(path)
        for lease in root.glob(f"{glob.escape(prefix)}-*.lock"):
            groups.setdefault(lease, [])
        for lease, paths in groups.items():
            if lease in cls._live or lease.is_symlink():
                continue
            handle = None
            keep_pending = False
            try:
                if lease.exists():
                    handle = lease.open("r+b")
                    cls._lock(handle)
                    handle.seek(1)
                    try:
                        keep_pending = json.loads(handle.read()).get("keep") is True
                    except (ValueError, AttributeError):
                        pass
                remaining = False
                for path in paths:
                    if not path.is_symlink():
                        try:
                            if keep_pending:
                                target = Path(str(path).removesuffix(".part"))
                                if target.exists():
                                    raise FileExistsError(str(target))
                                os.replace(path, target)
                            else:
                                path.unlink()
                        except OSError:
                            remaining = True
            except OSError:
                continue
            finally:
                if handle:
                    handle.close()
            if not (keep_pending and remaining):
                try:
                    lease.unlink(missing_ok=True)
                except OSError:
                    pass

    def _save_intent(self):
        if self._lease:
            self._lease.seek(1)
            self._lease.write(json.dumps({"keep": self.keep}).encode("ascii"))
            self._lease.truncate()
            self._lease.flush()

    @property
    def files(self) -> list[Path]:
        return [v.path for v in self.volumes]

    def _check_space(self):
        if self.min_free_bytes and shutil.disk_usage(self.directory).free < self.min_free_bytes:
            raise SpaceError(f"{self.label} 记录剩余空间低于 {self.min_free_bytes} 字节下限")
        self._since_check = 0

    def _header(self, kind: str, index: int) -> bytes:
        header = {
            "event": self.header_event,
            "version": self.header_version,
            "stream_id": self.stream_id,
            "volume": index,
            "started_at": self.started_at.isoformat(timespec="milliseconds"),
            "tool_version": __version__,
            "config": self.config,
            **({"connection": self.connection} if self.header_fields is None else self.header_fields),
        }
        return self._json(header) if kind == "jsonl" else self.text_header(header).encode("utf-8")

    @staticmethod
    def _json(event: dict) -> bytes:
        return (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")

    def _append(self, volume: Volume, raw: bytes):
        if self._since_check + len(raw) >= SPACE_INTERVAL:
            self._check_space()
        written = volume.handle.write(raw)
        if written != len(raw):
            raise OSError(f"{self.label} 日志未完整写入")
        volume.handle.flush()
        volume.size += written
        self.bytes += written
        self._since_check += written

    def _rotate(self, kind: str):
        self._check_space()
        previous = self.current.get(kind)
        if previous and previous.handle:
            previous.handle.close()
            previous.handle = None
        self.indices[kind] += 1
        index = self.indices[kind]
        suffix = "" if index == 1 else f"-{index:03d}"
        base = self.directory / f"{self.prefix}{suffix}.{kind}"
        path = Path(str(base) + ("" if self.keep else ".part"))
        counterpart = Path(str(base) + ".part") if self.keep else base
        if counterpart.exists():
            raise FileExistsError(f"{self.label} 日志已存在：{counterpart}")
        volume = Volume(kind, path, index, handle=path.open("xb"))
        self.volumes.append(volume)
        self.current[kind] = volume
        self.changed = True
        self._append(volume, self._header(kind, index))
        if self.max_files:
            same = [v for v in self.volumes if v.kind == kind]
            for old in same[: -self.max_files]:
                old.path.unlink()
                self.volumes.remove(old)

    def _needs_rotation(self, kind: str, size: int) -> bool:
        volume = self.current[kind]
        return volume.has_events and volume.size + size > self.max_bytes

    def _lines(self, lines: list[Line]):
        for line in lines:
            payload = line.format().encode("utf-8")
            if self._needs_rotation("log", len(payload)):
                # Drain other unfinished channels before switching volumes. Limits are soft:
                # complete lines and the header are never split at arbitrary byte boundaries.
                for pending in self.textlog.flush():
                    self._append(self.current["log"], pending.format().encode("utf-8"))
                self._rotate("log")
            self._append(self.current["log"], payload)
            self.current["log"].has_events = True

    def write(self, event: dict):
        if not self.active:
            return
        payload = self._json(event) if self.raw else b""
        # A record notification describes the volume created by the preceding event. Let the
        # notification follow it in that volume, rather than recursively rotating itself.
        notice = str(event.get("event", "")).endswith("_record")
        if self.raw and not notice and self._needs_rotation("jsonl", len(payload)):
            if self.text:
                self._lines(self.textlog.flush())
            self._rotate("jsonl")
        if self.raw:
            self._append(self.current["jsonl"], payload)
            self.current["jsonl"].has_events = True
        if self.text:
            self._lines(self.textlog.feed(event, event.get("monotonic", time.monotonic())))

    def idle(self, now: float):
        if self.active and self.text:
            self._lines(self.textlog.flush(idle_at=now))

    def flush_text(self):
        """Write unfinished lines now, e.g. before a serial port changes its encoding or line ending."""
        if self.active and self.text:
            self._lines(self.textlog.flush())

    def set_keep(self, keep: bool):
        self.keep = keep
        self._save_intent()
        if not self.volumes or any(not v.path.exists() for v in self.volumes):
            raise OSError(f"本次 {self.label} 记录文件已不存在")
        for volume in self.current.values():
            if volume.handle:
                volume.handle.close()
                volume.handle = None
        errors = []
        try:
            for volume in self.volumes:
                current = volume.path
                target = Path(str(current).removesuffix(".part")) if keep else Path(str(current) + ".part")
                if current.name.endswith(".part") == (not keep):
                    continue
                for attempt in range(3):
                    try:
                        if target.exists():
                            raise FileExistsError(f"不覆盖已有文件：{target}")
                        os.replace(current, target)
                        volume.path = target
                        break
                    except OSError as exc:
                        if attempt == 2:
                            errors.append(str(exc))
                        else:
                            time.sleep(0.02 * (attempt + 1))
        finally:
            if self.active:
                for volume in self.current.values():
                    volume.handle = volume.path.open("r+b")
                    volume.handle.seek(0, os.SEEK_END)
        self.changed = True
        if errors:
            raise RenameError("；".join(errors))

    def close(self, flush: bool = True):
        try:
            if self.active and self.text and flush:
                self._lines(self.textlog.flush())
        finally:
            self.active = False
            errors = []
            for volume in self.current.values():
                if volume.handle:
                    try:
                        volume.handle.close()
                    except OSError as exc:
                        errors.append(str(exc))
                    finally:
                        volume.handle = None
            if errors:
                raise OSError("；".join(errors))

    def cleanup(self):
        self.close()
        if not self.keep:
            errors = []
            for volume in list(self.volumes):
                try:
                    volume.path.unlink(missing_ok=True)
                    self.volumes.remove(volume)
                except OSError as exc:
                    errors.append(str(exc))
            self.changed = True
            if errors:
                raise OSError("；".join(errors))

    def release(self):
        if not self._owns_lease:
            return
        if self._lease:
            self._lease.close()
            self._lease = None
        self._live.discard(self._lease_path)
        self._owns_lease = False
        if self.keep and any(path.name.endswith(".part") for path in self.files):
            return  # Persist Save intent if a file remained busy even at shutdown.
        try:
            self._lease_path.unlink(missing_ok=True)
        except OSError:
            pass
