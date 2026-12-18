import json
import sys
from pathlib import Path

from daplink_tools import paths


def test_source_record_directory_is_relative_to_checkout_not_working_directory(tmp_path, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.chdir(tmp_path)
    expected = Path(__file__).resolve().parents[1] / "rtt"
    assert paths.default_record_dir() == expected


def test_frozen_record_directory_is_beside_executable_not_extraction_or_working_directory(
    tmp_path, monkeypatch
):
    install = tmp_path / "portable"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(install / "daplink-tools.exe"))
    monkeypatch.chdir(tmp_path)
    assert paths.default_record_dir() == install / "rtt"


def test_installed_package_falls_back_to_executable_directory(tmp_path, monkeypatch):
    package = tmp_path / "site-packages" / "daplink_tools" / "paths.py"
    monkeypatch.setattr(paths, "__file__", str(package))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "bin" / "python.exe"))
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert paths.default_record_dir() == tmp_path / "bin" / "rtt"


def test_cli_creates_default_record_directory_and_supports_disabling_it(tmp_path, monkeypatch, capsys):
    from daplink_tools.rtt.cli import main

    monkeypatch.setattr(paths, "tool_root", lambda: tmp_path)
    folder = tmp_path / "rtt"
    assert not folder.exists()
    assert main(["--demo", "--duration", "0.15", "--json"]) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert folder.is_dir() and list(folder.glob("*.log")) and list(folder.glob("*.jsonl"))
    assert any(e["event"] == "rtt_record" and e["record_path"] == str(folder) for e in events)
    before = set(folder.iterdir())
    assert main(["--demo", "--duration", "0.15", "--json", "--no-record"]) == 0
    assert not any(json.loads(line)["event"] == "rtt_record" for line in capsys.readouterr().out.splitlines())
    assert set(folder.iterdir()) == before
