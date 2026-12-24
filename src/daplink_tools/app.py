from __future__ import annotations

import argparse
import sys

WORKER_FLAG = "--worker"
OPENOCD_SIM_FLAG = "--openocd-sim"  # Hidden: the simulated OpenOCD of demo mode (backends/openocd_sim.py)
SELF_CHECK_FLAG = "--self-check"  # Checks a build without hardware (selfcheck.py)


def main(argv: list[str] | None = None) -> int:
    """One entry point for the window and the hardware worker.

    The worker is the same program started with ``--worker``. That keeps it reachable from a
    packaged executable, where ``python -m`` does not exist. Qt is never imported on that path.
    Demo mode's simulated OpenOCD is reached the same way, with ``--openocd-sim``, and the check of a
    build with ``--self-check``.
    """
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == [WORKER_FLAG]:
        from .worker import main as worker_main

        return worker_main(argv[1:])
    if argv[:1] == [OPENOCD_SIM_FLAG]:
        from .backends.openocd_sim import main as openocd_sim_main

        return openocd_sim_main(argv[1:])
    if argv[:1] == [SELF_CHECK_FLAG]:
        from .selfcheck import main as self_check_main

        return self_check_main(argv[1:])
    return run_gui(argv)


def run_gui(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="daplink-tools", description="DAPLink 桌面烧录与内存工具")
    parser.add_argument("--demo", action="store_true", help="使用内存模拟探针，不访问硬件")
    parser.add_argument(
        "--demo-scenario",
        default="",
        help="模拟哪些探针（mixed、missing_sdk、jlink_busy、duplicate_serial、no_probes），只与 --demo 一起使用",
    )
    parser.add_argument("--profile", help="加载 JSON 项目配置，不自动连接或执行操作")
    args = parser.parse_args(argv)
    if args.demo_scenario:
        from .backends.demo import SCENARIOS

        if not args.demo:
            parser.error("--demo-scenario 只能与 --demo 一起使用")
        if args.demo_scenario not in SCENARIOS:
            parser.error(f"未知的模拟场景：{args.demo_scenario}，可选 {', '.join(SCENARIOS)}")

    from PySide6.QtWidgets import QApplication

    from .ui import icons
    from .ui.main_window import MainWindow

    app = QApplication(sys.argv[:1])
    app.setOrganizationName("DAPLinkTools")
    app.setApplicationName("DAPLinkTools-Demo" if args.demo else "DAPLinkTools")
    app.setStyle("Fusion")
    app.setWindowIcon(icons.app_icon())
    window = MainWindow(demo=args.demo, profile=args.profile, demo_scenario=args.demo_scenario)
    window.show()
    return app.exec()
