"""The variable watch through the worker process (demo backend): commands, events, pauses."""

import base64
import json
from pathlib import Path

import pytest
from test_rtt_worker import Worker

from daplink_tools.core import watch
from daplink_tools.core.elf import load_elf

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = json.loads((ROOT / "examples" / "watch-api.json").read_text(encoding="utf-8"))


@pytest.fixture
def worker():
    worker = Worker()
    yield worker
    worker.close()


def watch_states(worker):
    return [(e["state"], e["reason"]) for e in worker.events if e["event"] == "watch_state"]


def test_the_worker_samples_the_demo_firmware_and_pauses_around_writes(worker):
    info = worker.request("connect", {"probe_id": "DEMO-CMSIS-DAP-001", "connect_mode": "attach"})
    assert "watch" in info["capabilities"]
    started = worker.request("watch_start", EXAMPLE["watch_start"]["request"])
    assert started["reads"] == EXAMPLE["watch_start"]["result"]["reads"]
    skip = {"reads", "started"}  # The reads are compared above; started is the wall time.
    assert {key: started[key] for key in EXAMPLE["watch_start"]["result"] if key not in skip} == {
        key: value for key, value in EXAMPLE["watch_start"]["result"].items() if key not in skip
    }
    assert set(started) == set(EXAMPLE["watch_start"]["result"])
    batches = [worker.wait(lambda e: e["event"] == "watch_data") for _ in range(3)]
    taken = [sample for batch in batches for sample in batch["samples"]]
    assert [sample["seq"] for sample in taken] == list(range(len(taken)))
    assert all(sample["cpu"] == "RUNNING" for sample in taken)

    elf = load_elf(ROOT / "examples" / "sample-firmware" / "sample.elf").scan_full()
    items = [watch.resolve(elf, expression) for expression in EXAMPLE["watch_start"]["items"]]
    values = [
        {item["expression"]: watch.decode(item, part) for item, part in zip(items, watch.split(items, raw))}
        for raw in (base64.b64decode(sample["data"]) for sample in taken)
    ]
    assert all(value["g_state.mode"] == {"value": 1, "name": "MODE_MEASURE"} for value in values)
    assert values[-1]["g_tick"] > values[0]["g_tick"]  # The simulated CPU runs.

    plan = worker.request("prepare", {"kind": "write", "address": "0x20000100", "data": "01 02"})
    worker.request("execute", {"token": plan["token"]})
    assert watch_states(worker)[-4:] == [
        ("paused", "operation"),  # prepare
        ("running", "operation_complete"),
        ("paused", "operation"),  # execute
        ("paused", "target_written"),
    ]
    status = worker.request("watch_status")
    assert (status["state"], status["reason"]) == ("paused", "target_written")
    assert worker.request("watch_resume")["state"] == "running"
    worker.wait(lambda e: e["event"] == "watch_data")
    assert worker.request("watch_pause")["state"] == "paused"
    assert worker.request("watch_stop")["state"] == "stopped"
    assert watch_states(worker)[-3:] == [("running", "user"), ("paused", "user"), ("stopped", "user")]


def test_watch_errors_reach_the_window_with_their_codes(worker):
    worker.request("connect", {"probe_id": "DEMO-CMSIS-DAP-001", "connect_mode": "attach"})
    refused = worker.request("watch_start", {"ranges": [{"address": "0x40000000", "length": 4}]}, error=True)
    assert "Flash / RAM" in refused["message"] and refused["code"] is None
    worker.request("watch_start", {"ranges": [{"address": "0x20000000", "length": 4}], "interval_ms": 50})
    worker.request("disconnect")
    assert watch_states(worker)[-1] == ("stopped", "disconnect")
    assert worker.request("watch_status")["state"] == "stopped"
    missing = worker.request("watch_resume", error=True)
    assert "没有进行中的变量观察" in missing["message"]
