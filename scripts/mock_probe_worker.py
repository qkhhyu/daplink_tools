"""Offline JSON-lines fixture for parallel probe UI development. Never imports hardware drivers."""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "examples" / "probe-api-v2.json"


class FixtureError(Exception):
    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code, self.details = code, details


def identity(probe: dict) -> tuple[str, str, str]:
    return (
        probe.get("backend", "pyocd"),
        probe.get("probe_type", "cmsisdap"),
        probe.get("serial_number", probe["id"]),
    )


def load_fixtures(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("scenarios"), dict):
        raise ValueError("unsupported fixture format")
    for name, scenario in data["scenarios"].items():
        discovery = scenario["discovery"]
        if not isinstance(discovery["probes"], list) or not isinstance(discovery["targets"], list):
            raise ValueError(f"invalid discovery: {name}")
        keys = set()
        for probe in discovery["probes"]:
            if not isinstance(probe["id"], str) or probe["id"] in keys:
                raise ValueError(f"non-unique probe key: {name}")
            keys.add(probe["id"])
            if discovery.get("probe_schema") == 2:
                for field in ("backend", "probe_type", "serial_number", "connectable", "simulated"):
                    if field not in probe:
                        raise ValueError(f"missing probe field {field}: {name}")
                if probe["backend"] != "pyocd" or probe["simulated"] is not True:
                    raise ValueError("fixture probes must be explicitly simulated")
        for driver in discovery.get("drivers", []):
            if driver["state"] not in {"available", "missing_dependency", "load_failed", "unsupported"}:
                raise ValueError(f"invalid driver state: {name}")
    return data


class ProbeFixture:
    def __init__(self, data: dict, name: str):
        self.data, self.scenario = data, data["scenarios"][name]
        self.discovery = self.scenario["discovery"]
        self.device: dict | None = None

    def dispatch(self, command: str, params: dict) -> dict:
        if command == "discover":
            return copy.deepcopy(self.discovery)
        if command == "disconnect":
            self.device = None
            return {"connected": False}
        if command == "info":
            if self.device is None:
                raise FixtureError("MOCK_NOT_CONNECTED", "模拟目标尚未连接")
            return copy.deepcopy(self.device)
        if command != "connect":
            raise FixtureError("MOCK_UNSUPPORTED_COMMAND", f"离线接口夹具不执行此操作：{command}")
        if self.device is not None:
            raise FixtureError("MOCK_ALREADY_CONNECTED", "请先断开当前模拟目标")
        backend = params.get("backend", "pyocd")
        kind = params.get("probe_type", "cmsisdap")
        serial = params.get("probe_id", "")
        details = {"backend": backend, "probe_type": kind, "probe_id": serial}
        if backend != "pyocd":
            raise FixtureError("BACKEND_UNSUPPORTED", "本期仅支持 pyocd 后端", **details)
        if kind not in {"cmsisdap", "jlink"} or ("probe_schema" not in self.discovery and kind != "cmsisdap"):
            raise FixtureError("PROBE_TYPE_UNSUPPORTED", "该场景不支持所选探针类型", **details)
        for driver in self.discovery.get("drivers", []):
            if driver["probe_type"] == kind and driver["state"] != "available":
                raise FixtureError(
                    "PROBE_DRIVER_UNAVAILABLE", driver["message"], driver_state=driver["state"], **details
                )
        matches = [probe for probe in self.discovery["probes"] if identity(probe) == (backend, kind, serial)]
        if not matches:
            raise FixtureError("PROBE_NOT_FOUND", "未找到指定类型和完整序列号的探针", **details)
        if len(matches) != 1 or matches[0].get("instance_count", 1) > 1:
            raise FixtureError("PROBE_ID_AMBIGUOUS", "同一驱动存在重复序列号，无法唯一选择", **details)
        probe = matches[0]
        if not probe.get("connectable", True):
            raise FixtureError(
                probe.get("unavailable_code") or "PROBE_BUSY",
                probe.get("message") or "探针不可连接",
                **details,
            )
        for failure in self.scenario.get("connect_errors", []):
            if (failure["backend"], failure["probe_type"], failure["probe_id"]) == (backend, kind, serial):
                raise FixtureError(failure["code"], failure["message"], **details)
        target = params.get("target", "nrf54l")
        frequency = params.get("frequency", 1_000_000)
        if (
            not isinstance(target, str)
            or not target
            or type(frequency) is not int
            or not 1000 <= frequency <= 50_000_000
        ):
            raise FixtureError("MOCK_INVALID_CONFIG", "模拟连接需要目标名称及有效整数时钟", **details)
        info = copy.deepcopy(self.data["connected_info"])
        info.update(
            {
                "probe": probe["description"],
                "probe_id": serial,
                "probe_type": kind,
                "probe_key": probe["id"],
                "frequency": frequency,
                "connect_mode": params.get("connect_mode", "attach"),
                "reset_type": params.get("reset_type", "default"),
            }
        )
        if target != "nrf54l":
            info["target"] = target
        if "probe_schema" not in self.discovery:
            for field in (
                "backend_id",
                "probe_type",
                "probe_key",
                "actual_frequency",
                "transport_capabilities",
            ):
                info.pop(field, None)
        self.device = info
        return copy.deepcopy(info)


def emit(event: dict):
    print(json.dumps(event, ensure_ascii=False), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="多探针接口离线模拟 worker，不访问硬件")
    parser.add_argument("--fixtures", type=Path, default=FIXTURES)
    parser.add_argument("--scenario", default="mixed")
    parser.add_argument("--list-scenarios", action="store_true")
    args = parser.parse_args(argv)
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    try:
        data = load_fixtures(args.fixtures)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    if args.list_scenarios:
        for name, scenario in data["scenarios"].items():
            print(f"{name}: {scenario['description']}")
        return 0
    if args.scenario not in data["scenarios"]:
        parser.error(f"unknown scenario: {args.scenario}")
    fixture = ProbeFixture(data, args.scenario)
    emit({"event": "ready", "protocol": 1, "demo": True, "fixture": args.scenario})
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get("command"), str):
                raise ValueError("request must contain a command")
            command = request["command"]
            if command == "shutdown":
                break
            if command == "cancel":
                continue
            if not isinstance(request.get("id"), str) or not isinstance(request.get("params", {}), dict):
                raise ValueError("request needs a string id and object params")
        except (ValueError, TypeError) as exc:
            emit({"event": "log", "level": "ERROR", "message": f"模拟请求无效：{exc}"})
            continue
        common = {"id": request["id"], "command": command, "elapsed": 0.0}
        try:
            result = fixture.dispatch(command, request.get("params", {}))
            emit({"event": "result", **common, "result": result, "connected": fixture.device is not None})
        except FixtureError as exc:
            event = {
                "event": "error",
                **common,
                "message": str(exc),
                "type": "ToolError",
                "cancelled": False,
                "connected": fixture.device is not None,
            }
            if fixture.discovery.get("probe_schema") == 2:
                event.update(code=exc.code, details=exc.details)
            emit(event)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
