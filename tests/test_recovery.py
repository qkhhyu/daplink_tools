from unittest.mock import Mock

import pytest
from pyocd.core.target import Target
from pyocd.tools.lists import StubProbe
from pyocd.utility.sequencer import CallSequence

from daplink_tools.backends.demo import DEMO_SETTINGS_ADDRESS, DemoBackend
from daplink_tools.backends.pyocd_backend import PyOcdBackend
from daplink_tools.core.models import ConnectionConfig, OperationContext, ToolError
from daplink_tools.core.service import OperationService

CONFIG = {"probe_id": "DEMO-CMSIS-DAP-001", "target": "nrf54l"}


def preview(service, **overrides):
    plan = service.dispatch(
        "prepare", {"kind": "recover", "connection": {**CONFIG, **overrides}}, OperationContext()
    )
    return {"token": plan["token"], "confirmation": "RECOVER"}


@pytest.mark.parametrize("connected", [True, False])
def test_recovery_only_after_confirmation_and_verifies_main_rram(connected):
    backend = DemoBackend()
    if connected:
        backend.connect(ConnectionConfig.from_dict(CONFIG))
    backend._memory[0xFFD000][0] = 42
    service = OperationService(backend)
    request = preview(service)
    assert backend.connected == connected
    assert backend._memory[0][DEMO_SETTINGS_ADDRESS] != 255
    assert backend._memory[0xFFD000][0] == 42
    result = service.dispatch("recover", request, OperationContext())
    assert result == {"verified_bytes": 0x17D000, "connected": False}
    assert not backend.connected
    assert backend._memory[0][DEMO_SETTINGS_ADDRESS] == backend._memory[0xFFD000][0] == 255
    with pytest.raises(ToolError, match="失效"):
        service.dispatch("recover", request, OperationContext())


@pytest.mark.parametrize(
    "action", ["discard", "wrong", "execute", "reconnect", "other_token", "watch", "rtt"]
)
def test_recovery_refuses_stale_or_unconfirmed_plans(action):
    backend = DemoBackend()
    backend.connect(ConnectionConfig.from_dict(CONFIG))
    service = OperationService(backend)
    ctx = OperationContext()
    request = preview(service)
    if action == "discard":
        service.dispatch("discard", {}, ctx)
    elif action == "wrong":
        request["confirmation"] = True
    elif action == "reconnect":
        backend.connect(ConnectionConfig.from_dict(CONFIG))
    elif action == "other_token":
        request["token"] = service.prepare({"kind": "erase_all"})["token"]
    elif action == "watch":
        service.watch = Mock(active=True)
    elif action == "rtt":
        service.rtt.enabled = True
    with pytest.raises(ToolError):
        service.dispatch("execute" if action == "execute" else "recover", request, ctx)
    assert backend.connected and backend._memory[0][DEMO_SETTINGS_ADDRESS] != 255
    with pytest.raises(ToolError, match="失效"):
        service.dispatch("recover", {**request, "confirmation": "RECOVER"}, ctx)


@pytest.mark.parametrize(
    "change",
    [
        {"target": "cortex_m"},
        {"probe_type": "jlink"},
        {"backend": "openocd"},
        {"pack": "extra.pack"},
        {"probe_id": " "},
        {"probe_id": "other"},
    ],
)
def test_recovery_refuses_wrong_probe_or_target(change):
    backend = DemoBackend()
    backend.connect(ConnectionConfig.from_dict(CONFIG))
    with pytest.raises(ToolError):
        preview(OperationService(backend), **change)


def test_recovery_readback_failure_disconnects_without_retry(monkeypatch):
    backend = DemoBackend()
    service = OperationService(backend)
    recover = Mock(wraps=backend.recover)
    monkeypatch.setattr(backend, "recover", recover)
    monkeypatch.setattr(backend, "read", lambda addr, size: b"\x00" * size)
    with pytest.raises(ToolError, match="0x00000000") as exc:
        service.dispatch("recover", preview(service), OperationContext())
    assert exc.value.code == "ERASE_VERIFY_MISMATCH"
    assert not backend.connected
    recover.assert_called_once()


def test_recover_exact_probe_checked_again_after_confirmation():
    backend = DemoBackend()
    service = OperationService(backend)
    request = preview(service)
    backend.scenario = "no_probes"
    with pytest.raises(ToolError) as exc:
        service.dispatch("recover", request, OperationContext())
    assert exc.value.code == "PROBE_NOT_FOUND"
    assert backend._memory[0][DEMO_SETTINGS_ADDRESS] != 255
    assert not backend.connected


def test_recovery_preview_does_not_pause_active_rtt(monkeypatch):
    service = OperationService(DemoBackend())
    service.rtt.enabled = True
    suspend = Mock()
    monkeypatch.setattr(service.rtt, "suspend_operation", suspend)
    with pytest.raises(ToolError, match="RTT"):
        preview(service)
    suspend.assert_not_called()


@pytest.mark.parametrize("case", ["locked", "lm20", "wrong_family", "wrong_ctrl", "timeout", "cancel"])
def test_real_pyocd_init_sequence_with_stub_probe(monkeypatch, case):
    """Run pyOCD's own nRF54L discovery sequence without any USB access."""
    from pyocd.core.session import Session

    config = ConnectionConfig(probe_id="0", target="nrf54lm20a" if case == "lm20" else "nrf54l")
    registry = Mock()
    registry.resolve.return_value = StubProbe()
    backend = PyOcdBackend(registry)
    ctx = OperationContext()
    events = []

    def open_stub(session):
        assert session.options["auto_unlock"] is False
        assert session.options["connect_mode"] == "halt"
        target = session.target
        # Keep the actual family wrappers, remove only the physical transport and CPU tasks.
        seq = target.create_init_sequence()
        target.create_init_sequence = lambda: CallSequence(("discovery", seq.get_task("discovery")))
        target._discoverer = Mock()
        target._discoverer.discover.return_value = CallSequence(
            ("create_aps", lambda: None), ("find_components", lambda: events.append("cores"))
        )
        target.dp.aps[0] = Mock()
        target.dp.aps[2] = Mock(idr=0 if case == "wrong_ctrl" else 0x32880000)
        target.dp.read_dp = Mock(return_value=0x90289 if case in {"lm20", "wrong_family"} else 0x201C0289)
        target.ap_is_enabled = lambda: "mass" in events
        target.mass_erase = lambda: events.append("mass") is None and case != "timeout"
        target.flush = lambda: events.append("flush")
        target.halt = lambda: events.append("halt")
        target.get_state = lambda: Target.State.HALTED
        session.notify = lambda event, source: events.append(event)
        if case == "cancel":
            ctx.cancel.set()
        target.init()

    monkeypatch.setattr(Session, "open", open_stub)
    monkeypatch.setattr(Session, "close", lambda session: events.append("close"))
    if case in {"locked", "lm20"}:
        backend.recover(config, ctx)
        assert events == ["mass", "flush", Target.Event.POST_RESET, "cores", "halt", "flush"]
        backend.disconnect()
    else:
        with pytest.raises(ToolError):
            backend.recover(config, ctx)
        assert events == (["mass", "close"] if case == "timeout" else ["close"])
    assert not backend.connected
    registry.resolve.assert_called_once_with("cmsisdap", "0")
