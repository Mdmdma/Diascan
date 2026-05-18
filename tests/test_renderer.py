"""Tests for the parameter-driven renderer's change-handler logic.

The renderer's UI-building side is hard to unit-test without spinning
up NiceGUI; the *behavioural* side (validate → persist → push, in that
order, with the right toast for each failure mode) is straightforward
to test by stubbing :mod:`nicegui.ui` and the global state.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from diascan.db import Parameters, ParamType
from diascan.transport import StubTransport


class _RaisingStubTransport(StubTransport):
    """Stub that mimics a serial port that has gone away mid-session."""

    def __init__(self) -> None:
        super().__init__()
        self.raise_next = False

    async def send(self, cmd: str) -> str:
        if self.raise_next:
            self.raise_next = False
            raise ConnectionResetError("transport closed")
        return await super().send(cmd)


@pytest.fixture
def fake_ui(monkeypatch):
    """Replace ``nicegui.ui.notify`` with a list-collecting fake."""
    notifications: list[tuple[str, str | None]] = []

    def fake_notify(msg, *, type=None, **kwargs):  # noqa: A002
        notifications.append((msg, type))

    from diascan.web import renderer
    monkeypatch.setattr(renderer.ui, "notify", fake_notify)
    return notifications


@pytest.fixture
def state(tmp_path: Path, monkeypatch):
    """Build a minimal state.state with a real Parameters and a stub."""
    params = Parameters(db_path=tmp_path / "renderer.db")
    params.init()
    transport = _RaisingStubTransport()
    from diascan.web import state as state_mod
    monkeypatch.setattr(state_mod.state, "params", params)
    monkeypatch.setattr(state_mod.state, "transport", transport)
    return state_mod.state


@pytest.mark.asyncio
async def test_on_change_persists_and_pushes_on_happy_path(state, fake_ui):
    from diascan.web.renderer import _on_change
    p = state.params.get("motion.max_speed")
    await _on_change(p, 1500)
    assert state.params.get_value("motion.max_speed") == 1500
    # No toast on success.
    assert fake_ui == []


@pytest.mark.asyncio
async def test_on_change_rejects_unsafe_value_before_persist(state, fake_ui):
    """Regression: previously the DB was written before format_push ran,
    so a value that format_push rejected (newline injection) would
    persist anyway. Now: refuse, DB stays at the prior value."""
    from diascan.web.renderer import _on_change
    p = state.params.get("driver.microstepping")
    original = state.params.get_value("driver.microstepping")
    await _on_change(p, "16\nEN 0")
    assert state.params.get_value("driver.microstepping") == original
    assert any("unsafe value" in msg for msg, _ in fake_ui)
    assert all(kind == "negative" for _, kind in fake_ui)


@pytest.mark.asyncio
async def test_on_change_warns_when_transport_send_fails(state, fake_ui):
    """The DB write succeeds; the firmware push fails. The toast should
    be a *warning* — saved locally but hardware did not ack — not a
    plain negative error."""
    from diascan.web.renderer import _on_change
    p = state.params.get("driver.enable")
    state.transport.raise_next = True  # next send() will throw
    await _on_change(p, True)
    assert state.params.get_value("driver.enable") is True
    assert any("did not ack" in msg for msg, _ in fake_ui)
    assert any(kind == "warning" for _, kind in fake_ui)


@pytest.mark.asyncio
async def test_on_change_clamps_to_min_max(state, fake_ui):
    """Parameters.set clamps numeric values to row.min / row.max so
    non-slider callers can't write garbage like den=0."""
    from diascan.web.renderer import _on_change
    p = state.params.get("drive.reduction_denom")  # min=1, max=200
    await _on_change(p, 0)
    assert state.params.get_value("drive.reduction_denom") == 1
    await _on_change(p, 9999)
    assert state.params.get_value("drive.reduction_denom") == 200


def test_int_rounding_pins_bankers_semantics():
    """Pin Python's half-to-even rounding so a future "fix" to half-up
    doesn't silently change motion behaviour. ``int(round(0.5)) == 0``
    because 0 is the nearest even integer to 0.5."""
    from diascan.db import Parameter, coerce
    p = Parameter(key="x", label="x", type=ParamType.INT, value_text="0")
    assert coerce(p, "0.5") == 0     # rounds to nearest even
    assert coerce(p, "1.5") == 2
    assert coerce(p, "2.5") == 2
    assert coerce(p, "-0.5") == 0
    assert coerce(p, "-1.5") == -2
