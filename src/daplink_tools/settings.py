"""Versioned, explicit JSON profiles. Never evaluate pyOCD scripts or YAML from profiles."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Callable

from .core.models import ToolError


def save_profile(path: str, data: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps({"version": 1, **data}, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)


def load_profile(path: str) -> dict:
    target = Path(path)
    if target.stat().st_size > 256 * 1024:
        raise ToolError("配置文件不能超过 256 KiB")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ToolError("不支持的配置格式或版本")
    return data


# --- the files a profile names ----------------------------------------------------------------------


def _convert(section, key: str, convert: Callable[[str], str]) -> None:
    if isinstance(section, dict) and isinstance(section.get(key), str) and section[key].strip():
        section[key] = convert(section[key])


def flow_paths(flow: dict, convert: Callable[[str], str]) -> dict:
    """A copy of a flow (docs/flow-api.md) with each file it names passed through ``convert``: the images
    of program steps and the ELF of RTT sources."""
    result = copy.deepcopy(flow)
    steps = result.get("steps")
    for step in steps if isinstance(steps, list) else []:
        if isinstance(step, dict) and step.get("type") == "program" and isinstance(step.get("files"), list):
            for item in step["files"]:
                _convert(item, "path", convert)
    sources = result.get("sources")
    for source in sources.values() if isinstance(sources, dict) else []:
        if isinstance(source, dict) and source.get("kind") == "rtt":
            _convert(source, "elf", convert)
    return result


def profile_paths(data: dict, convert: Callable[[str], str]) -> dict:
    """A copy of a profile with each file it names passed through ``convert``: the CMSIS-Pack, the
    firmware images, the ELF of the RTT, variable and diagnostics pages, a SVD file and the files of
    flows. Saving relative paths and reading them back (paths.relative_path / absolute_path) lets a
    project folder move to another place or computer.

    Output folders are not files of the project: the pages keep those relative to the tool folder
    (paths.saved_dir).
    """
    result = copy.deepcopy(data)

    def section(name: str):
        value = result.get(name)
        return value if isinstance(value, dict) else None

    _convert(section("connection"), "pack", convert)
    program = section("program")
    _convert(program, "path", convert)
    extra = program.get("extra_images") if program else None
    for item in extra if isinstance(extra, list) else []:
        _convert(item, "path", convert)
    _convert(section("rtt"), "elf", convert)
    _convert(section("watch"), "elf", convert)
    diagnostics = section("diagnostics")
    _convert(diagnostics, "elf", convert)
    svd = diagnostics.get("svd") if diagnostics else None
    if isinstance(svd, dict) and svd.get("source") == "file":
        _convert(svd, "path", convert)
    flows = result.get("flows")
    if isinstance(flows, list):
        result["flows"] = [flow_paths(flow, convert) if isinstance(flow, dict) else flow for flow in flows]
    return result


def local_paths(ui: dict, convert: Callable[[str], str]) -> dict:
    """A copy of the local settings' ``ui`` section with each file it names passed through ``convert``:
    the recent firmware, the files of the compare page and the OpenOCD program. OpenOCD's configuration
    files stay as they are, as a relative one is read from OpenOCD's script folder."""
    result = copy.deepcopy(ui)
    recent = result.get("recent")
    if isinstance(recent, list):
        result["recent"] = [
            convert(item) if isinstance(item, str) and item.strip() else item for item in recent
        ]
    compare = result.get("compare")
    for side in ("left", "right"):
        panel = compare.get(side) if isinstance(compare, dict) else None
        _convert(panel, "file", convert)
        _convert(panel, "backup", convert)
    _convert(result.get("openocd"), "executable", convert)
    return result
