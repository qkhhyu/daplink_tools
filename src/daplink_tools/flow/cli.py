"""daplink-flow (docs/flow-api.md#命令行-daplink-flow): check or run a flow file without the window.

Like daplink-rtt it uses OperationService in this process: it connects by attaching, runs the flow and
disconnects. Exit codes: 0 passed, 1 failed, 2 invalid flow or arguments, connection failure or error,
130 cancelled with Ctrl+C (the run stops at its next safe point and still writes its report).
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path

from daplink_tools.core.models import ConnectionConfig, OperationContext, ToolError
from daplink_tools.core.probes import PROBE_TYPES
from daplink_tools.flow.report import step_number

EXIT_CODES = {"passed": 0, "failed": 1, "error": 2, "cancelled": 130}
STATUS_TEXT = {
    "running": "开始",
    "passed": "通过",
    "failed": "失败",
    "skipped": "跳过",
    "cancelled": "已取消",
}


def _read_flow(path: str) -> dict:
    try:
        return json.loads(Path(path).read_bytes().decode("utf-8-sig"))
    except OSError as exc:
        raise ToolError(f"无法读取流程文件 {path}：{exc.strerror or exc}") from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise ToolError(f"{path} 不是 JSON 流程文件：{exc}") from exc


def _ports(values: list[str]) -> dict:
    ports = {}
    for value in values:
        name, separator, port = value.partition("=")
        if not separator or not name.strip() or not port.strip():
            raise ToolError(f"--port 须写成 来源名=端口，例如 uart=COM7（收到 {value}）")
        ports[name.strip()] = port.strip()
    return ports


def _print_step(event: dict) -> None:
    status = event.get("status", "")
    text = f"#{step_number(event.get('index'))} {STATUS_TEXT.get(status, status)}  {event.get('label', '')}"
    if "duration_ms" in event:
        text += f"（{event['duration_ms'] / 1000:.1f} s）"
    print(text, flush=True)


def check(path: str) -> int:
    from .schema import step_label, validate

    flow = validate(_read_flow(path))
    print(f"流程有效：{flow['name']}，{len(flow['steps'])} 个步骤")
    for index, step in enumerate(flow["steps"]):
        print(f"#{index + 1} {step_label(step, flow['sources'])}")
    return 0


def run(args) -> int:
    from daplink_tools.core.service import OperationService
    from daplink_tools.paths import default_report_dir
    from daplink_tools.serialport.manager import SerialManager

    from .report import summary_lines
    from .schema import validate

    flow = _read_flow(args.flow)
    if args.no_record and isinstance(flow, dict):
        flow = {**flow, "record": False}  # The report keeps the flow as it ran.
    ports = _ports(args.port)
    sources = validate(flow)["sources"]  # Reject bad input before opening a probe.
    serial_sources = {name: source for name, source in sources.items() if source["kind"] == "serial"}
    bad = sorted(set(ports) - serial_sources.keys())
    if bad:
        raise ToolError(f"ports 中的 {'、'.join(bad)} 不是流程的串口来源")
    if args.demo:
        from daplink_tools.backends.demo import DEMO_PROBES, DemoBackend

        backend = DemoBackend()
        probe = args.probe or DEMO_PROBES[args.probe_type][0]
    else:
        from daplink_tools.backends.pyocd_backend import PyOcdBackend

        backend = PyOcdBackend()
        probe = args.probe

    def emit(event: dict) -> None:
        if event.get("event") == "flow_step" and not args.json:
            _print_step(event)
        elif event.get("event") == "log" and not args.json:
            print(event.get("message", ""), file=sys.stderr, flush=True)

    service = OperationService(backend)
    service.serial = SerialManager(lambda event: None, simulated=getattr(backend, "uart", None))
    cancel = threading.Event()
    context = OperationContext(cancel, emit)

    def interrupted(*_args) -> None:
        if cancel.is_set():
            raise KeyboardInterrupt  # A second Ctrl+C does not wait for the safe point.
        cancel.set()
        print("正在取消：在下一个安全点停止…", file=sys.stderr, flush=True)

    previous = signal.signal(signal.SIGINT, interrupted)
    try:
        config = ConnectionConfig.from_dict(
            {
                "probe_type": args.probe_type,
                "probe_id": probe,
                "target": args.target,
                "frequency": args.frequency,
                "connect_mode": "attach",
            }
        )
        if any(ports.get(name, source["port"]) == "probe" for name, source in serial_sources.items()):
            service.serial.set_probes(backend.discover()["probes"])
        service.dispatch("connect", config.to_dict(), OperationContext())
        request = {
            "flow": flow,
            "base_dir": str(Path(args.flow).resolve().parent),
            "report_dir": args.report_dir or str(default_report_dir()),
        }
        if ports:
            request["ports"] = ports
        report = service.dispatch("flow_run", request, context)
    finally:
        signal.signal(signal.SIGINT, previous)
        try:
            service.shutdown()
            service.serial.shutdown()
        finally:
            backend.disconnect()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(summary_lines(report)[-1])
        if report["files"].get("report"):
            print(f"报告：{report['files']['report']}")
        if (report.get("snapshot") or {}).get("path"):
            print(f"快照：{report['snapshot']['path']}（可在诊断页打开）")
    return EXIT_CODES.get(report.get("result"), 2)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(
        prog="daplink-flow", description="自动验证：校验或运行流程文件（不启动界面）"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    checking = actions.add_parser("check", help="只校验流程并列出步骤")
    checking.add_argument("flow", help="流程文件（JSON）")
    running = actions.add_parser("run", help="连接目标并运行流程")
    running.add_argument("flow", help="流程文件（JSON）；相对路径以它所在的目录为准")
    running.add_argument("--probe", help="探针的完整序列号")
    running.add_argument("--probe-type", choices=PROBE_TYPES, default="cmsisdap")
    running.add_argument("--target", default="nrf54l")
    running.add_argument("--frequency", default=10000000, help="SWD 频率，单位 Hz")
    running.add_argument(
        "--port", action="append", default=[], metavar="来源名=端口", help="替换串口来源的端口，可重复"
    )
    running.add_argument("--report-dir", help="报告目录，默认为工具目录下的 reports")
    running.add_argument("--no-record", action="store_true", help="不把采集和串口的文本日志写到报告目录")
    running.add_argument("--demo", action="store_true", help="使用模拟目标和模拟串口，不访问硬件")
    running.add_argument("--json", action="store_true", help="只在最后输出报告 JSON")
    args = parser.parse_args(argv)
    if args.action == "run" and not args.demo and not args.probe:
        parser.error("真实目标必须用 --probe 指定完整序列号")
    try:
        return check(args.flow) if args.action == "check" else run(args)
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return EXIT_CODES["cancelled"]
    except (ToolError, OSError) as exc:
        code = getattr(exc, "code", None)
        print(f"自动验证错误{f'（{code}）' if code else ''}：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
