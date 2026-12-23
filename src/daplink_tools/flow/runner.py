"""Run a flow (docs/flow-api.md#运行-flow_run) through a FlowHost and build its report.

The worker implements FlowHost on its existing operations (programming, reset, RTT capture, serial ports,
core_snapshot). The runner owns the timeline: the steps, reading positions, timeouts, events and the report.
All host calls come from the thread that calls run(); waiting happens only inside host.poll().
"""

from __future__ import annotations

import copy
import os
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from daplink_tools.core.errors import Cancelled, ToolError

from .matcher import TAIL_LINES, Condition, Hit, Line, Matcher, compact
from .report import (
    REPORT_FORMAT,
    REPORT_VERSION,
    iso_time,
    report_name,
    snapshot_name,
    unused_name,
    write_report,
)
from .schema import NEWLINES, clip, escape_text, flow_sha256, format_seconds, step_label, validate

POLL_INTERVAL = 0.05  # Longest host.poll(); cancellation and timeouts are checked between polls.
EPSILON = 1e-6  # Clock tolerance when comparing with deadlines.
MAX_SHOWN = 256  # Characters of sent text or hex in a step detail.
MAX_MESSAGE_LINE = 200  # Characters of a line quoted in reason.message.


@dataclass(frozen=True)
class Chunk:
    """Text from a source: decoded, and possibly with CR, ANSI sequences and partial lines."""

    source: str
    channel: int | None  # RTT up channel; None for serial sources.
    text: str
    time: float  # host.monotonic() when it arrived.


class FlowHost(Protocol):
    """What the runner needs from the worker (docs/flow-api.md#运行-flow_run)."""

    def monotonic(self) -> float: ...

    def check_cancel(self) -> None:
        """Raise daplink_tools.core.errors.Cancelled when the run should stop."""

    def is_transport_error(self, error: BaseException) -> bool: ...

    def environment(self) -> dict: ...

    def open_sources(self, sources: dict, record_dir: str | None) -> dict:
        """Start or reuse every source; per-source info for the report, whose ``record_files`` become
        files.logs. ToolError(code="FLOW_SOURCE_UNAVAILABLE") when a source cannot be used."""

    def close_sources(self) -> dict | None:
        """Always called at the end. May return per-source info to merge into the report (later log volumes)."""

    def poll(self, timeout: float) -> list[Chunk]:
        """Wait at most ``timeout`` seconds (the runner passes ≤ 0.05); also drives RTT and watch polling."""

    def source_error(self, source: str) -> str | None:
        """Why a source can no longer deliver text (permanent failure), or None."""

    def program(self, images: list[dict], preserve: bool, reset_before: bool, run_after: bool) -> dict:
        """``images``: ``[{"path": absolute, "base_address"?}]``. Returns ``{"files": [{"size", "sha256"}],
        "bytes", "verified", "state"}``; ToolError on failure, Cancelled at a safe point."""

    def reset(self, halt: bool) -> dict:
        """Returns ``{"reset_type", "state"}``."""

    def send(self, source: str, channel: int | None, data: bytes) -> dict:
        """Returns ``{"bytes": n, "complete": bool}``."""

    def snapshot(self, keep_halted: bool, path: str) -> dict:
        """Write the F4 snapshot file to ``path``; returns ``{"path", "error", "kept_halted"}``."""


@dataclass
class _Outcome:
    result: str  # failed, error or cancelled
    code: str
    message: str
    step: int | None = None
    details: dict = field(default_factory=dict)

    def reason(self) -> dict:
        reason = {"code": self.code, "step": self.step, "message": self.message}
        if self.details:
            reason["details"] = self.details
        return reason


class FlowRunner:
    """One run of one flow.

    ``flow`` is the flow as written: it is validated again here (FLOW_INVALID), while the report keeps it
    unchanged in ``flow.definition`` and hashes it for ``flow.sha256``. Relative image and ELF paths are
    resolved against ``base_dir``. ``emit`` receives ``flow_step`` events without ``id``.
    """

    def __init__(
        self,
        flow: dict,
        host: FlowHost,
        *,
        base_dir: str,
        report_dir: str,
        emit: Callable[[dict], None] = lambda event: None,
        run_id: str | None = None,
        started_at: datetime | None = None,
    ):
        self.definition = copy.deepcopy(flow)
        self.flow = validate(flow)
        self.host = host
        self.base_dir = os.path.abspath(base_dir)
        self.report_dir = report_dir
        self.emit = emit
        self.run_id = run_id or uuid.uuid4().hex
        self.started_at = started_at
        self.labels = [step_label(step, self.flow["sources"]) for step in self.flow["steps"]]
        self._flow_fail = [Condition(spec) for spec in self.flow["fail"]]
        self._matcher = Matcher()
        self._infos: dict = {}
        self._entries: list[dict] = []
        self._t0 = self._total = 0.0

    def run(self) -> dict:
        """Run every step and return the report, also written to the report directory.

        Flow outcomes (passed, failed, error, cancelled) are results, not exceptions. Only a report directory
        that cannot be created or written raises: ToolError FLOW_REPORT_FAILED, before any host call.
        """
        directory = self._report_directory()
        started_at = (self.started_at or datetime.now()).astimezone()
        name = unused_name(directory, report_name(started_at, self.run_id))
        host = self.host
        self._t0 = host.monotonic()
        self._total = self._t0 + self.flow["timeout_ms"] / 1000
        self._matcher, self._infos = Matcher(), {}
        self._entries = [
            {"index": index, "type": step["type"], "label": self.labels[index], "status": "skipped"}
            for index, step in enumerate(self.flow["steps"])
        ]
        environment, outcome, snapshot = {}, None, None
        try:
            try:
                environment = self._environment()
            except Exception as exc:
                outcome = self._start_failure(exc)
            else:
                outcome = self._open_sources(directory)
            if outcome is None:
                outcome = self._run_steps()
            for entry in self._entries:
                if entry["status"] == "skipped":
                    self._emit(entry)
            if self._wants_snapshot(outcome):
                snapshot = self._snapshot(directory / snapshot_name(name))
        finally:
            closed = self._close_sources()
        finished = host.monotonic()
        self._matcher.finish()
        for source, info in (closed or {}).items():
            if isinstance(info, dict):
                self._infos[source] = {**(self._infos.get(source) or {}), **info}
        duration = self._ms(finished)
        report = {
            "format": REPORT_FORMAT,
            "version": REPORT_VERSION,
            "run_id": self.run_id,
            "result": "passed" if outcome is None else outcome.result,
            "reason": None if outcome is None else outcome.reason(),
            "started_at": iso_time(started_at),
            "finished_at": iso_time(started_at + timedelta(milliseconds=duration)),
            "duration_ms": duration,
            "flow": {
                "name": self.flow["name"],
                "steps": len(self.flow["steps"]),
                "sha256": flow_sha256(self.definition),
                "definition": self.definition,
            },
            "environment": environment,
            "sources": self._infos,
            "steps": self._entries,
            "transcript": [self._transcript_line(line) for line in self._matcher.lines()],
            "transcript_dropped": self._matcher.dropped,
            "snapshot": snapshot,
            "files": {"report": str(directory / name), "logs": self._logs()},
        }
        try:
            write_report(report, directory, name)
        except Exception:
            report["files"]["report"] = None  # The result still goes back to the caller.
        return report

    # Start and end.

    def _report_directory(self) -> Path:
        shown = str(self.report_dir or "")
        try:
            if not shown.strip():
                raise OSError("没有报告目录")
            directory = Path(shown).expanduser()
            directory.mkdir(parents=True, exist_ok=True)
            directory = directory.resolve()
            with tempfile.TemporaryFile(dir=directory):
                pass
        except (OSError, ValueError) as exc:
            raise ToolError(
                f"报告目录不可写：{shown}", code="FLOW_REPORT_FAILED", details={"path": shown}
            ) from exc
        return directory

    def _environment(self) -> dict:
        try:
            environment = self.host.environment()
        except Exception as exc:
            if self._transport(exc):
                raise
            return {}
        return dict(environment) if isinstance(environment, dict) else {}

    def _open_sources(self, directory: Path) -> _Outcome | None:
        sources = copy.deepcopy(self.flow["sources"])
        for source in sources.values():
            if source["kind"] == "rtt" and source["elf"]:
                source["elf"] = self._resolve(source["elf"])
        try:
            infos = self.host.open_sources(sources, str(directory) if self.flow["record"] else None)
        except Exception as exc:
            return self._start_failure(exc)
        self._infos = copy.deepcopy(infos) if isinstance(infos, dict) else {}
        newlines = {}
        for name, source in self.flow["sources"].items():
            if source["kind"] == "serial":  # A port the worker already had open keeps its own settings.
                newline = self._config(name).get("newline")
                newlines[name] = newline if newline in NEWLINES else source["newline"]
        self._matcher = Matcher(newlines)
        return None

    def _start_failure(self, exc: Exception) -> _Outcome:
        if isinstance(exc, Cancelled):
            return _Outcome("cancelled", "FLOW_CANCELLED", "已取消")
        if self._transport(exc):
            return _Outcome("error", "FLOW_TRANSPORT_ERROR", f"探针连接中断：{_message(exc)}")
        details = dict(exc.details) if isinstance(exc, ToolError) else {}
        if not (isinstance(exc, ToolError) and exc.code == "FLOW_SOURCE_UNAVAILABLE"):
            details["error"] = _error(exc)
        return _Outcome("error", "FLOW_SOURCE_UNAVAILABLE", _message(exc), details=details)

    def _wants_snapshot(self, outcome: _Outcome | None) -> bool:
        # A lost probe cannot be read; a cancelled run leaves the target alone.
        return (
            outcome is not None
            and outcome.result in ("failed", "error")
            and outcome.code != "FLOW_TRANSPORT_ERROR"
            and self.flow["on_failure"]["snapshot"]
        )

    def _snapshot(self, path: Path) -> dict:
        try:
            result = self.host.snapshot(self.flow["on_failure"]["keep_halted"], str(path))
        except Exception as exc:
            return {"path": None, "error": _message(exc), "kept_halted": False}
        result = result if isinstance(result, dict) else {}
        return {
            "path": result.get("path"),
            "error": result.get("error"),
            "kept_halted": bool(result.get("kept_halted", False)),
        }

    def _close_sources(self) -> dict | None:
        try:
            result = self.host.close_sources()
        except Exception:
            return None
        return result if isinstance(result, dict) else None

    # Steps.

    def _run_steps(self) -> _Outcome | None:
        for index, step in enumerate(self.flow["steps"]):
            outcome = self._run_step(index, step)
            if outcome is not None:
                return outcome
        return None

    def _run_step(self, index: int, step: dict) -> _Outcome | None:
        host = self.host
        entry = self._entries[index]
        start = host.monotonic()
        entry["status"] = "running"
        entry["started_ms"] = self._ms(start)
        self._emit(entry)
        detail = self._detail(step)
        try:
            host.check_cancel()
            if start + EPSILON >= self._total:
                outcome = self._total_timeout(detail)
            else:
                outcome = self._HANDLERS[step["type"]](self, step, start, detail)
                if outcome is None and index == len(self._entries) - 1:
                    # Blocking steps return at a safe point. There is no next step to check
                    # the deadline or cancellation after the last one.
                    host.check_cancel()
                    if host.monotonic() > self._total + EPSILON:
                        outcome = self._total_timeout(detail)
        except Exception as exc:
            outcome = self._step_failure(exc, detail)
        if outcome is None:
            entry["status"] = "passed"
        else:
            outcome.step = index
            entry["status"] = "cancelled" if outcome.result == "cancelled" else "failed"
        entry["duration_ms"] = self._ms(host.monotonic()) - entry["started_ms"]
        entry["detail"] = detail
        self._emit(entry)
        return outcome

    def _detail(self, step: dict) -> dict:
        kind = step["type"]
        if kind == "program":
            return {
                "files": [
                    {"path": item["path"], "resolved": self._resolve(item["path"])} for item in step["files"]
                ]
            }
        if kind == "reset":
            return {}
        if kind == "delay":
            return {"ms": step["ms"]}
        detail = {"source": step["source"]}
        if self._rtt(step["source"]):
            detail["channel"] = step["channel"]
        if kind == "wait":
            detail["condition"] = compact(step["match"])
            detail["timeout_ms"] = step["timeout_ms"]
        elif kind == "observe":
            detail["duration_ms"] = step["duration_ms"]
            detail["lines"] = 0
        return detail

    def _program(self, step: dict, start: float, detail: dict) -> _Outcome | None:
        images = []
        for item, entry in zip(step["files"], detail["files"]):
            image = {"path": entry["resolved"]}
            if "base_address" in item:
                image["base_address"] = item["base_address"]
            images.append(image)
        self._forget_output()
        result = self.host.program(images, step["preserve"], step["reset_before"], step["run_after"])
        result = result if isinstance(result, dict) else {}
        infos = result.get("files") or []
        for position, entry in enumerate(detail["files"]):
            info = infos[position] if position < len(infos) and isinstance(infos[position], dict) else {}
            entry["size"] = info.get("size")
            entry["sha256"] = info.get("sha256")
        detail["bytes"] = result.get("bytes")
        detail["verified"] = result.get("verified")
        detail["run_after"] = step["run_after"]
        detail["state"] = result.get("state")
        if detail["verified"] is not True:
            raise ToolError("烧录未确认读回校验通过")
        return None

    def _reset(self, step: dict, start: float, detail: dict) -> _Outcome | None:
        self._forget_output()
        result = self.host.reset(step["halt"])
        result = result if isinstance(result, dict) else {}
        detail["reset_type"] = result.get("reset_type")
        detail["state"] = result.get("state")
        return None

    def _wait(self, step: dict, start: float, detail: dict) -> _Outcome | None:
        deadline = start + step["timeout_ms"] / 1000
        fail = [Condition(spec) for spec in step["fail"]]
        scan = self._matcher.scan(
            step["source"], step["channel"], Condition(step["match"]), fail, self._flow_fail
        )
        hit = scan.check()  # Lines already there after the reading position count too.
        while hit is None:
            self.host.check_cancel()
            problem = self._source_problem(step["source"], detail)
            if problem is not None:
                return problem
            now = self.host.monotonic()
            late = self._late(now, deadline)
            if late == "step":
                detail["last_lines"] = self._last_lines()
                pattern = clip(step["match"].get("contains", step["match"].get("regex", "")), 64)
                seconds = format_seconds(step["timeout_ms"])
                return _Outcome(
                    "failed", "FLOW_MATCH_TIMEOUT", f"等待超时：{seconds} 秒内没有匹配“{pattern}”的行"
                )
            if late == "total":
                return self._total_timeout(detail)
            hit = self._poll(min(deadline, self._total) - now, scan)
        if hit.kind == "fail":
            return self._failed(hit, detail)
        started_ms, t_ms = self._ms(start), self._ms(hit.time)
        detail["matched"] = {
            "t_ms": t_ms,
            "offset_ms": t_ms - started_ms,
            "channel": hit.line.channel,
            "line": hit.text,
            "groups": hit.groups,
            "partial": hit.partial,
        }
        self._matcher.consume(hit.line)
        return None

    def _observe(self, step: dict, start: float, detail: dict) -> _Outcome | None:
        end = start + step["duration_ms"] / 1000
        fail = [Condition(spec) for spec in step["fail"]]
        scan = self._matcher.scan(step["source"], step["channel"], None, fail, self._flow_fail)
        try:
            hit = scan.check()
            while hit is None:
                self.host.check_cancel()
                problem = self._source_problem(step["source"], detail)
                if problem is not None:
                    return problem
                now = self.host.monotonic()
                late = self._late(now, end)
                if late == "step":
                    break
                if late == "total":
                    return self._total_timeout(detail)
                hit = self._poll(min(end, self._total) - now, scan)
        finally:
            detail["lines"] = scan.lines
        if hit is not None:
            return self._failed(hit, detail)
        self._matcher.to_end(cut=False, source=step["source"], channel=step["channel"])
        return None

    def _send(self, step: dict, start: float, detail: dict) -> _Outcome | None:
        source = step["source"]
        channel = step["channel"] if self._rtt(source) else None
        if "hex" in step:
            data, key, shown = bytes.fromhex(step["hex"]), "hex", step["hex"]
        else:
            encoding = self._encoding(source)
            try:
                data = step["text"].encode(encoding)
            except (LookupError, UnicodeError) as exc:
                raise ToolError(f"文字无法按 {encoding} 编码：{exc}") from exc
            key, shown = "text", escape_text(step["text"])
        shown = clip(shown, MAX_SHOWN)
        self._poll(0)  # Earlier arrivals keep their times.
        try:
            result = self.host.send(source, channel, data)
        except Exception:
            detail[key] = shown
            raise
        result = result if isinstance(result, dict) else {}
        written = result.get("bytes", 0)
        detail["bytes"] = written
        detail[key] = shown
        detail["complete"] = result.get("complete") is True and written == len(data)
        if not detail["complete"]:
            raise ToolError(f"来源 {source} 发送不完整：已确认写出 {written}/{len(data)} 字节")
        return None

    def _delay(self, step: dict, start: float, detail: dict) -> _Outcome | None:
        end = start + step["ms"] / 1000
        while True:
            self.host.check_cancel()
            now = self.host.monotonic()
            late = self._late(now, end)
            if late == "step":
                return None
            if late == "total":
                return self._total_timeout(detail)
            self._poll(min(end, self._total) - now)

    # A fixed table: the flow can only name these step types (docs/flow-api.md#安全边界).
    _HANDLERS = {
        "program": _program,
        "reset": _reset,
        "wait": _wait,
        "observe": _observe,
        "send": _send,
        "delay": _delay,
    }

    # Helpers.

    def _forget_output(self):
        """program and reset: earlier output belongs to the old firmware or the time before the reset."""
        self._poll(0)
        self._matcher.to_end(cut=True)

    def _poll(self, timeout: float, scan=None) -> Hit | None:
        """Feed what arrives within ``timeout``; with ``scan``, check after every chunk and return the first hit."""
        chunks = self.host.poll(min(max(timeout, 0.0), POLL_INTERVAL))
        hit = None
        for chunk in sorted(chunks or (), key=lambda chunk: chunk.time):
            if chunk.source not in self.flow["sources"]:
                continue
            channel = chunk.channel if self._rtt(chunk.source) else None
            self._matcher.feed(chunk.source, channel, chunk.text, chunk.time)
            if scan is not None and hit is None:
                hit = scan.check()
        return hit

    def _late(self, now: float, deadline: float) -> str | None:
        if now + EPSILON >= deadline and deadline <= self._total + EPSILON:
            return "step"
        if now + EPSILON >= self._total:
            return "total"
        return None

    def _source_problem(self, source: str, detail: dict) -> _Outcome | None:
        error = self.host.source_error(source)
        if not error:
            return None
        detail["error"] = {
            "code": "FLOW_SOURCE_UNAVAILABLE",
            "message": str(error),
            "details": {"source": source},
        }
        return _Outcome("error", "FLOW_SOURCE_UNAVAILABLE", f"来源 {source} 不可用：{error}")

    def _failed(self, hit: Hit, detail: dict) -> _Outcome:
        detail["failed_by"] = {
            "condition": hit.condition.spec(),
            "from": hit.origin,
            "index": hit.index,
            "source": hit.line.source,
            "t_ms": self._ms(hit.time),
            "channel": hit.line.channel,
            "line": hit.text,
            "partial": hit.partial,
        }
        return _Outcome("failed", "FLOW_FAIL_MATCHED", f"失败条件满足：{clip(hit.text, MAX_MESSAGE_LINE)}")

    def _total_timeout(self, detail: dict) -> _Outcome:
        detail["last_lines"] = self._last_lines()
        seconds = format_seconds(self.flow["timeout_ms"])
        return _Outcome("failed", "FLOW_TOTAL_TIMEOUT", f"超出流程总时长 {seconds} 秒")

    def _step_failure(self, exc: Exception, detail: dict) -> _Outcome:
        if isinstance(exc, Cancelled):
            return _Outcome("cancelled", "FLOW_CANCELLED", "已取消")
        detail["error"] = _error(exc)
        if self._transport(exc):
            return _Outcome("error", "FLOW_TRANSPORT_ERROR", f"探针连接中断：{_message(exc)}")
        return _Outcome("error", "FLOW_STEP_ERROR", _message(exc))

    def _transport(self, exc: Exception) -> bool:
        try:
            return bool(self.host.is_transport_error(exc))
        except Exception:
            return False

    def _last_lines(self) -> dict:
        """The last lines after each source's reading position (timeouts)."""
        return {
            name: [
                {
                    "t_ms": self._ms(line.time),
                    "channel": line.channel,
                    "text": line.text,
                    "partial": line.partial,
                }
                for line in self._matcher.unread(name, TAIL_LINES)
            ]
            for name in self.flow["sources"]
        }

    def _transcript_line(self, line: Line) -> dict:
        return {
            "t_ms": self._ms(line.time),
            "source": line.source,
            "channel": line.channel,
            "text": line.text,
            "partial": line.partial,
        }

    def _logs(self) -> list:
        logs = []
        for info in self._infos.values():
            files = info.get("record_files") if isinstance(info, dict) else None
            for path in files or []:
                if path not in logs:
                    logs.append(path)
        return logs

    def _config(self, source: str) -> dict:
        info = self._infos.get(source)
        config = info.get("config") if isinstance(info, dict) else None
        return config if isinstance(config, dict) else {}

    def _encoding(self, source: str) -> str:
        encoding = self._config(source).get("encoding")
        return (
            encoding if isinstance(encoding, str) and encoding else self.flow["sources"][source]["encoding"]
        )

    def _rtt(self, source: str) -> bool:
        return self.flow["sources"][source]["kind"] == "rtt"

    def _resolve(self, path: str) -> str:
        return os.path.normpath(os.path.join(self.base_dir, path))

    def _ms(self, moment: float) -> int:
        return round((moment - self._t0) * 1000)

    def _emit(self, entry: dict):
        self.emit({"event": "flow_step", "run_id": self.run_id, **copy.deepcopy(entry)})


def _message(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


def _error(exc: BaseException) -> dict:
    if isinstance(exc, ToolError):
        return {"code": exc.code, "message": _message(exc), "details": dict(exc.details)}
    return {"code": None, "message": _message(exc), "details": {}}
