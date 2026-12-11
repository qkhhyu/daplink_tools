from __future__ import annotations

import argparse
import sys

WORKER_FLAG = "--worker"


def main(argv: list[str] | None = None) -> int:
    """One entry point for the window and the hardware worker.

    The worker is the same program started with ``--worker``. That keeps it reachable from a
    packaged executable, where ``python -m`` does not exist. Qt is never imported on that path.
    """
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == [WORKER_FLAG]:
        from .worker import main as worker_main

        return worker_main(argv[1:])
    return run_gui(argv)


def run_gui(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="daplink-tools", description="DAPLink 桌面烧录与内存工具")
    parser.add_argument("--demo", action="store_true", help="使用内存模拟探针，不访问硬件")
    parser.add_argument("--profile", help="加载 JSON 项目配置，不自动连接或执行操作")
    args = parser.parse_args(argv)

    from PySide6.QtWidgets import QApplication

    from .ui.main_window import MainWindow

    app = QApplication(sys.argv[:1])
    app.setOrganizationName("DAPLinkTools")
    app.setApplicationName("DAPLinkTools-Demo" if args.demo else "DAPLinkTools")
    app.setStyle("Fusion")
    window = MainWindow(demo=args.demo, profile=args.profile)
    window.show()
    return app.exec()
