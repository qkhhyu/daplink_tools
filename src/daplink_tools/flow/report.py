"""Flow reports (docs/flow-api.md#报告): file names, exclusive writing and the command-line summary."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from daplink_tools.core.errors import ToolError

from .schema import clip, format_seconds

REPORT_FORMAT = "daplink-tools/flow-report"
REPORT_VERSION = 1
SNAPSHOT_SUFFIX = ".snapshot.json"  # As the diagnostics page saves them (core/fault.py), so it lists them.
MAX_SUFFIX = 9999
STATUS_TEXT = {
    "running": "进行中",
    "passed": "通过",
    "failed": "失败",
    "skipped": "跳过",
    "cancelled": "取消",
}
RESULT_TEXT = {"passed": "通过", "failed": "失败", "error": "出错", "cancelled": "已取消"}


def report_name(started_at: datetime, run_id: str) -> str:
    """``flow-YYYYMMDD-HHMMSS-<id8>.json``; ``started_at`` is formatted as given, so pass the local time."""
    return f"flow-{started_at:%Y%m%d-%H%M%S}-{run_id[:8]}.json"


def snapshot_name(name: str) -> str:
    """The failure snapshot that belongs to the report ``name``."""
    return _stem(name) + SNAPSHOT_SUFFIX


def unused_name(directory: str | Path, name: str) -> str:
    """``name``, or name-2, name-3, … when the report or its snapshot file already exists."""
    directory = Path(directory)
    for candidate in _candidates(name):
        if not (directory / candidate).exists() and not (directory / snapshot_name(candidate)).exists():
            return candidate
    raise _taken(directory, name)


def write_report(report: dict, directory: str | Path, name: str) -> Path:
    """Create ``directory/name`` exclusively (or name-2, name-3, … when taken): UTF-8 JSON, indent 2.

    ``report["files"]["report"]``, when the report has it, is set to the path written. Nothing is
    overwritten; a file that cannot be completed is removed again.
    """
    directory = Path(directory)
    for candidate in _candidates(name):
        path = directory / candidate
        files = report.get("files")
        if isinstance(files, dict):
            files["report"] = str(path)
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        try:
            stream = path.open("x", encoding="utf-8", newline="\n")
        except FileExistsError:
            continue
        try:
            with stream:
                stream.write(text)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return path
    raise _taken(directory, name)


def iso_time(moment: datetime) -> str:
    """``2026-12-22T02:15:00.214Z``; a naive time counts as local time."""
    moment = moment if moment.tzinfo is not None else moment.astimezone()
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")  # +00:00: Python 3.10 reads it


def step_number(index) -> str:
    """Steps count from 0 in events and reports; people count from 1 (``#1``, ``第 1 步``)."""
    return str(index + 1) if isinstance(index, int) and not isinstance(index, bool) else str(index)


def summary_lines(report: dict) -> list[str]:
    """One line per step and a result line, for the command line and the window's log."""
    lines = []
    for step in report.get("steps") or []:
        status = step.get("status", "")
        text = f"#{step_number(step.get('index'))} {STATUS_TEXT.get(status, status)}  {step.get('label', '')}"
        if "duration_ms" in step:
            text += f"（{_duration(step['duration_ms'])}）"
        note = _note(step)
        if note:
            text += f"：{note}"
        lines.append(text)
    result = report.get("result", "")
    text = f"结果：{RESULT_TEXT.get(result, result)}"
    reason = report.get("reason")
    if reason:
        where = f"，第 {step_number(reason['step'])} 步" if reason.get("step") is not None else ""
        text += f"（{reason.get('code')}{where}）：{reason.get('message', '')}"
    lines.append(text + f"，用时 {_duration(report.get('duration_ms') or 0)}")
    return lines


def _note(step: dict) -> str:
    detail = step.get("detail") or {}
    status = step.get("status")
    if isinstance(detail.get("error"), dict):
        return str(detail["error"].get("message", ""))
    if isinstance(detail.get("failed_by"), dict):
        return f"失败条件满足：{clip(str(detail['failed_by'].get('line', '')), 120)}"
    if isinstance(detail.get("matched"), dict):
        matched = detail["matched"]
        partial = "（未结束的行）" if matched.get("partial") else ""
        return f"匹配 {clip(str(matched.get('line', '')), 120)}{partial}"
    if status == "failed" and "last_lines" in detail:
        return "超时"
    if status == "passed" and step.get("type") == "observe":
        return f"检查 {detail.get('lines', 0)} 行"
    if status == "passed" and step.get("type") == "program":
        return f"写入 {detail.get('bytes')} 字节" + ("，已校验" if detail.get("verified") else "")
    if status == "passed" and step.get("type") == "send" and detail.get("complete") is False:
        return f"只写出 {detail.get('bytes')} 字节"
    return ""


def _duration(ms: int) -> str:
    return f"{ms} ms" if ms < 1000 else f"{format_seconds(ms)} 秒"


def _stem(name: str) -> str:
    return name[:-5] if name.endswith(".json") else name


def _candidates(name: str):
    yield name
    stem = _stem(name)
    for number in range(2, MAX_SUFFIX + 1):
        yield f"{stem}-{number}.json"


def _taken(directory: Path, name: str) -> ToolError:
    return ToolError(
        f"报告文件名已被占用：{directory / name}", code="FLOW_REPORT_FAILED", details={"path": str(directory)}
    )
