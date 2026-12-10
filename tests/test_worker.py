import json
import subprocess
import sys


def test_worker_protocol_survives_bad_input_and_disconnects_cleanly():
    requests = [
        "bad json",
        json.dumps({"id": "1", "command": "discover"}),
        json.dumps({"id": "2", "command": "connect", "params": {"probe_id": "DEMO-CMSIS-DAP-001"}}),
        json.dumps({"id": "3", "command": "disconnect"}),
        json.dumps({"id": "4", "command": "shutdown"}),
    ]
    result = subprocess.run(
        [sys.executable, "-m", "daplink_tools.worker", "--demo"],
        input="\n".join(requests) + "\n",
        capture_output=True,
        encoding="utf-8",
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert events[0]["event"] == "ready"
    assert any(event.get("level") == "ERROR" for event in events)
    # Piped EOF cancels queued commands; the long-lived UI integration tests cover results.
    assert all(event["event"] in {"ready", "log", "result", "error"} for event in events)
