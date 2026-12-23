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


# --- paths written to files (docs/ui-design.md#路径的保存方式) ---------------------------------------------


def test_relative_path_inside_beside_and_on_another_drive(tmp_path):
    base = tmp_path / "project"
    beside = str(tmp_path / "shared" / "boot.hex")
    assert paths.relative_path(str(base / "build" / "app.hex"), base) == "build/app.hex"
    assert paths.relative_path(beside, base) == beside  # Outside the folder only for project files
    assert paths.relative_path(beside, base, outside=True) == "../shared/boot.hex"
    assert paths.relative_path("build/app.hex", base) == "build/app.hex"  # Relative already
    root = Path(tmp_path.anchor) / "fw" / "app.hex"  # Only the drive in common: "../../.." would mean little
    assert paths.relative_path(str(root), base, outside=True) == str(root)
    assert paths.relative_path("  ", base) == ""
    if sys.platform == "win32":
        drive = "Y:" if str(tmp_path).upper().startswith("Z:") else "Z:"
        assert paths.relative_path(rf"{drive}\fw\app.hex", base, outside=True) == rf"{drive}\fw\app.hex"
        assert paths.relative_path(r"\\server\share\app.hex", base, outside=True) == r"\\server\share\app.hex"
        assert paths.relative_path(str(base / "Build" / "app.hex").upper(), base) == "BUILD/APP.HEX"


def test_absolute_path_reads_relative_paths_from_the_folder(tmp_path):
    base = tmp_path / "moved"
    assert paths.absolute_path("build/app.hex", base) == str(base / "build" / "app.hex")
    assert paths.absolute_path("../shared/boot.hex", base) == str(tmp_path / "shared" / "boot.hex")
    assert paths.absolute_path(str(tmp_path / "app.hex"), base) == str(tmp_path / "app.hex")
    assert paths.absolute_path("", base) == ""


def test_output_folders_are_saved_as_default_or_relative_to_the_tool_folder(tmp_path, monkeypatch):
    root = tmp_path / "tool"
    monkeypatch.setattr(paths, "tool_root", lambda: root)
    default = root / "rtt"
    elsewhere = str(tmp_path / "elsewhere")
    assert paths.saved_dir(str(default), default) == ""
    assert paths.saved_dir("", default) == ""
    assert paths.saved_dir(str(root / "logs" / "rtt"), default) == "logs/rtt"
    assert paths.saved_dir(elsewhere, default) == elsewhere
    assert paths.folder_from("", default) == str(default)
    assert paths.folder_from(None, default) == str(default)
    assert paths.folder_from(elsewhere, default) == elsewhere
    # The tool folder moved, to another place or computer: the same values name its folders there.
    moved = tmp_path / "copy"
    monkeypatch.setattr(paths, "tool_root", lambda: moved)
    assert paths.folder_from("", moved / "rtt") == str(moved / "rtt")
    assert paths.folder_from("logs/rtt", moved / "rtt") == str(moved / "logs" / "rtt")


def test_profile_paths_convert_every_file_a_project_names(tmp_path):
    from daplink_tools.settings import flow_paths, profile_paths

    folder = tmp_path / "project"

    def at(*parts) -> str:
        return str(folder.joinpath(*parts))

    flow = {
        "name": "启动检查",
        "sources": {"log": {"kind": "rtt", "elf": at("build", "app.elf")}, "uart": {"kind": "serial"}},
        "steps": [
            {"type": "program", "files": [{"path": at("build", "app.hex")}, {"path": "boot.bin"}]},
            {"type": "program", "use_program_images": True},
            {"type": "wait", "source": "log"},
        ],
    }
    profile = {
        "connection": {"pack": at("packs", "chip.pack"), "openocd": {"interface": "interface/cmsis-dap.cfg"}},
        "program": {"path": at("build", "app.hex"), "extra_images": [{"path": at("build", "boot.bin")}]},
        "rtt": {"elf": at("build", "app.elf"), "record_dir": "logs"},
        "watch": {"elf": at("build", "app.elf")},
        "diagnostics": {"elf": "", "svd": {"source": "file", "path": at("chip.svd")}},
        "flows": [flow],
    }
    saved = profile_paths(profile, lambda path: paths.relative_path(path, folder, outside=True))
    assert saved["connection"] == {
        "pack": "packs/chip.pack",
        "openocd": {"interface": "interface/cmsis-dap.cfg"},
    }
    assert saved["program"] == {"path": "build/app.hex", "extra_images": [{"path": "build/boot.bin"}]}
    assert saved["rtt"] == {"elf": "build/app.elf", "record_dir": "logs"}  # Folders: the pages' own rule
    assert saved["watch"]["elf"] == "build/app.elf"
    assert saved["diagnostics"] == {"elf": "", "svd": {"source": "file", "path": "chip.svd"}}
    assert saved["flows"][0]["sources"]["log"]["elf"] == "build/app.elf"
    assert saved["flows"][0]["steps"][0]["files"] == [{"path": "build/app.hex"}, {"path": "boot.bin"}]
    assert saved["flows"][0]["steps"][1:] == flow["steps"][1:]
    assert profile["program"]["path"] == at("build", "app.hex")  # A copy: the profile itself is kept
    assert profile_paths({"diagnostics": {"svd": {"source": "pyocd", "name": "nrf54l.svd"}}}, str.upper) == {
        "diagnostics": {"svd": {"source": "pyocd", "name": "nrf54l.svd"}}
    }
    # The project folder moved: the same file names the same files at the new place.
    moved = tmp_path / "moved"
    loaded = profile_paths(saved, lambda path: paths.absolute_path(path, moved))
    assert loaded["program"]["path"] == str(moved / "build" / "app.hex")
    assert loaded["connection"]["pack"] == str(moved / "packs" / "chip.pack")
    assert loaded["diagnostics"]["svd"]["path"] == str(moved / "chip.svd")
    assert flow_paths(saved["flows"][0], lambda path: paths.absolute_path(path, moved))["steps"][0][
        "files"
    ] == [
        {"path": str(moved / "build" / "app.hex")},
        {"path": str(moved / "boot.bin")},
    ]


def test_local_paths_convert_recent_files_compared_files_and_the_openocd_program(tmp_path):
    from daplink_tools.settings import local_paths

    root = tmp_path / "tool"
    outside = str(tmp_path / "other.hex")
    ui = {
        "recent": [str(root / "fw" / "app.hex"), outside],
        "compare": {
            "left": {"file": str(root / "fw" / "app.hex"), "backup": str(root / "backups" / "a.bin")}
        },
        "openocd": {
            "executable": str(root / "openocd" / "bin" / "openocd.exe"),
            "interface": "interface/cmsis-dap.cfg",
            "target_config": str(root / "board.cfg"),  # A relative one would mean OpenOCD's script folder
        },
        "theme": "dark",
    }
    saved = local_paths(ui, lambda path: paths.relative_path(path, root))
    assert saved == {
        "recent": ["fw/app.hex", outside],
        "compare": {"left": {"file": "fw/app.hex", "backup": "backups/a.bin"}},
        "openocd": {
            "executable": "openocd/bin/openocd.exe",
            "interface": "interface/cmsis-dap.cfg",
            "target_config": str(root / "board.cfg"),
        },
        "theme": "dark",
    }
    assert local_paths(saved, lambda path: paths.absolute_path(path, root)) == ui
