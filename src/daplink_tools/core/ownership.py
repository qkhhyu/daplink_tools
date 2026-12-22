"""Who may use the target (docs/debug-api.md#目标所有权).

While the GDB service runs, the GDB client owns the target: pyOCD's GDB server works in threads of its
own, so the worker refuses every command that would touch the target until the service stops. The check
runs before a command starts and never touches the target itself.
"""

from __future__ import annotations

from .models import ToolError

TOOL, GDB = "tool", "gdb"
TARGET_OWNED_BY_GDB = "TARGET_OWNED_BY_GDB"
# Commands that do not touch the target, or that end its use; serial_* never reach this check (they run
# in their own lane) and are allowed as well. ``discard`` only drops a prepared plan.
GDB_ALLOWED = frozenset(
    {
        "gdb_start",  # Refused with GDB_ALREADY_RUNNING rather than as a target command.
        "gdb_status",
        "gdb_stop",
        "disconnect",
        "discover",
        "inspect",
        "discard",
        "rtt_status",
        "rtt_stop",
        "rtt_record",
        "watch_status",
        "watch_stop",
        "openocd_command",  # The console is an explicit expert action; OpenOCD serialises it with GDB.
    }
)


def allowed(owner: str, command: str) -> bool:
    return owner != GDB or command in GDB_ALLOWED or command.startswith("serial_")


def check(owner: str, command: str) -> None:
    if not allowed(owner, command):
        raise ToolError(
            "GDB 服务正在使用目标：先在设备页停止 GDB 服务，再执行这个操作",
            code=TARGET_OWNED_BY_GDB,
            details={"command": command},
        )
