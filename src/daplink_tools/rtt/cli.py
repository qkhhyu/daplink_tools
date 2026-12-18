"""Headless RTT monitor using the same service as the desktop worker."""

from __future__ import annotations

import argparse
import base64
import json
import math
import sys
import time

from daplink_tools.core.models import ConnectionConfig, OperationContext, ToolError, hex_bytes
from daplink_tools.core.probes import DEFAULT_PROBE_TYPE, PROBE_TYPES
from daplink_tools.core.service import OperationService
from daplink_tools.paths import default_record_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RTT 后端监视器（不启动 UI）")
    parser.add_argument("--demo", action="store_true", help="使用模拟固件，不访问硬件")
    parser.add_argument("--list", action="store_true", help="列出探针和驱动状态，不连接目标")
    parser.add_argument(
        "--probe-type", choices=PROBE_TYPES, default=DEFAULT_PROBE_TYPE, help="探针驱动，默认 cmsisdap"
    )
    parser.add_argument("--probe", help="真实探针的完整序列号")
    parser.add_argument("--target", default="nrf54l")
    parser.add_argument("--frequency", default=10000000, help="SWD 频率，单位 Hz")
    parser.add_argument("--address", help="RTT 控制块的确切地址")
    parser.add_argument("--elf", default="", help="从 ELF 查找 _SEGGER_RTT 符号")
    parser.add_argument("--scan-start", help="RAM 搜索起始地址")
    parser.add_argument("--scan-size", help="RAM 搜索长度")
    parser.add_argument("--channel", type=int, action="append", help="接收的上行通道，可重复；默认全部")
    parser.add_argument("--down-channel", type=int, default=0)
    parser.add_argument("--poll-ms", type=int, default=20)
    parser.add_argument("--search-timeout-ms", type=int, default=10000)
    parser.add_argument("--encoding", default="utf-8")
    recording = parser.add_mutually_exclusive_group()
    recording.add_argument("--record-dir", default=None, help="日志记录目录，默认使用工具根目录下的 rtt")
    recording.add_argument("--no-record", action="store_true", help="不写日志文件")
    parser.add_argument("--duration", type=float, default=0, help="监视秒数，0 表示直到 Ctrl+C")
    parser.add_argument("--json", action="store_true", help="输出结构化流事件")
    send = parser.add_mutually_exclusive_group()
    send.add_argument("--send", help="就绪后发送一次文本，自动添加换行")
    send.add_argument("--send-hex", help="就绪后发送一次十六进制字节，不附加换行")
    args = parser.parse_args(argv)
    if args.duration < 0 or not math.isfinite(args.duration):
        parser.error("duration 必须是有限的非负秒数")
    if not args.demo and not args.list and not args.probe:
        parser.error("真实目标必须用 --probe 指定完整序列号；可先执行 --list")
    if args.demo:
        from daplink_tools.backends.demo import DEMO_PROBES, DemoBackend

        backend = DemoBackend()
    else:
        from daplink_tools.backends.pyocd_backend import PyOcdBackend

        backend = PyOcdBackend()

    def emit(event):
        if args.json:
            print(json.dumps(event, ensure_ascii=False), flush=True)
        elif event["event"] == "rtt_data":
            print(event["text"], end="", flush=True)
        elif event["event"] == "rtt_state":
            print(f"[RTT] {event['state']} {event.get('error', '')}".rstrip(), file=sys.stderr)
        elif event["event"] in {"rtt_warning", "rtt_gap"}:
            print(json.dumps(event, ensure_ascii=False), file=sys.stderr)

    service = OperationService(backend, emit)
    context = OperationContext()
    try:
        if args.list:
            print(json.dumps(service.dispatch("discover", {}, context), ensure_ascii=False, indent=2))
            return 0
        config = ConnectionConfig.from_dict(
            {
                "probe_type": args.probe_type,
                "probe_id": (args.probe or DEMO_PROBES[args.probe_type][0]) if args.demo else args.probe,
                "target": args.target,
                "frequency": args.frequency,
                "connect_mode": "attach",
            }
        )
        service.dispatch("connect", config.to_dict(), context)
        service.dispatch(
            "rtt_start",
            {
                "address": args.address,
                "elf": args.elf,
                "scan_start": args.scan_start,
                "scan_size": args.scan_size,
                "up_channels": args.channel,
                "poll_interval_ms": args.poll_ms,
                "search_timeout_ms": args.search_timeout_ms,
                "encoding": args.encoding,
                "record_dir": ""
                if args.no_record
                else args.record_dir
                if args.record_dir is not None
                else str(default_record_dir()),
            },
            context,
        )
        pending = (
            (args.send + "\n").encode(args.encoding)
            if args.send is not None
            else hex_bytes(args.send_hex)
            if args.send_hex is not None
            else b""
        )
        if len(pending) > 65536:
            raise ToolError("发送数据不能超过 65536 字节")
        started = time.monotonic()
        while not args.duration or time.monotonic() - started < args.duration:
            service.rtt.poll()
            if service.rtt.state == "error":
                return 1
            if pending and service.rtt.state == "running":
                result = service.dispatch(
                    "rtt_send",
                    {"channel": args.down_channel, "data_b64": base64.b64encode(pending).decode("ascii")},
                    context,
                )
                pending = base64.b64decode(result["remaining_b64"])
            wait = service.rtt.wait_timeout()
            time.sleep(min(0.05, max(0.001, wait if wait is not None else 0.05)))
        if pending:
            print("RTT 监视已结束，发送数据尚未全部写入下行通道", file=sys.stderr)
            return 1
        return 0
    except KeyboardInterrupt:
        return 0
    except (ToolError, OSError, UnicodeError) as exc:
        code = getattr(exc, "code", None)
        print(f"RTT 错误{f'（{code}）' if code else ''}：{exc}", file=sys.stderr)
        return 1
    finally:
        try:
            service.rtt.shutdown()
        finally:
            backend.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
