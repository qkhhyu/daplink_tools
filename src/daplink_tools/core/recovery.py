"""Explicit factory recovery is separate from normal connection, erase and backup restore."""

from .models import ConnectionConfig, ToolError

RECOVER_TARGETS = {"nrf54l": "nRF54L15", "nrf54lm20a": "nRF54LM20A"}
RECOVER_CONFIRMATION = "RECOVER"


def recovery_capabilities(config: ConnectionConfig | None) -> list[str]:
    if config is None:
        return []
    try:
        recovery_target(config)
    except ToolError:
        return []
    return ["recover"]


def recovery_target(config: ConnectionConfig) -> str:
    if config.backend != "pyocd" or config.probe_type != "cmsisdap":
        raise ToolError("Recover 仅支持 pyOCD 后端的 CMSIS-DAP 探针")
    if not config.probe_id.strip():
        raise ToolError("Recover 需要指定完整的探针序列号")
    if config.pack or config.target not in RECOVER_TARGETS:
        raise ToolError("Recover 仅支持内置 nRF54L15（nrf54l）和 nRF54LM20A 目标，请勿加载外部 Pack")
    return RECOVER_TARGETS[config.target]
