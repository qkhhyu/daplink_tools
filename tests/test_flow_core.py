"""Flow core without hardware (docs/flow-api.md#测试与验收): validation, line matching and report files."""

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from daplink_tools.core.errors import ToolError
from daplink_tools.flow.matcher import Condition, Matcher
from daplink_tools.flow.report import (
    iso_time,
    report_name,
    snapshot_name,
    summary_lines,
    unused_name,
    write_report,
)
from daplink_tools.flow.schema import (
    FORMAT,
    VERSION,
    canonical_json,
    escape_text,
    flow_sha256,
    step_label,
    validate,
)
from daplink_tools.rtt.textlog import MAX_LINE

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = json.loads((ROOT / "examples" / "flow-api.json").read_text(encoding="utf-8"))
FLOWS = EXAMPLE["flows"]
PASSED = EXAMPLE["flow_run"]["report_passed"]
FAILED = EXAMPLE["flow_run"]["report_failed"]


def patched(flow: dict, patch: dict) -> dict:
    """An example ``flow_patch``: each key is a path such as ``steps[1].match`` whose value is replaced or added."""
    flow = copy.deepcopy(flow)
    for path, value in patch.items():
        parts = [
            int(part) if part.isdigit() else part
            for part in path.replace("]", "").replace("[", ".").split(".")
        ]
        target = flow
        for part in parts[:-1]:
            target = target[part]
        target[parts[-1]] = value
    return flow


def flow_error(flow) -> ToolError:
    with pytest.raises(ToolError) as caught:
        validate(flow)
    assert caught.value.code == "FLOW_INVALID"
    return caught.value


# Validation.


@pytest.mark.parametrize("name", sorted(FLOWS))
def test_example_flows_are_valid_and_normalize_once(name):
    original = copy.deepcopy(FLOWS[name])
    normalized = validate(FLOWS[name])
    assert FLOWS[name] == original
    assert validate(normalized) == normalized
    assert (normalized["format"], normalized["version"]) == (FORMAT, VERSION)


def test_defaults_are_filled():
    flow = validate(FLOWS["boot_check"])
    assert (flow["description"], flow["record"], flow["timeout_ms"]) == ("", True, 60000)
    assert flow["on_failure"] == {"snapshot": True, "keep_halted": False}
    assert flow["sources"]["rtt"] == {
        "kind": "rtt",
        "address": None,
        "elf": "",
        "scan_start": None,
        "scan_size": None,
        "up_channels": None,
        "search_timeout_ms": 10000,
        "poll_interval_ms": 20,
        "encoding": "utf-8",
    }
    assert flow["sources"]["uart"] == {
        "kind": "serial",
        "port": "probe",
        "baudrate": 115200,
        "bytesize": 8,
        "parity": "none",
        "stopbits": 1,
        "flow_control": "none",
        "dtr": True,
        "rts": True,
        "encoding": "utf-8",
        "newline": "lf",
    }
    program, wait_rtt, wait_uart, send_uart, _, send_rtt, _, observe = flow["steps"]
    assert program == {
        "type": "program",
        "files": [{"path": "examples/sample-firmware/sample.elf"}],
        "preserve": True,
        "reset_before": True,
        "run_after": True,
    }
    assert wait_rtt["match"] == {"contains": "RTT ready", "ignore_case": False}
    assert (wait_rtt["channel"], wait_rtt["fail"], wait_uart["channel"]) == (0, [], None)
    assert send_uart == {"type": "send", "source": "uart", "channel": None, "text": "selftest\r\n"}
    assert send_rtt["channel"] == 0
    assert observe == {
        "type": "observe",
        "source": "rtt",
        "channel": None,
        "duration_ms": 1500,
        "fail": [{"contains": "[ERR]", "ignore_case": False}],
    }
    other = validate(FLOWS["match_timeout"])
    assert (other["timeout_ms"], other["fail"], other["steps"][0]) == (
        600000,
        [],
        {"type": "reset", "halt": False},
    )
    assert other["on_failure"] == {"snapshot": False, "keep_halted": False}


@pytest.mark.parametrize("case", EXAMPLE["invalid"], ids=[case["path"] for case in EXAMPLE["invalid"]])
def test_example_invalid_flows(case):
    error = flow_error(patched(FLOWS["boot_check"], case["flow_patch"]))
    assert error.details == {"path": case["path"], "message": case["message"]}
    assert str(error) == f"流程无效：{case['path']}：{case['message']}"


def test_invalid_flow_error_matches_example_event():
    event = EXAMPLE["errors"][0]
    error = flow_error(patched(FLOWS["boot_check"], {"steps[2].source": "console"}))
    assert (error.code, str(error), error.details) == (event["code"], event["message"], event["details"])


MORE_INVALID = [
    ({"format": "daplink-tools/other"}, "format", "不是流程文件：format 应为 daplink-tools/flow"),
    ({"version": True}, "version", "不支持的流程版本 true"),
    ({"extra": 1}, "extra", "未知字段 extra"),
    ({"name": ""}, "name", "name 需要 1 到 64 个字符"),
    ({"description": 5}, "description", "description 必须是字符串"),
    ({"steps": []}, "steps", "steps 需要 1 到 64 个步骤"),
    ({"timeout_ms": 999}, "timeout_ms", "timeout_ms 必须在 1000 到 86400000 之间"),
    ({"timeout_ms": "1e4"}, "timeout_ms", "timeout_ms 格式无效，请使用十进制或 0x 开头的十六进制"),
    ({"timeout_ms": 1500.0}, "timeout_ms", "timeout_ms 必须是整数"),
    ({"record": 1}, "record", "record 必须是 true 或 false"),
    ({"on_failure": {"snapshot": True, "halt": True}}, "on_failure.halt", "未知字段 halt"),
    ({"fail": [{"contains": ""}]}, "fail[0].contains", "contains 需要 1 到 256 个字符"),
    ({"fail": [{}]}, "fail[0]", "条件需要 contains 或 regex"),
    ({"fail": ["HardFault"]}, "fail[0]", '条件必须是对象，例如 {"contains": "ready"}'),
    (
        {"fail": [{"regex": "x", "ignore_case": "yes"}]},
        "fail[0].ignore_case",
        "ignore_case 必须是 true 或 false",
    ),
    ({"fail": [{"contains": "x"}] * 17}, "fail", "fail 最多 16 个条件"),
    (
        {"sources.Uart": {"kind": "serial", "port": "COM1"}},
        "sources.Uart",
        "来源名 Uart 无效：以小写字母开头，只含小写字母、数字和下划线，最多 16 个字符",
    ),
    ({"sources.log": {"kind": "rtt"}}, "sources.log", "最多一个 RTT 来源"),
    ({"sources.uart.kind": "usb"}, "sources.uart.kind", "未知来源类型 usb，应为 rtt 或 serial"),
    ({"sources.uart.elf": "a.elf"}, "sources.uart.elf", "未知字段 elf"),
    ({"sources.uart.port": ""}, "sources.uart.port", "port 需要 1 到 256 个字符"),
    ({"sources.uart.baudrate": 10}, "sources.uart.baudrate", "baudrate 必须在 50 到 12000000 之间"),
    ({"sources.uart.stopbits": 3}, "sources.uart.stopbits", "stopbits 必须是 1、1.5 或 2"),
    ({"sources.uart.newline": "crlf"}, "sources.uart.newline", "newline 必须是 lf、any 之一"),
    ({"sources.uart.dtr": "on"}, "sources.uart.dtr", "dtr 必须是 true 或 false"),
    (
        {"sources.uart.encoding": "no-such-codec"},
        "sources.uart.encoding",
        "请选择有效的文本编码，例如 utf-8、gb18030 或 latin-1",
    ),
    (
        {"sources.rtt.scan_start": "0x20000000"},
        "sources.rtt.scan_size",
        "scan_start 与 scan_size 必须同时提供",
    ),
    ({"sources.rtt.address": "0x100000000"}, "sources.rtt.address", "address 必须在 0 到 0xFFFFFFFF 之间"),
    ({"sources.rtt.up_channels": []}, "sources.rtt.up_channels", "up_channels 需要 1 到 16 个通道"),
    ({"sources.rtt.up_channels": [1]}, "steps[1].channel", "通道 0 不在来源 rtt 的 up_channels 中"),
    (
        {"sources.rtt.poll_interval_ms": 1},
        "sources.rtt.poll_interval_ms",
        "poll_interval_ms 必须在 5 到 1000 之间",
    ),
    ({"steps[0].files": []}, "steps[0].files", "files 需要 1 到 16 个镜像"),
    ({"steps[0].files[0].path": ""}, "steps[0].files[0].path", "path 需要 1 到 4096 个字符"),
    (
        {"steps[0].files[0].base_address": -1},
        "steps[0].files[0].base_address",
        "base_address 必须在 0 到 0xFFFFFFFF 之间",
    ),
    ({"steps[0].run_after": "yes"}, "steps[0].run_after", "run_after 必须是 true 或 false"),
    (
        {"steps[0].type": "shell"},
        "steps[0].type",
        "未知步骤类型 shell，应为 program、reset、wait、observe、send、delay 之一",
    ),
    ({"steps[1].channel": True}, "steps[1].channel", "channel 必须是整数"),
    ({"steps[1].channel": 16}, "steps[1].channel", "channel 必须在 0 到 15 之间"),
    ({"steps[2].channel": 0}, "steps[2].channel", "channel 只能用于 RTT 来源"),
    ({"steps[1].timeout_ms": 0}, "steps[1].timeout_ms", "timeout_ms 必须在 1 到 3600000 之间"),
    ({"steps[1].label": "x" * 65}, "steps[1].label", "label 最多 64 个字符"),
    ({"steps[1].source": 1}, "steps[1].source", "source 必须是字符串"),
    ({"steps[3].hex": "01"}, "steps[3]", "send 只能有 text 或 hex 其中一个"),
    ({"steps[3]": {"type": "send", "source": "uart"}}, "steps[3]", "send 需要 text 或 hex"),
    (
        {"steps[3]": {"type": "send", "source": "uart", "hex": "0102"}},
        "steps[3].hex",
        "hex 必须是空格分隔的两位十六进制字节，例如 01 02 A0 FF",
    ),
    (
        {"steps[3]": {"type": "send", "source": "uart", "hex": "00 " * 4097}},
        "steps[3].hex",
        "hex 最多 4096 个字节",
    ),
    ({"steps[3].text": ""}, "steps[3].text", "text 需要 1 到 4096 个字符"),
    ({"steps[3]": {"type": "delay"}}, "steps[3].ms", "缺少字段 ms"),
    ({"steps[3]": {"type": "delay", "ms": 600001}}, "steps[3].ms", "ms 必须在 0 到 600000 之间"),
    ({"steps[3]": {"source": "uart"}}, "steps[3].type", "缺少字段 type"),
    ({"steps[3]": "send"}, "steps[3]", "步骤必须是对象"),
    (
        {"steps[4].fail": [{"regex": "x", "contains": "y"}]},
        "steps[4].fail[0]",
        "条件只能有 contains 或 regex 其中一个",
    ),
    ({"steps[7].duration_ms": 0}, "steps[7].duration_ms", "duration_ms 必须在 1 到 3600000 之间"),
    ({"steps[7].match": {"contains": "x"}}, "steps[7].match", "未知字段 match"),
]


@pytest.mark.parametrize("patch, path, message", MORE_INVALID, ids=[case[1] for case in MORE_INVALID])
def test_more_invalid_flows(patch, path, message):
    error = flow_error(patched(FLOWS["boot_check"], patch))
    assert error.details == {"path": path, "message": message}


def test_flow_must_be_an_object():
    error = flow_error(["steps"])
    assert (str(error), error.details) == (
        "流程无效：流程必须是 JSON 对象",
        {"path": "", "message": "流程必须是 JSON 对象"},
    )
    assert flow_error({"version": 1}).details["path"] == "format"


def test_accepted_variants_are_normalized():
    flow = patched(
        FLOWS["boot_check"],
        {
            "steps[1].timeout_ms": "0x10",
            "sources.rtt.address": "0x20000000",
            "sources.rtt.up_channels": [0, "1", 0],
            "sources.rtt.encoding": "GBK",
            "sources.uart.stopbits": 1.5,
            "steps[7].fail": [],
            "steps[3]": {"type": "send", "source": "uart", "hex": " 0d  0A ", "label": ""},
            "steps[2].channel": None,
            "steps[0].files[0].base_address": None,
        },
    )
    normalized = validate(flow)
    assert normalized["steps"][1]["timeout_ms"] == 16
    assert normalized["sources"]["rtt"]["address"] == 0x20000000
    assert normalized["sources"]["rtt"]["up_channels"] == [0, 1]
    assert normalized["sources"]["rtt"]["encoding"] == "gbk"
    assert normalized["sources"]["uart"]["stopbits"] == 1.5
    assert normalized["steps"][3] == {
        "type": "send",
        "label": "",
        "source": "uart",
        "channel": None,
        "hex": "0D 0A",
    }
    assert normalized["steps"][7]["fail"] == []  # The flow-level fail condition is enough for observe.
    assert normalized["steps"][0]["files"] == [{"path": "examples/sample-firmware/sample.elf"}]
    assert validate(normalized) == normalized
    assert step_label(normalized["steps"][3], normalized["sources"]) == "发送到 uart：十六进制 0D 0A"


def test_flow_sha256_matches_example_reports():
    for report in (PASSED, FAILED):
        assert flow_sha256(report["flow"]["definition"]) == report["flow"]["sha256"]
    assert canonical_json({"b": 1, "a": "启动"}) == '{"a":"启动","b":1}'.encode("utf-8")


def test_generated_labels_match_example():
    for report in (PASSED, FAILED):
        definition = report["flow"]["definition"]
        sources = validate(definition)["sources"]
        for step, entry in zip(definition["steps"], report["steps"]):
            assert step_label(step, sources) == entry["label"]
            assert step_label(step) == entry["label"]
    for event in EXAMPLE["flow_run"]["events"]:
        if event["event"] == "flow_step":
            assert step_label(FLOWS["boot_check"]["steps"][event["index"]]) == event["label"]


def test_labels_of_other_steps():
    sources = {"rtt": {"kind": "rtt"}, "con": {"kind": "serial"}}
    assert (
        step_label({"type": "wait", "source": "rtt", "channel": None, "match": {"regex": "a"}}, sources)
        == "等待 RTT：a"
    )
    assert (
        step_label({"type": "observe", "source": "con", "channel": None, "duration_ms": 3000}, sources)
        == "观察 con 3 秒"
    )
    assert (
        step_label({"type": "observe", "source": "rtt", "channel": 1, "duration_ms": 250}, sources)
        == "观察 RTT 1 0.25 秒"
    )
    assert (
        step_label({"type": "send", "source": "con", "hex": "01 02"}, sources) == "发送到 con：十六进制 01 02"
    )
    assert step_label({"type": "delay", "ms": 250}) == "延时 0.25 秒"
    assert step_label({"type": "reset", "halt": True}) == "复位并暂停"
    assert step_label({"type": "reset"}) == "复位"
    assert (
        step_label({"type": "program", "files": [{"path": "a\\b.hex"}, {"path": "c.bin"}]})
        == "烧录 b.hex 等 2 个文件"
    )
    assert step_label({"type": "wait", "label": "自定义"}) == "自定义"
    long = step_label({"type": "wait", "source": "con", "match": {"contains": "x" * 200}}, sources)
    assert len(long) == 64 and long.endswith("…")
    assert escape_text("a\\b\x1b\t中\x85") == "a\\\\b\\x1b\\t中\\x85"


# Line assembly.


def texts(matcher: Matcher) -> list[str]:
    return [line.text for line in matcher.lines()]


def test_lines_end_at_lf_and_join_across_chunks():
    matcher = Matcher()
    matcher.feed("rtt", 0, "hel", 1.0)
    matcher.feed("rtt", 1, "other channel\n", 1.05)
    matcher.feed("rtt", 0, "lo\r\nwor", 1.1)
    matcher.feed("rtt", 0, "ld\n\nlast", 1.2)
    assert texts(matcher) == ["other channel", "hello", "world", ""]
    assert [line.time for line in matcher.lines()] == [1.05, 1.1, 1.2, 1.2]  # When the line ended.
    matcher.finish()
    assert [(line.text, line.partial) for line in matcher.lines()][-1] == ("last", True)


def test_newline_any_ends_lines_at_cr_lf_and_crlf_once():
    matcher = Matcher({"uart": "any"})
    for text in ("a\rb\r\nc\n", "d\r", "\ne\r", "\r\n", "f\r", "\n", "\n"):
        matcher.feed("uart", None, text, 1.0)
    assert texts(matcher) == ["a", "b", "c", "d", "e", "", "f", ""]
    plain = Matcher()  # lf, as RTT: CR is dropped.
    plain.feed("uart", None, "a\rb\n", 1.0)
    assert texts(plain) == ["ab"]


def test_ansi_sequences_and_control_characters_are_removed():
    matcher = Matcher()
    matcher.feed("rtt", 0, "\x1b[31mred\x1b[0m \x1b[1", 1.0)
    matcher.feed("rtt", 0, ";32mgreen\x07\tend\x1b]0;title\x07\n", 1.1)
    assert texts(matcher) == ["red green\tend"]


def test_long_lines_are_split_like_the_log_files():
    matcher = Matcher()
    matcher.feed("rtt", 0, "x" * MAX_LINE + "\n", 1.0)
    matcher.feed("rtt", 0, "y" * (MAX_LINE + 1) + "\n", 1.1)
    assert [(len(line.text), line.partial) for line in matcher.lines()] == [
        (MAX_LINE, False),
        (MAX_LINE, False),
        (1, False),
    ]


# Conditions, reading positions and the order of checks.


def test_conditions():
    assert Condition({"regex": "".join(f"({digit})" for digit in range(10))}).search("0123456789") == list(
        "012345678"
    )
    assert Condition({"regex": "(x)?y"}).search("y") == [None]
    assert Condition({"contains": "Ready", "ignore_case": True}).search("RTT READY") == []
    assert Condition({"contains": "Ready"}).search("RTT READY") is None
    assert Condition({"regex": "ready$", "ignore_case": True}).search("RTT READY") == []
    assert Condition({"regex": "a", "ignore_case": False}).spec() == {"regex": "a"}
    assert Condition({"contains": "a", "ignore_case": True}).spec() == {"contains": "a", "ignore_case": True}


def test_unfinished_line_is_checked_again_as_it_grows():
    matcher = Matcher()
    scan = matcher.scan("uart", None, Condition({"contains": "login:"}))
    matcher.feed("uart", None, "log", 1.0)
    assert scan.check() is None
    matcher.feed("uart", None, "in: ", 1.2)
    hit = scan.check()
    assert (hit.kind, hit.text, hit.partial, hit.time) == ("match", "login: ", True, 1.2)
    assert scan.check() is None  # The same text is not checked twice.


def test_program_and_reset_forget_earlier_output():
    matcher = Matcher()
    matcher.feed("rtt", 0, "RTT ready\nold prom", 1.0)
    matcher.to_end(cut=True)
    matcher.feed("rtt", 0, "pt\nnew\n", 2.0)
    assert matcher.scan("rtt", 0, Condition({"contains": "RTT ready"})).check() is None
    assert matcher.scan("rtt", 0, Condition({"contains": "prompt"})).check() is None
    assert matcher.scan("rtt", 0, Condition({"regex": "^pt$"})).check().line.index == 2
    assert [(line.text, line.partial) for line in matcher.lines()] == [
        ("RTT ready", False),
        ("old prom", True),
        ("pt", False),
        ("new", False),
    ]


def test_a_passed_wait_moves_past_the_matched_line():
    matcher = Matcher()
    matcher.feed("rtt", 0, "ready\nready\n", 1.0)
    first = matcher.scan("rtt", 0, Condition({"contains": "ready"})).check()
    matcher.consume(first.line)
    second = matcher.scan("rtt", 0, Condition({"contains": "ready"})).check()
    matcher.consume(second.line)
    assert (first.line.index, second.line.index) == (0, 1)
    assert matcher.scan("rtt", 0, Condition({"contains": "ready"})).check() is None


def test_observe_end_keeps_an_unfinished_line_readable():
    matcher = Matcher()
    matcher.feed("uart", None, "done\nuart> ", 1.0)
    observe = matcher.scan("uart", None, None, [Condition({"contains": "ERR"})])
    assert observe.check() is None and observe.lines == 2
    matcher.to_end(cut=False, source="uart")
    assert matcher.scan("uart", None, Condition({"contains": "done"})).check() is None
    hit = matcher.scan("uart", None, Condition({"regex": "^uart> $"})).check()
    assert (hit.text, hit.partial) == ("uart> ", True)


def test_fail_wins_when_one_line_matches_both():
    matcher = Matcher()
    matcher.feed("uart", None, "selftest: 2 passed, 1 failed\n", 1.0)
    fail = [Condition({"regex": r"[1-9]\d* failed"})]
    hit = matcher.scan("uart", None, Condition({"regex": r"selftest: (\d+) passed"}), fail).check()
    assert (hit.kind, hit.origin, hit.index, hit.condition.spec()) == (
        "fail",
        "step",
        0,
        {"regex": r"[1-9]\d* failed"},
    )


def test_step_fail_conditions_see_their_source_and_flow_ones_see_all():
    matcher = Matcher()
    matcher.feed("rtt", 0, "[ERR] radio\n", 1.0)
    scan = matcher.scan(
        "uart",
        None,
        Condition({"contains": "ok"}),
        [Condition({"contains": "[ERR]"})],
        [Condition({"contains": "HardFault"})],
    )
    assert scan.check() is None
    matcher.feed("rtt", 0, "HardFault\n", 1.1)
    hit = scan.check()
    assert (hit.kind, hit.origin, hit.line.source, hit.line.channel) == ("fail", "flow", "rtt", 0)


def test_rtt_channel_none_reads_every_up_channel():
    matcher = Matcher()
    matcher.feed("rtt", 1, "boot\n", 1.0)
    assert matcher.scan("rtt", 0, Condition({"contains": "boot"})).check() is None
    assert matcher.scan("rtt", None, Condition({"contains": "boot"})).check().line.channel == 1


class Counting(Condition):
    def __init__(self, spec):
        super().__init__(spec)
        self.seen = []

    def search(self, line):
        self.seen.append(line)
        return super().search(line)


def test_flow_fail_conditions_check_each_line_once():
    matcher = Matcher()
    flow = Counting({"contains": "HardFault"})
    matcher.feed("uart", None, "one\ntw", 1.0)
    first = matcher.scan("rtt", 0, Condition({"contains": "x"}), [], [flow])
    assert first.check() is None and first.check() is None
    matcher.feed("uart", None, "o\n", 1.1)
    second = matcher.scan("rtt", 0, Condition({"contains": "x"}), [], [flow])
    assert second.check() is None and second.check() is None
    assert flow.seen == ["one", "tw", "two"]


def test_a_new_step_checks_unread_lines_with_its_own_fail_conditions():
    matcher = Matcher()
    flow = [Condition({"contains": "HardFault"})]
    matcher.feed("uart", None, "selftest: 1 failed\n", 1.0)
    assert matcher.scan("rtt", 0, Condition({"contains": "ready"}), [], flow).check() is None
    step = [Condition({"contains": "failed"})]
    hit = matcher.scan("uart", None, Condition({"contains": "selftest"}), step, flow).check()
    assert (hit.kind, hit.origin) == ("fail", "step")


def test_lines_are_checked_in_arrival_order():
    flow = [Condition({"contains": "HardFault"})]
    fault_first = Matcher()
    fault_first.feed("rtt", 0, "HardFault\n", 1.0)
    fault_first.feed("uart", None, "ready\n", 1.1)
    assert fault_first.scan("uart", None, Condition({"contains": "ready"}), [], flow).check().kind == "fail"
    ready_first = Matcher()
    ready_first.feed("uart", None, "ready\n", 1.0)
    ready_first.feed("rtt", 0, "HardFault\n", 1.1)
    assert ready_first.scan("uart", None, Condition({"contains": "ready"}), [], flow).check().kind == "match"


def test_unread_lines_and_transcript_limit():
    matcher = Matcher(transcript_lines=3)
    for number in range(25):
        matcher.feed("uart", None, f"line {number}\n", 1.0 + number / 100)
    matcher.feed("uart", None, "tail", 2.0)
    unread = matcher.unread("uart")
    assert (len(unread), unread[0].text, unread[-1].text) == (20, "line 6", "tail")
    matcher.finish()
    assert texts(matcher) == ["line 23", "line 24", "tail"] and matcher.dropped == 23


def test_unread_text_is_limited_per_stream():
    matcher = Matcher(retain_chars=100)
    for _ in range(50):
        matcher.feed("uart", None, "0123456789\n", 1.0)
    stream = matcher.streams[("uart", None)]
    assert sum(len(line.text) for line in stream.lines) <= 100
    assert stream.position == stream.base == 40


# Report files.


def test_report_and_snapshot_names(tmp_path):
    started = datetime(2026, 12, 22, 10, 15, 0, 214000, tzinfo=timezone(timedelta(hours=8)))
    name = report_name(started, PASSED["run_id"])
    assert name == "flow-20261222-101500-c2b7e15a.json" == PASSED["files"]["report"].rsplit("/", 1)[-1]
    assert snapshot_name(name) == FAILED["snapshot"]["path"].rsplit("/", 1)[-1]
    assert iso_time(started) == PASSED["started_at"]
    assert unused_name(tmp_path, name) == name
    (tmp_path / snapshot_name(name)).write_text("{}", encoding="utf-8")
    assert unused_name(tmp_path, name) == "flow-20261222-101500-c2b7e15a-2.json"


def test_write_report_never_overwrites(tmp_path):
    report = {"files": {"report": None}, "text": "启动"}
    first = write_report(report, tmp_path, "flow-x.json")
    second = write_report(report, tmp_path, "flow-x.json")
    assert (first.name, second.name) == ("flow-x.json", "flow-x-2.json")
    assert json.loads(first.read_text(encoding="utf-8")) == {"files": {"report": str(first)}, "text": "启动"}
    assert json.loads(second.read_text(encoding="utf-8"))["files"]["report"] == str(second)
    assert b"\r\n" not in first.read_bytes() and "启动" in first.read_text(encoding="utf-8")
    with pytest.raises(TypeError):
        write_report({"value": object()}, tmp_path, "flow-y.json")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["flow-x-2.json", "flow-x.json"]


def test_summary_lines():
    passed = summary_lines(PASSED)
    assert len(passed) == 9
    assert passed[0] == "#1 通过  烧录 sample.elf（612 ms）：写入 236 字节，已校验"
    assert passed[1] == "#2 通过  等待 RTT 0：RTT ready（41 ms）：匹配 [INF] Demo boot 3; RTT ready"
    assert passed[3] == "#4 通过  发送到 uart：selftest\\r\\n（2 ms）"
    assert passed[7] == "#8 通过  观察 RTT 1.5 秒（1.5 秒）：检查 1 行"
    assert passed[8] == "结果：通过，用时 2.29 秒"
    failed = summary_lines(FAILED)
    assert failed[4] == (
        "#5 失败  等待 uart：^selftest: (\\d+) passed, 0 failed$（24 ms）：失败条件满足：selftest: 2 passed, 1 failed"
    )
    assert failed[5] == "#6 跳过  发送到 RTT 0：ping\\n"
    assert (
        failed[8]
        == "结果：失败（FLOW_FAIL_MATCHED，第 5 步）：失败条件满足：selftest: 2 passed, 1 failed，用时 790 ms"
    )
