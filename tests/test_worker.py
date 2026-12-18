import json
import subprocess
import sys

import pytest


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


def test_app_entry_point_runs_the_worker_without_importing_qt():
    """A packaged build starts the worker as `daplink-tools --worker`; Qt must stay out of it."""
    code = (
        "import sys\n"
        "from daplink_tools.app import main\n"
        "status = main(['--worker', '--demo'])\n"
        "sys.stderr.write('qt-loaded' if any(n.startswith('PySide6') for n in sys.modules) else 'qt-free')\n"
        "raise SystemExit(status)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        input=json.dumps({"id": "1", "command": "shutdown"}) + "\n",
        capture_output=True,
        encoding="utf-8",
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.splitlines()[0])["event"] == "ready"
    assert result.stderr.endswith("qt-free")


def test_worker_command_targets_the_package_or_the_frozen_executable(monkeypatch):
    from daplink_tools.ui import client

    monkeypatch.delattr(client.sys, "frozen", raising=False)
    assert client.worker_command(False) == (sys.executable, ["-m", "daplink_tools", "--worker"])
    monkeypatch.setattr(client.sys, "frozen", True, raising=False)
    monkeypatch.setattr(client.sys, "executable", r"C:\Apps\daplink-tools.exe")
    assert client.worker_command(True) == (r"C:\Apps\daplink-tools.exe", ["--worker", "--demo"])


def test_a_demo_scenario_goes_to_the_simulated_worker_only(monkeypatch):
    from daplink_tools.ui import client

    monkeypatch.delattr(client.sys, "frozen", raising=False)
    assert client.worker_command(True, "missing_sdk")[1][-3:] == ["--demo", "--demo-scenario", "missing_sdk"]
    assert client.worker_command(False, "missing_sdk")[1] == ["-m", "daplink_tools", "--worker"]


@pytest.mark.parametrize(
    "argv,message",
    [
        (["--demo-scenario", "missing_sdk"], "只能与 --demo 一起使用"),
        (["--demo", "--demo-scenario", "nonsense"], "未知的模拟场景"),
    ],
)
def test_the_window_refuses_a_demo_scenario_it_cannot_use(capsys, argv, message):
    from daplink_tools.app import run_gui

    with pytest.raises(SystemExit) as raised:
        run_gui(argv)
    assert raised.value.code == 2 and message in capsys.readouterr().err
