"""One-shot pyOCD init delegate for an explicitly confirmed nRF54L Recover."""

from __future__ import annotations

import time

from daplink_tools.core.models import ConnectionConfig, OperationContext, ToolError
from daplink_tools.core.recovery import recovery_target


class NordicRecovery:
    def __init__(self, config: ConnectionConfig, ctx: OperationContext):
        self.name = recovery_target(config)
        self.ctx = ctx
        self.started = False
        self.completed = False

    def will_init_target(self, target, init_sequence) -> None:
        from pyocd.target.builtin.target_nRF54L15 import NRF54L15
        from pyocd.target.builtin.target_nRF54LM20A import NRF54LM20A

        expected = {"nRF54L15": NRF54L15, "nRF54LM20A": NRF54LM20A}[self.name]
        if type(target) is not expected:
            raise ToolError("目标并非所选 pyOCD 内置型号，已停止 Recover")
        # Locked targets can fail core discovery. pyOCD has located CTRL-AP here but has
        # not tried to access the CPU yet. Keep auto_unlock disabled even in this session.
        init_sequence.wrap_task(
            "discovery",
            lambda seq: seq.insert_before(
                "check_flash_security", ("confirmed_recover", lambda: self._erase(target))
            ),
        )

    def _erase(self, target) -> None:
        from pyocd.core.target import Target
        from pyocd.target.family.target_nRF54L import CTRL_IDR_EXPECTED

        if self.started:
            raise ToolError("Recover 已经发出，禁止重复执行")
        # The built-in targets only log mismatches. Treat both checks as mandatory here.
        family = 0xC0000 if self.name == "nRF54L15" else 0x90000
        target_id = target.dp.read_dp(0x24)
        if target_id & 0xF0FFF != family | 0x289 or getattr(target.ctrl_ap, "idr", None) != CTRL_IDR_EXPECTED:
            raise ToolError(f"TARGETID 0x{target_id:08X} 或 CTRL-AP 与 {self.name} 不匹配，未执行 Recover")
        self.ctx.check_cancel()
        self.ctx.log(f"{self.name} · CTRL-AP ERASEALL，执行中请勿断电或拔出探针")
        self.started = True
        if not target.mass_erase():
            raise ToolError("CTRL-AP ERASEALL 超时，擦除状态未知，请检查擦除保护和供电")
        # pyOCD queues the reset writes. Start the settling delay after they reach the probe.
        target.flush()
        time.sleep(0.2)
        target.session.notify(Target.Event.POST_RESET, target)
        self.completed = True
