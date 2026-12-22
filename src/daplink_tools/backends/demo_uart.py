"""The simulated target's UART, offered as the serial port SIM-UART0 in demo mode.

Behaviour: examples/serial-api.json ``simulated_port``. The firmware prints a boot line when it starts
running after a reset and answers every line it receives. The demo backend (worker owner thread) boots
and halts it; the serial reader thread reads it; both go through one lock.
"""

from __future__ import annotations

import threading
import time

PORT = "SIM-UART0"
LINE_END = b"\r\n"
REPLIES = {
    "ping": "pong",
    "selftest": "selftest: 3 passed, 0 failed",
    "selftest fail": "selftest: 2 passed, 1 failed",
}
BUFFER = 64 * 1024  # Output beyond this is lost while nothing reads the port, as in a UART FIFO.


class DemoUart:
    def __init__(self, serial_number: str):
        self.serial_number = serial_number
        self._condition = threading.Condition()
        self._output = bytearray()
        self._input = bytearray()  # Received bytes of a line not finished yet.
        self._lines: list[str] = []  # Finished lines waiting for the CPU to run.
        self._running = True
        self._boot: int | None = None
        self.opened = False

    def entry(self) -> dict:
        """The port as serial_ports lists it, without ``probe`` and ``open``."""
        return {
            "port": PORT,
            "description": "模拟串口 · 不访问硬件",
            "manufacturer": "模拟设备",
            "kind": "simulated",
            "vid": None,
            "pid": None,
            "serial_number": self.serial_number,
            "location": None,
        }

    # --- the target side ------------------------------------------------------------------------

    def reset(self, boot: int, running: bool) -> None:
        """A target reset: the firmware prints ``boot`` once it runs."""
        with self._condition:
            self._input.clear()
            self._lines.clear()
            self._boot = boot
            self._set_running(running)

    def run(self, running: bool) -> None:
        with self._condition:
            self._set_running(running)

    def _set_running(self, running: bool) -> None:
        self._running = running
        if not running:
            return
        if self._boot is not None:
            self._print(f"[UART] Demo boot {self._boot}")
            self._boot = None
        lines, self._lines = self._lines, []
        for line in lines:
            self._print(REPLIES.get(line, f"echo: {line}"))

    def _print(self, line: str) -> None:
        data = line.encode("utf-8") + LINE_END
        self._output += data[: max(0, BUFFER - len(self._output))]
        self._condition.notify_all()

    # --- the host side --------------------------------------------------------------------------

    def write(self, data: bytes) -> int:
        with self._condition:
            for byte in data:
                if byte in b"\r\n":
                    line = self._input.decode("utf-8", "replace").strip()
                    self._input.clear()
                    if line:
                        self._lines.append(line)
                else:
                    self._input.append(byte)
            if self._running:
                self._set_running(True)
        return len(data)

    def read(self, size: int, timeout: float | None) -> bytes:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while not self._output and self.opened:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    break
                self._condition.wait(remaining)
            data = bytes(self._output[:size])
            del self._output[:size]
            return data

    def waiting(self) -> int:
        with self._condition:
            return len(self._output)

    def clear(self) -> None:
        with self._condition:
            self._output.clear()

    def attach(self, opened: bool) -> None:
        with self._condition:
            self.opened = opened
            if opened:
                self._output.clear()
            self._condition.notify_all()  # A read waiting on a closed port returns.


class SimulatedPort:
    """The subset of a pyserial port the serial session uses; settings are only remembered."""

    def __init__(self, uart: DemoUart, config, timeout: float):
        self._uart = uart
        self.timeout = timeout
        self.cts = self.dsr = True
        self.ri = self.cd = False
        self.apply_config(config)
        self.is_open = True
        uart.attach(True)

    def apply_config(self, config) -> None:
        self.config = config
        self.dtr = config.dtr
        self.rts = config.rts

    @property
    def in_waiting(self) -> int:
        return self._uart.waiting()

    def read(self, size: int = 1) -> bytes:
        if not self.is_open:
            raise OSError("port closed")
        return self._uart.read(size, self.timeout)

    def write(self, data: bytes) -> int:
        if not self.is_open:
            raise OSError("port closed")
        return self._uart.write(bytes(data))

    def reset_input_buffer(self) -> None:
        self._uart.clear()

    def close(self) -> None:
        if self.is_open:
            self.is_open = False
            self._uart.attach(False)
