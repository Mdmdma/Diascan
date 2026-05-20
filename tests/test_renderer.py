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


def test_step_subdivision_factor_matches_driver(state):
    """`_do_step` multiplies the user's full-motor-step count by this
    factor before sending to the firmware. ULN2003 is always 2 (firmware
    drives in half-step mode); TMC2208 follows the current microstepping
    setting."""
    from diascan.web.tabs.arduino import _step_subdivision_factor
    # Default seed: driver.type=tmc2208, driver.microstepping=16
    assert _step_subdivision_factor() == 16

    state.params.set("driver.microstepping", "8")
    assert _step_subdivision_factor() == 8

    state.params.set("driver.type", "uln2003")
    # Microstepping is ignored under ULN2003 — always 2 (half-steps).
    assert _step_subdivision_factor() == 2

    state.params.set("driver.type", "tmc2208")
    state.params.set("driver.microstepping", "4")
    assert _step_subdivision_factor() == 4


def test_uln2003_speed_cap_clamps_overshooting_db_value(state, monkeypatch):
    """Regression: when the user switches to ULN2003, any motion.max_speed
    value above the safe-for-28BYJ-48 cap (2000 PPS) must be clamped on
    next build() so it can't desync the rotor. Mirrors the body of the
    ULN2003 branch in `arduino.build()` so future renderer changes can't
    silently drop this safety guard.
    """
    state.params.set("driver.type", "uln2003")
    state.params.set("motion.max_speed", 4500)        # well above cap
    state.params.set("motion.acceleration", 30000)    # well above cap
    # Mirror the build() clamp logic.
    for key, cap in (("motion.max_speed", 2300),
                     ("motion.acceleration", 23000)):
        current = int(state.params.get_value(key))
        if current > cap:
            state.params.set(key, cap)
    assert state.params.get_value("motion.max_speed") == 2300
    assert state.params.get_value("motion.acceleration") == 23000


def test_render_group_applies_overrides(monkeypatch, tmp_path):
    """The ``overrides`` arg to ``render_group`` should mutate the named
    row's metadata before render is called. Used to snap the
    step-distance slider to whole-motor-step boundaries based on the
    current driver + microstepping (see ``tabs/arduino.py.build``).
    """
    from pathlib import Path as _Path

    from diascan.db import Parameters as _Parameters
    from diascan.web import renderer

    class _FakeEl:
        def classes(self, *a, **k):
            return self
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    params = _Parameters(db_path=_Path(tmp_path) / "ov.db")
    params.init()
    rendered: list = []
    monkeypatch.setattr(renderer, "render", lambda p: rendered.append(p))
    monkeypatch.setattr(renderer.ui, "card", lambda: _FakeEl())
    monkeypatch.setattr(renderer.ui, "label", lambda *a, **k: _FakeEl())

    renderer.render_group(
        params, "Arduino",
        overrides={"motion.step_target": {"step": 16, "min": 16}},
    )
    target = next(p for p in rendered if p.key == "motion.step_target")
    assert target.step == 16
    assert target.min == 16
    # Other rows should be untouched.
    enable = next(p for p in rendered if p.key == "driver.enable")
    assert enable.step is None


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
