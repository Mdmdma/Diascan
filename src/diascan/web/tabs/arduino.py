"""Arduino tab — pin map, port selection, manual setup controls.

Most settings (microstepping, max speed, acceleration, …) are rendered
automatically from the Parameter table by ``render_group``. This module
adds the bits that are *not* simple parameter rows: the wiring guide,
the port dropdown with rescan, and the action buttons (enable / mark
zero / step).
"""
from __future__ import annotations

import asyncio
import json
import logging

from nicegui import ui
from serial.tools import list_ports

from ...db import microsteps_per_revolution, microsteps_per_slot
from ..renderer import render_group
from ..state import reopen_transport, state

log = logging.getLogger(__name__)


PIN_MAP_MD = """
| Function | Arduino Uno pin | Notes |
|---|---|---|
| `STEP` | **D9** | Pulse to TMC2208 STEP. |
| `DIR`  | **D8** | TMC2208 DIR. |
| `EN`   | **D7** | Active **LOW** — driver enabled when pin = 0. |
| `MS1`  | **D5** | Microstep select (pin mode). |
| `MS2`  | **D6** | Microstep select (pin mode). |
| `PDN_UART` | **D4** | TMC2208 UART, **optional** — wire through a 1 kΩ resistor. |
| Status LED | **D13** | On-board; mirrors driver enable. |
| Hall sensor (reserved) | **D2** | Future homing input. Currently `INPUT_PULLUP`, ignored. |
| RX / TX | D0 / D1 | USB serial — **do not wire to anything**. |

**TMC2208 microstep table** (pin mode, MS1 / MS2):
`L L → 1/8`, `H L → 1/2`, `L H → 1/4`, `H H → 1/16`.
1/32, 1/64, 1/128, 1/256 require **UART mode** (see card below).

**Power**: TMC2208 VMOT needs 12 V (with the 100 µF bulk cap fitted near
the driver). In **pin mode** set the driver's Vref to ~0.7 V for a NEMA 17
around 1 A RMS phase current. In **UART mode** the Vref pot is ignored —
current is set via the *Motor RMS current* slider. Do not plug or unplug
the motor while the driver is powered.
"""

UART_SETUP_MD = """
TMC2208 **UART mode** is an optional alternative to MS1/MS2 pin-mode. With
it you get software-configurable microstepping up to 1/256, programmable
motor current (replaces the Vref trim pot), StealthChop ↔ SpreadCycle
switching at runtime, and live driver-status read-back.

Pin mode keeps working unchanged if you do nothing here.

### Hardware setup

1. Locate the **PDN/UART** pad on your SilentStepStick TMC2208 — it's the
   through-hole on the *EN* side of the board, second pin from the corner.
2. **SilentStepStick v1.x only:** cut the small bridge labeled `PDN` on the
   back of the driver. v3.x boards already have a series resistor and do
   **not** need cutting — check the silkscreen.
3. Wire **Arduino D4 → 1 kΩ resistor → TMC2208 PDN_UART**. The resistor is
   required because the Arduino and the driver share the same wire
   (half-duplex single-wire UART).
4. Leave MS1/MS2 wired as before — they still set the chip's UART address
   at boot (both LOW = address 0, which is what the firmware expects).

### Software activation

1. Flash the firmware: `cd firmware && pio run -t upload`.
2. Toggle **TMC2208 UART mode** below.
3. Press **Probe driver** — you should see `UART OK` and a non-zero
   driver-status value. A `timeout` here means the wire isn't reaching the
   driver; double-check the 1 kΩ resistor and the cut bridge on v1.x boards.
4. Set **Motor RMS current** to match your stepper's rated current (often
   stamped on the motor). Start conservatively — 500 mA is safe for any
   NEMA 17. Raise it only if the disk skips steps.
5. **StealthChop** (default on) is silent; turn it off for higher torque at
   speed if you ever need it. **Idle current** drops holding torque at
   standstill — 30–50 % reduces heat without slipping for a balanced 4-slot
   disk.
"""


def _refresh_port_choices() -> bool:
    """Update the serial.port parameter's choices list from list_ports.

    Returns True if the previously-selected port was forced to ``""``
    (it disappeared from the system) — in which case the caller should
    reopen the transport so it isn't pointing at a dead handle.
    """
    assert state.params is not None
    from sqlmodel import Session

    from ...db import Parameter

    detected = [p.device for p in list_ports.comports()]
    # Always keep an explicit empty option for "stub mode".
    options = [""] + sorted(set(detected))
    forced_reset = False
    with Session(state.params.engine) as s:
        row = s.get(Parameter, "serial.port")
        if row is None:
            return False
        row.choices_json = json.dumps(options)
        if row.value_text not in options:
            forced_reset = bool(row.value_text)  # was set, now cleared
            row.value_text = ""
        s.add(row)
        s.commit()
    return forced_reset


def _stub_suffix() -> str:
    return " (stub — no Arduino connected)" if state.transport and state.transport.is_stub else ""


# --------------------------------------------------------------- wheel widget

WHEEL_SVG = """
<div style="display:flex; justify-content:center; padding:8px 0;">
  <svg id="diascan-wheel" viewBox="-110 -120 220 230"
       style="width:260px; height:270px; cursor:grab; touch-action:none;
              user-select:none;"
       xmlns="http://www.w3.org/2000/svg">
    <polygon points="0,-105 -8,-118 8,-118" fill="#d9c79a"/>
    <text x="0" y="-122" text-anchor="middle" fill="#888"
          font-size="9" font-family="sans-serif">camera</text>
    <circle cx="0" cy="0" r="100" fill="#0e1118" stroke="#2a2f44" stroke-width="2"/>
    <g id="diascan-wheel-rotor" transform="rotate(0)">
      <circle cx="0" cy="0" r="90" fill="none" stroke="#3b4368" stroke-width="2"/>
      <g fill="#1a2238" stroke="#8aa0d0" stroke-width="2">
        <rect x="-16" y="-86" width="32" height="22" rx="3"/>
        <rect x="64" y="-11" width="22" height="22" rx="3"/>
        <rect x="-16" y="64" width="32" height="22" rx="3"/>
        <rect x="-86" y="-11" width="22" height="22" rx="3"/>
      </g>
      <polygon points="0,-100 -5,-92 5,-92" fill="#ffcc88"/>
      <text x="0" y="-50" text-anchor="middle" fill="#8aa0d0"
            font-size="9" font-family="sans-serif">0</text>
      <text x="50" y="3" text-anchor="middle" fill="#586280"
            font-size="9" font-family="sans-serif">1</text>
      <text x="0" y="50" text-anchor="middle" fill="#586280"
            font-size="9" font-family="sans-serif">2</text>
      <text x="-50" y="3" text-anchor="middle" fill="#586280"
            font-size="9" font-family="sans-serif">3</text>
    </g>
    <circle cx="0" cy="0" r="3" fill="#5a6a90"/>
  </svg>
</div>
"""

# Note: ``ui.html`` strips ``<script>`` tags from the inner HTML it
# accepts, so the JS below has to be injected via ``ui.add_body_html``
# (page-scoped) rather than inlined alongside the SVG. To prevent the
# ``initDiascanWheel`` call from racing the script-tag parse, the page
# builder defers the init using ``ui.timer(..., once=True)``.

# Client-side drag math. Loaded once per page via ui.add_body_html().
# `emitEvent` is NiceGUI's JS → Python bridge; the Python side subscribes
# via `ui.on("wheel_target", _on_wheel_target)`. The init function is
# exposed on `window` so the page builder can seed the starting angle
# (from the firmware's reported position) once the SVG is mounted.
WHEEL_JS = """
<script>
window.diascanWheelState = window.diascanWheelState || {currentAngle: 0};
window.initDiascanWheel = function(initialAngleDeg) {
  const svg = document.getElementById('diascan-wheel');
  if (!svg) return false;
  const rotor = document.getElementById('diascan-wheel-rotor');
  const state = window.diascanWheelState;
  state.currentAngle = initialAngleDeg || 0;
  rotor.setAttribute('transform', 'rotate(' + state.currentAngle + ')');
  if (svg.dataset.bound) return true;  // listeners already wired
  svg.dataset.bound = '1';
  let dragging = false, lastMouseAngle = 0, lastEmit = 0;
  const EMIT_INTERVAL = 40;
  const angleAt = (e) => {
    const r = svg.getBoundingClientRect();
    return Math.atan2(e.clientY - (r.top + r.height/2),
                      e.clientX - (r.left + r.width/2)) * 180 / Math.PI;
  };
  const setRotation = (a) => rotor.setAttribute('transform', 'rotate(' + a + ')');
  svg.addEventListener('pointerdown', (e) => {
    dragging = true;
    svg.setPointerCapture(e.pointerId);
    svg.style.cursor = 'grabbing';
    lastMouseAngle = angleAt(e);
    e.preventDefault();
  });
  svg.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    const a = angleAt(e);
    let d = a - lastMouseAngle;
    if (d >  180) d -= 360;
    if (d < -180) d += 360;
    state.currentAngle += d;
    lastMouseAngle = a;
    setRotation(state.currentAngle);
    const now = performance.now();
    if (now - lastEmit > EMIT_INTERVAL) {
      lastEmit = now;
      emitEvent('wheel_target', state.currentAngle);
    }
  });
  const release = (e) => {
    if (!dragging) return;
    dragging = false;
    svg.releasePointerCapture(e.pointerId);
    svg.style.cursor = 'grab';
    emitEvent('wheel_target', state.currentAngle);
  };
  svg.addEventListener('pointerup', release);
  svg.addEventListener('pointercancel', release);
  return true;
};
</script>
"""


# Coalescing send-queue: the JS throttles to ~25 Hz, but the serial link
# may still be slower. Keep only the latest target; drop older ones.
_wheel_q: dict[str, object] = {"pending": False, "next": None}


async def _flush_wheel() -> None:
    assert state.transport is not None
    try:
        while _wheel_q["next"] is not None:
            target = _wheel_q["next"]
            _wheel_q["next"] = None
            assert isinstance(target, int)
            await state.transport.move_to(target)
    except Exception as exc:  # noqa: BLE001
        log.warning("wheel move_to failed: %s", exc)
    finally:
        _wheel_q["pending"] = False


def _on_wheel_target(e) -> None:
    """Convert wheel angle (deg, cumulative) → absolute microsteps → MOVE."""
    if state.params is None or state.transport is None:
        return
    try:
        angle_deg = float(e.args)
    except (TypeError, ValueError):
        return
    target = int(angle_deg / 360.0 * microsteps_per_revolution(state.params))
    state.last_position = target
    _wheel_q["next"] = target
    if not _wheel_q["pending"]:
        _wheel_q["pending"] = True
        asyncio.create_task(_flush_wheel())


_wheel_handler_registered = False


def _ensure_wheel_handler() -> None:
    """Subscribe to JS `emitEvent('wheel_target', deg)` calls, once per process.

    Registration has to happen inside a page handler (NiceGUI forbids
    UI hooks at module top level when running in multi-page mode), but
    we still only want one handler per process — extra calls would
    multiply the work per drag.
    """
    global _wheel_handler_registered
    if _wheel_handler_registered:
        return
    ui.on("wheel_target", _on_wheel_target)
    _wheel_handler_registered = True


async def _do_step() -> None:
    assert state.params is not None and state.transport is not None
    # Direction inversion is applied firmware-side (DIR was pushed by the
    # renderer when the user toggled it). Do not pre-invert here, or the
    # two negates cancel out.
    delta = int(state.params.get_value("motion.step_target"))
    try:
        new_pos = await state.transport.step(delta)
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"step failed: {exc}", type="negative")
        return
    state.last_position = new_pos
    ui.notify(f"step done; pos = {new_pos}{_stub_suffix()}")


async def _do_zero() -> None:
    assert state.params is not None and state.transport is not None
    try:
        pos = await state.transport.position()
        state.params.set("disk.slot0_offset", pos)
        await state.transport.zero()
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"zero failed: {exc}", type="negative")
        return
    state.last_position = 0
    ui.notify(f"slot 0 set (previous absolute pos = {pos}){_stub_suffix()}")


async def _toggle_enable(e) -> None:
    assert state.params is not None and state.transport is not None
    state.params.set("driver.enable", e.value)
    try:
        await state.transport.enable(bool(e.value))
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"enable failed: {exc}", type="negative")


async def _on_port_change(e) -> None:
    assert state.params is not None
    state.params.set("serial.port", e.value)
    await reopen_transport()
    mode = "stub" if state.transport is None or state.transport.is_stub else "serial"
    ui.notify(f"transport: {mode}")


async def _ping() -> None:
    assert state.transport is not None
    if state.transport.is_stub:
        ui.notify(
            "no Arduino — stub responded. Select a serial port to ping a "
            "real device.",
            type="warning",
        )
        return
    try:
        reply = await state.transport.ping()
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"ping failed: {exc}", type="negative")
        return
    ui.notify(f"ping → {reply}", type="positive")


async def _probe_driver() -> None:
    """Report TMC2208 UART status; only meaningful when UART mode is on."""
    assert state.transport is not None
    try:
        status = await state.transport.uart_status()
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"probe failed: {exc}", type="negative")
        return
    if status == 0:
        ui.notify("UART mode is OFF — running in pin mode", type="info")
        return
    if status == 2:
        ui.notify(
            "UART enabled but driver not responding — check D4 → 1 kΩ → "
            "PDN_UART wiring", type="negative",
        )
        return
    try:
        drv = await state.transport.driver_status()
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"UART OK; DRV? failed: {exc}", type="warning")
        return
    ui.notify(f"UART OK — DRV_STATUS = 0x{drv:08X}", type="positive")


def build() -> None:
    assert state.params is not None
    if _refresh_port_choices():
        # The previously-selected port vanished. Drop into stub mode.
        asyncio.create_task(reopen_transport())
    _ensure_wheel_handler()

    with ui.column().classes("w-full gap-4"):
        ui.label("Arduino setup").classes("text-2xl font-semibold")

        # --- Jog wheel (interactive disk preview) ---
        with ui.card().classes("w-full"):
            ui.label("Jog wheel").classes("text-lg font-medium")
            ui.label(
                "Click and drag the wheel — the disk mirrors the rotation "
                "live. Useful for finding slot 0 by eye."
            ).classes("text-xs text-gray-500")
            ui.html(WHEEL_SVG)
            # The drag-and-emit JS goes via add_body_html because ui.html
            # strips <script> tags. The init call below seeds the wheel
            # angle from the firmware's current position so the first
            # grab doesn't snap back to zero.
            ui.add_body_html(WHEEL_JS)
            mspr = max(1, microsteps_per_revolution(state.params))
            initial_deg = (state.last_position % mspr) / mspr * 360.0
            # Defer the init by one tick so the <script> tag from
            # add_body_html has been parsed and `window.initDiascanWheel`
            # is defined. The JS itself is also idempotent against a
            # double-init, so a slight race here is harmless.
            ui.timer(
                0.1,
                lambda: ui.run_javascript(
                    f"window.initDiascanWheel && window.initDiascanWheel({initial_deg});"
                ),
                once=True,
            )

        # --- Connection ---
        with ui.card().classes("w-full"):
            ui.label("Connection").classes("text-lg font-medium")
            port_row = ui.row().classes("items-center gap-2")
            with port_row:
                port_param = state.params.get("serial.port")
                opts = json.loads(port_param.choices_json or '[""]')
                port_select = ui.select(
                    options=opts, value=port_param.value_text, label="Serial port",
                    on_change=_on_port_change,
                ).classes("w-64")

                def _rescan() -> None:
                    _refresh_port_choices()
                    refreshed = state.params.get("serial.port")
                    port_select.options = json.loads(refreshed.choices_json or '[""]')
                    port_select.update()
                    ui.notify("ports rescanned")

                ui.button("Rescan", icon="refresh", on_click=_rescan)
                ui.button("Ping", icon="network_check", on_click=_ping)

            transport_label = ui.label().classes("text-sm text-gray-500")

            def _refresh_transport_label() -> None:
                mode = ("stub" if state.transport is None or state.transport.is_stub
                        else "serial")
                transport_label.text = f"current transport: {mode}"

            _refresh_transport_label()
            ui.timer(1.0, _refresh_transport_label)

        # --- Wiring guide ---
        with ui.card().classes("w-full"):
            ui.label("Pin map").classes("text-lg font-medium")
            ui.markdown(PIN_MAP_MD)

        # --- TMC2208 UART setup help (collapsible; optional feature) ---
        with ui.card().classes("w-full"):
            with ui.expansion(
                "TMC2208 UART mode — optional setup",
                icon="cable",
            ).classes("w-full"):
                ui.markdown(UART_SETUP_MD)
                with ui.row().classes("items-center gap-2"):
                    ui.button(
                        "Probe driver", icon="health_and_safety",
                        on_click=_probe_driver,
                    )
                    ui.label(
                        "Toggle 'TMC2208 UART mode' below before probing."
                    ).classes("text-xs text-gray-500")

        # --- Manual controls ---
        with ui.card().classes("w-full"):
            ui.label("Manual control").classes("text-lg font-medium")

            with ui.row().classes("items-center gap-4"):
                enable_param = state.params.get("driver.enable")
                ui.switch(
                    text="Driver enabled",
                    value=enable_param.value_text == "true",
                    on_change=_toggle_enable,
                )
                ui.button("Step", icon="play_arrow", on_click=_do_step) \
                    .props("color=primary")
                ui.button("Mark current as slot 0", icon="gps_fixed",
                          on_click=_do_zero)

            pos_label = ui.label().classes("font-mono text-sm")

            def _refresh_pos() -> None:
                pos_label.text = (
                    f"position: {state.last_position} µsteps · "
                    f"one slot ≈ {microsteps_per_slot(state.params)} µsteps"
                )

            _refresh_pos()
            ui.timer(0.5, _refresh_pos)

        # --- Auto-rendered parameter groups ---
        # Everything else (Mechanics, Driver microstepping, Motion sliders, …)
        # comes from the DB. Adding a row appears here on next page load.
        render_group(state.params, "Arduino")
