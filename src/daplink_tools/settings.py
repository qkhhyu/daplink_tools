"""Versioned, explicit JSON profiles. Never evaluate pyOCD scripts or YAML from profiles."""

from __future__ import annotations

import json
from pathlib import Path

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
