"""The worker side of the variable watch: ranges, timing, states (docs/watch-api.md), on fake clocks."""

import base64
import json
from datetime import datetime
from pathlib import Path

import pytest

from daplink_tools.backends.demo import SAMPLE_DATA, SAMPLE_DATA_ADDRESS, DemoBackend
from daplink_tools.core.models import OperationContext, Region, ToolError
from daplink_tools.core.sampler import WatchSampler, parse_ranges, plan_reads
from daplink_tools.core.service import OperationService

EXAMPLE = json.loads((Path(__file__).resolve().parents[1] / "examples" / "watch-api.json").read_text("utf-8"))
REGIONS = [
    Region("RRAM", 0, 0x17D000, "flash", erasable=True, blocksize=4096),
    Region("RAM", 0x20000000, 0x40000, "ram"),
    Region("RAM2", 0x20040000, 0x1000, "ram"),
    Region("PERIPH", 0x40000000, 0x1000, "device"),
]
STARTED = datetime.fromisoformat("2026-12-21T10:30:00.000+08:00")


class Clock:
    """Milliseconds as integers, so due times compare exactly."""

    def __init__(self):
        self.ms = 100_000

    def __call__(self):
        return self.ms / 1000

    def advance(self, ms):
        self.ms += ms


class FakeBackend:
    def __init__(self, clock=None):
        self.connected = True
        self.memory = bytearray(range(256)) * 16
        self.fail: Exception | None = None
        self.fail_index = 0
        self.span_ms = 0
        self.clock = clock
        self.calls = 0
        self.disconnects = 0
        self.cpu = "RUNNING"

    def regions(self):
        return REGIONS

    @staticmethod
    def is_transport_error(error):
        return isinstance(error, OSError)

    def disconnect(self):
        self.connected = False
        self.disconnects += 1

    def sample(self, reads):
        self.calls += 1
        if self.fail is not None:
            self.fail.read_index = self.fail_index
            raise self.fail
        if self.clock is not None:
            self.clock.advance(self.span_ms)
        out = []
        for address, length in reads:
            offset = (address - 0x20000000) % 4096
            out.append(bytes((self.memory * 2)[offset : offset + length]))
        return self.cpu, out


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def events():
    return []


@pytest.fixture
def backend(clock):
    return FakeBackend(clock)


@pytest.fixture
def sampler(backend, events, clock):
    return WatchSampler(backend, events.append, clock=clock, wall=lambda: STARTED)


def run(sampler, clock, until_ms, step_ms=1):
    """The worker's idle loop on the fake clock: poll whenever something is due."""
    end = clock.ms + until_ms
    while clock.ms < end:
        timeout = sampler.wait_timeout()
        if timeout is not None and timeout <= 0:
            sampler.poll()
            continue
        clock.advance(
            step_ms if timeout is None else max(step_ms, min(round(timeout * 1000), end - clock.ms))
        )


def data_events(events):
    return [event for event in events if event["event"] == "watch_data"]


def states(events):
    return [(event["state"], event["reason"]) for event in events if event["event"] == "watch_state"]


def samples(events):
    return [sample for event in data_events(events) for sample in event["samples"]]


# --- ranges -------------------------------------------------------------------------------------


def test_reads_merge_close_ranges_and_align_them_inside_their_region():
    ranges, interval = parse_ranges(EXAMPLE["watch_start"]["request"])
    assert interval == 100 and ranges[0] == (0x20000078, 4)
    reads, plan = plan_reads(ranges, REGIONS)
    assert [{"address": a, "length": n} for a, n in reads] == EXAMPLE["watch_start"]["result"]["reads"]
    assert plan[0] == (1, 0x20000078 - 0x2000006C, 4) and plan[2] == (0, 0, 1)
    # Alignment stops at the region's edge; ranges of different regions never share a read.
    reads, _ = plan_reads([(0x2003FFFE, 1), (0x20040001, 1)], REGIONS)
    assert reads == [(0x2003FFFC, 4), (0x20040000, 4)]
    reads, _ = plan_reads([(0x20000000, 4), (0x20000024, 4), (0x20000049, 1)], REGIONS)
    assert reads == [(0x20000000, 0x28), (0x20000048, 4)]


@pytest.mark.parametrize(
    ("params", "text"),
    [
        ({"ranges": []}, "1–64"),
        ({"ranges": [{"address": 0x20000000, "length": 1}] * 65}, "1–64"),
        ({"ranges": [{"address": 0x20000000, "length": 1025}]}, "1024"),
        ({"ranges": [{"address": 0x20000000, "length": 1024}] * 5}, "4096"),
        ({"ranges": [{"address": "zz", "length": 4}]}, "格式无效"),
        ({"ranges": [{"length": 4}]}, "地址"),
        ({"ranges": ["0x20000000"]}, "address"),
        ({"ranges": [{"address": 0x20000000, "length": 4}], "interval_ms": 9}, "10 到 60000"),
        ({"ranges": [{"address": 0x20000000, "length": 4}], "interval_ms": 60001}, "10 到 60000"),
    ],
)
def test_requests_outside_the_limits_are_refused(params, text):
    with pytest.raises(ToolError) as caught:
        parse_ranges(params)
    assert text in str(caught.value) and caught.value.code is None


@pytest.mark.parametrize("address", [0x40000000, 0x3FFFFFF0, 0x2003FFFE])
def test_ranges_must_lie_in_one_flash_or_ram_region(address):
    with pytest.raises(ToolError) as caught:
        plan_reads([(address, 4)], REGIONS)
    assert "Flash / RAM" in str(caught.value)


# --- starting -----------------------------------------------------------------------------------


def test_start_reads_sample_zero_before_returning(sampler, events, clock):
    result = sampler.start({"ranges": [{"address": "0x20000004", "length": 4}], "interval_ms": 100})
    assert result["stream_id"] == "watch-1" and result["samples"] == 1
    assert result["started"] == "2026-12-21T10:30:00.000+08:00"
    assert result["reads"] == [{"address": 0x20000004, "length": 4}]
    assert states(events) == [("running", "started")]
    assert data_events(events) == []  # Sent from the idle loop, after the result.
    assert sampler.wait_timeout() == 0
    sampler.poll()
    (event,) = data_events(events)
    assert event["stream_id"] == "watch-1" and event["missed"] == 0
    assert event["samples"][0] == {"seq": 0, "t": 0.0, "span_ms": 0.0, "cpu": "RUNNING", "data": "BAUGBw=="}


def test_a_failed_first_read_does_not_start_and_keeps_the_current_watch(sampler, backend, events):
    sampler.start({"ranges": [{"address": 0x20000000, "length": 4}]})
    backend.fail, backend.fail_index = ToolError("总线错误"), 1
    with pytest.raises(ToolError) as caught:
        sampler.start(
            {"ranges": [{"address": 0x20000000, "length": 4}, {"address": 0x20000400, "length": 2}]}
        )
    assert caught.value.code == "WATCH_READ_FAILED"
    assert caught.value.details == {"index": 1, "address": 0x20000400}
    assert "第 2 段" in str(caught.value)
    assert sampler.stream_id == "watch-1" and sampler.state == "running"
    assert backend.connected


def test_a_lost_transport_on_the_first_read_drops_the_session(sampler, backend):
    backend.fail = OSError("USB 断开")
    with pytest.raises(ToolError) as caught:
        sampler.start({"ranges": [{"address": 0x20000000, "length": 4}]})
    assert caught.value.code == "WATCH_READ_FAILED" and not backend.connected
    assert sampler.state == "stopped"


def test_a_new_watch_replaces_the_current_one(sampler, events):
    sampler.start({"ranges": [{"address": 0x20000000, "length": 4}]})
    sampler.start({"ranges": [{"address": 0x20000010, "length": 4}]})
    assert states(events) == [("running", "started"), ("stopped", "replaced"), ("running", "started")]
    stopped = [event for event in events if event.get("state") == "stopped"][0]
    assert stopped["stream_id"] == "watch-1" and sampler.stream_id == "watch-2"
    # Sample 0 of the old watch left before its end.
    assert events.index(data_events(events)[0]) < events.index(stopped)


def test_start_needs_a_connection(sampler, backend):
    backend.connected = False
    with pytest.raises(ToolError):
        sampler.start({"ranges": [{"address": 0x20000000, "length": 4}]})
    with pytest.raises(ToolError):
        sampler.pause()


# --- timing -------------------------------------------------------------------------------------


def test_samples_follow_the_period_and_go_out_in_batches_of_100_ms(sampler, events, clock):
    sampler.start({"ranges": [{"address": 0x20000000, "length": 4}], "interval_ms": 20})
    run(sampler, clock, 400)
    taken = samples(events)
    assert [sample["seq"] for sample in taken] == list(range(len(taken)))
    assert [sample["t"] for sample in taken[:6]] == [0.0, 0.02, 0.04, 0.06, 0.08, 0.1]
    sizes = [len(event["samples"]) for event in data_events(events)]
    assert sizes[:3] == [5, 5, 5] and sampler.missed == 0


def test_a_period_of_100_ms_or_more_sends_each_sample_on_its_own(sampler, events, clock):
    sampler.start({"ranges": [{"address": 0x20000000, "length": 4}], "interval_ms": 250})
    run(sampler, clock, 1001)
    assert [len(event["samples"]) for event in data_events(events)] == [1, 1, 1, 1, 1]
    assert [sample["t"] for sample in samples(events)] == [0.0, 0.25, 0.5, 0.75, 1.0]


def test_a_slow_read_starts_the_next_at_once_and_counts_skipped_periods(sampler, backend, events, clock):
    sampler.start({"ranges": [{"address": 0x20000000, "length": 4}], "interval_ms": 10})
    backend.span_ms = 35  # Every read now takes three and a half periods.
    run(sampler, clock, 200)
    taken = samples(events)
    assert taken[1]["span_ms"] == 35.0
    gaps = [round((b["t"] - a["t"]) * 1000) for a, b in zip(taken[1:], taken[2:])]
    assert set(gaps) == {35}  # Back to back, never made up.
    assert sampler.missed > 0 and sampler.missed == sum(2 if g == 35 else 0 for g in gaps) + 2


def test_a_busy_worker_skips_whole_periods(sampler, events, clock):
    sampler.start({"ranges": [{"address": 0x20000000, "length": 4}], "interval_ms": 100})
    sampler.poll()
    clock.advance(1050)  # A foreground command held the worker.
    sampler.poll()
    assert sampler.missed == 9 and samples(events)[-1]["t"] == 1.05


# --- states -------------------------------------------------------------------------------------


def test_pause_resume_and_stop(sampler, events, clock):
    sampler.start({"ranges": [{"address": 0x20000000, "length": 4}], "interval_ms": 100})
    assert sampler.pause()["state"] == "paused"
    clock.advance(500)
    sampler.poll()
    assert len(samples(events)) == 1  # Paused: nothing read, nothing missed.
    assert sampler.resume()["state"] == "running"
    sampler.poll()
    assert len(samples(events)) == 2 and sampler.missed == 0
    assert sampler.stop()["state"] == "stopped"
    assert states(events) == [
        ("running", "started"),
        ("paused", "user"),
        ("running", "user"),
        ("stopped", "user"),
    ]
    assert sampler.stop()["state"] == "stopped" and len(states(events)) == 4
    with pytest.raises(ToolError):
        sampler.resume()


def test_operations_pause_the_watch_and_only_writes_keep_it_paused(sampler, events):
    sampler.start({"ranges": [{"address": 0x20000000, "length": 4}]})
    suspended = sampler.suspend_operation()
    sampler.operation_finished(suspended, True, "read")
    suspended = sampler.suspend_operation()
    sampler.operation_finished(suspended, True, "execute")
    assert sampler.suspend_operation() is False  # Already paused.
    sampler.resume()
    suspended = sampler.suspend_operation()
    sampler.operation_finished(suspended, False, "verify")
    assert states(events)[1:] == [
        ("paused", "operation"),
        ("running", "operation_complete"),
        ("paused", "operation"),
        ("paused", "target_written"),
        ("running", "user"),
        ("paused", "operation"),
        ("paused", "operation_failed"),
    ]


def test_a_lost_transport_waits_and_continues_once_reconnected(sampler, backend, events, clock):
    sampler.start({"ranges": [{"address": 0x20000000, "length": 4}], "interval_ms": 100})
    sampler.poll()
    backend.fail = OSError("探针通信中断")
    clock.advance(100)
    sampler.poll()
    assert (sampler.state, sampler.reason, sampler.error) == ("waiting", "transport_lost", "探针通信中断")
    assert not backend.connected and backend.disconnects == 1
    waiting = [event for event in events if event.get("state") == "waiting"][0]
    assert waiting["connected"] is False
    assert sampler.wait_timeout() == pytest.approx(1.0)
    calls = backend.calls
    clock.advance(1000)
    sampler.poll()
    assert sampler.state == "waiting" and backend.calls == calls  # Still disconnected: no reads.
    backend.fail, backend.connected = None, True  # RTT reconnected the same probe.
    clock.advance(1000)
    sampler.poll()
    assert states(events)[-1] == ("running", "reconnected")
    sampler.poll()
    # The failed attempt took no sequence number; the time away is not counted as missed.
    assert samples(events)[-1]["seq"] == 1 and samples(events)[-1]["t"] == 2.1 and sampler.missed == 0


def test_a_failed_read_is_an_error_that_can_be_retried(sampler, backend, events, clock):
    sampler.start({"ranges": [{"address": 0x20000004, "length": 1}, {"address": 0x20000400, "length": 4}]})
    backend.fail, backend.fail_index = ToolError("总线错误"), 1
    clock.advance(100)
    sampler.poll()
    error = [event for event in events if event.get("state") == "error"][0]
    assert error["reason"] == "read_failed"
    assert error["error"] == "读取 0x20000400（4 字节）失败：总线错误"
    assert error["details"] == {"address": 0x20000400, "length": 4}
    assert backend.connected and sampler.wait_timeout() is None
    backend.fail = None
    sampler.resume()
    sampler.poll()
    assert sampler.state == "running" and "error" not in sampler.status()


def test_status_matches_the_example(sampler, clock):
    sampler.start(EXAMPLE["watch_start"]["request"])
    clock.advance(100)
    sampler.poll()
    clock.advance(100)
    sampler.poll()
    status = sampler.status()
    assert set(status) == set(EXAMPLE["watch_status"])
    assert {key: status[key] for key in ("stream_id", "state", "ranges", "bytes", "samples", "missed")} == {
        "stream_id": "watch-1",
        "state": "running",
        "ranges": 5,
        "bytes": 42,
        "samples": 3,
        "missed": 0,
    }
    assert status["last_t"] == 0.2 and status["started"] == EXAMPLE["watch_status"]["started"]


# --- in the service, with the demo backend ------------------------------------------------------


@pytest.fixture
def demo(clock, events):
    backend = DemoBackend()
    service = OperationService(backend, events.append)
    service.watch = WatchSampler(backend, events.append, clock=clock, wall=lambda: STARTED)
    service.dispatch(
        "connect", {"probe_id": "DEMO-CMSIS-DAP-001", "connect_mode": "attach"}, OperationContext()
    )
    return service


def test_the_demo_backend_offers_the_sample_firmware(demo, events):
    info = demo.dispatch("info", {}, OperationContext())
    assert "watch" in info["capabilities"]
    demo.backend.control("halt", "")
    demo.dispatch(
        "watch_start", {"ranges": [{"address": SAMPLE_DATA_ADDRESS, "length": 112}]}, OperationContext()
    )
    demo.watch.poll()
    (sample,) = samples(events)
    data = base64.b64decode(sample["data"])
    assert sample["cpu"] == "HALTED"
    # Unchanged apart from the variables the simulated firmware updates.
    assert data[:0x6C] == SAMPLE_DATA[:0x6C]


def test_commands_pause_and_end_the_watch_in_the_service(demo, events):
    context = OperationContext()
    demo.dispatch("watch_start", EXAMPLE["watch_start"]["request"], context)
    demo.dispatch("read", {"address": "0x20000000", "length": 4}, context)
    with pytest.raises(ToolError):
        demo.dispatch("read", {"address": "0x40000000", "length": 4}, context)
    assert demo.dispatch("watch_status", {}, context)["reason"] == "operation_failed"
    demo.dispatch("watch_resume", {}, context)
    demo.dispatch("info", {}, context)  # Not a pausing command.
    demo.dispatch("disconnect", {}, context)
    assert states(events) == [
        ("running", "started"),
        ("paused", "operation"),
        ("running", "operation_complete"),
        ("paused", "operation"),
        ("paused", "operation_failed"),
        ("running", "user"),
        ("stopped", "disconnect"),
    ]
    with pytest.raises(ToolError):
        demo.dispatch("watch_start", EXAMPLE["watch_start"]["request"], context)
    with pytest.raises(ToolError):
        demo.dispatch("watch_nonsense", {}, context)


def test_connecting_again_ends_the_watch(demo, events):
    demo.dispatch("watch_start", EXAMPLE["watch_start"]["request"], OperationContext())
    demo.dispatch("connect", {"probe_id": "DEMO-CMSIS-DAP-001"}, OperationContext())
    assert states(events)[-1] == ("stopped", "connect")


def test_rtt_and_the_watch_both_keep_time(demo, events, clock):
    demo.rtt.clock = clock
    context = OperationContext()
    demo.dispatch("rtt_start", {"address": "0x20010000", "poll_interval_ms": 50}, context)
    demo.dispatch(
        "watch_start", {"ranges": [{"address": 0x20000078, "length": 4}], "interval_ms": 20}, context
    )
    end = clock.ms + 1000
    while clock.ms < end:
        timeout = demo.wait_timeout()
        if timeout is not None and timeout <= 0:
            demo.poll()
        else:
            clock.advance(1 if timeout is None else max(1, round(timeout * 1000)))
    taken = samples(events)
    assert demo.watch.samples == 50 and demo.watch.missed == 0  # The last batch is still held back.
    assert [round(sample["t"] * 1000) for sample in taken[:4]] == [0, 20, 40, 60]
    assert any(event["event"] == "rtt_data" for event in events)
    demo.shutdown()
    assert states(events)[-1] == ("stopped", "shutdown")
