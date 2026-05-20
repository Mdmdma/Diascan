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
import shutil
from pathlib import Path

from nicegui import ui

from ...db import (
    DRIVER_PRESETS,
    apply_driver_preset,
    format_push,
    microsteps_per_revolution,
    microsteps_per_slot,
)
from ...transport import autodetect_arduino, list_arduino_ports
from ..renderer import render_group
from ..state import _sync_params_to_firmware, reopen_transport, state

log = logging.getLogger(__name__)

# The PlatformIO project lives at <repo-root>/firmware. We climb out of
# the installed package to find it. If the package were ever pip-installed
# system-wide, this would fail — but the dev launch uses `uv run python
# serve.py` from the repo root, so the path resolves.
_FIRMWARE_DIR = Path(__file__).resolve().parents[4] / "firmware"


PIN_MAP_TMC2208 = """
**Driver: TMC2208** (NEMA 17 via STEP/DIR).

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

PIN_MAP_ULN2003 = """
**Driver: ULN2003** (28BYJ-48 via four coil pins).

| Function | Arduino Uno pin | Notes |
|---|---|---|
| `IN1` | **D8** | ULN2003 input 1. |
| `IN2` | **D9** | ULN2003 input 2. |
| `IN3` | **D10** | ULN2003 input 3. |
| `IN4` | **D11** | ULN2003 input 4. |
| Status LED | **D13** | Logical driver-enable state (no hardware enable on this driver). |
| Hall sensor (reserved) | **D2** | Future homing input. Currently `INPUT_PULLUP`, ignored. |
| RX / TX | D0 / D1 | USB serial — **do not wire to anything**. |

The firmware constructs `AccelStepper` with the coil-sequence reorder
`HALF4WIRE(IN1, IN3, IN2, IN4)` that the 28BYJ-48 needs — don't try to
relabel pins on the board, the order is baked in.

**Power**: the ULN2003 driver board takes 5 V on its VCC/GND pins
(comes off the Arduino's 5 V rail for low-current use, or a separate
5 V supply if you want the motor to run faster). 28BYJ-48 draws
~200 mA at full step — fine off USB.

**Motor parameter defaults**: set *Motor full steps / rev* to **4076**
(half-step, what the firmware uses) and the reduction ratio to **1/1**
unless you have an external gearbox. *Microstepping* is ignored under
this driver — replies `ERR not supported (ULN2003)`.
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


def _refresh_port_choices() -> tuple[bool, bool]:
    """Update the serial.port parameter's choices list.

    Filtered to ports whose USB VID matches a known Arduino-or-clone
    bridge (see :data:`diascan.transport.KNOWN_USB_VIDS`); motherboard
    fake-serial entries like ``/dev/ttyS*`` are deliberately hidden.

    If ``serial.port`` is empty and exactly one Arduino-like port is
    detected, it is auto-selected silently — this is the "just plug it
    in and open the UI" case. Returns ``(forced_reset, auto_picked)``;
    the caller should reopen the transport when either is True.
    """
    assert state.params is not None
    from sqlmodel import Session

    from ...db import Parameter

    candidates = list_arduino_ports()
    devices_to_label: dict[str, str] = {c.device: c.label for c in candidates}
    # Empty option = stub mode. Always available.
    options = [""] + sorted(devices_to_label)
    forced_reset = False
    auto_picked = False
    with Session(state.params.engine) as s:
        row = s.get(Parameter, "serial.port")
        if row is None:
            return False, False
        row.choices_json = json.dumps(options)
        if row.value_text not in options:
            # Previously-selected device disappeared (unplugged, etc.).
            forced_reset = bool(row.value_text)
            row.value_text = ""
        # Silent auto-pick: empty selection + exactly one candidate.
        if row.value_text == "" and len(candidates) == 1:
            row.value_text = candidates[0].device
            auto_picked = True
        s.add(row)
        s.commit()
    # Stash labels for the dropdown render.
    state.extras["port_labels"] = devices_to_label
    if auto_picked:
        log.info("auto-selected serial port %s", candidates[0].device)
    return forced_reset, auto_picked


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
  // NiceGUI mounts elements over WebSocket after the body HTML loads —
  // the SVG might not be in the DOM yet when this is first called. Retry
  // up to 5 s, then give up.
  const tryBind = () => {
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
    console.log('[diascan] wheel bound at angle ' + state.currentAngle);
    return true;
  };
  if (tryBind()) return true;
  let tries = 0;
  const interval = setInterval(() => {
    if (tryBind() || ++tries > 50) {
      clearInterval(interval);
      if (tries > 50) console.warn('[diascan] wheel SVG never mounted');
    }
  }, 100);
  return false;
};

// Watchdog: independently of Python's one-shot `ui.timer(...,
// once=True)` init call, keep checking every 500 ms whether the SVG
// is in the DOM but unbound, and bind it if so. Idempotent because
// `svg.dataset.bound = '1'` short-circuits subsequent binds. This is
// what self-heals the wheel after NiceGUI hot-reload reconnects /
// tab switches / any other lifecycle event that drops the original
// timer-driven init.
if (!window.diascanWheelWatchdog) {
  window.diascanWheelWatchdog = setInterval(() => {
    const svg = document.getElementById('diascan-wheel');
    if (svg && !svg.dataset.bound) {
      window.initDiascanWheel(window.diascanWheelState.currentAngle);
    }
  }, 500);
}
</script>
"""


# Coalescing send-queue: the JS throttles to ~25 Hz, but the serial link
# may still be slower. Keep only the latest target; drop older ones.
_wheel_q: dict[str, object] = {"pending": False, "next": None}


def _safe_notify(message: str, *, type: str | None = None) -> None:
    """Wrap ui.notify so a stale-session call (parent slot deleted) is
    silently dropped instead of cascading exceptions."""
    try:
        ui.notify(message, type=type) if type else ui.notify(message)
    except Exception:  # noqa: BLE001
        log.debug("ui.notify dropped (stale session): %s", message)


async def _flush_wheel() -> None:
    """Drain the coalescing queue, sending MOVE for the latest target only.

    The transport-None check is *inside* the try so we always reach the
    finally and reset ``pending`` — earlier this returned early on
    ``state.transport is None``, leaving ``pending=True`` forever and
    silently jamming the wheel after any close/reopen cycle.
    """
    try:
        while _wheel_q["next"] is not None:
            target = _wheel_q["next"]
            _wheel_q["next"] = None
            assert isinstance(target, int)
            if state.transport is None:
                # Transient — autodetect or flash is mid-reopen. Drop this
                # target; the next drag event will set a fresh one.
                break
            await state.transport.move_to(target)
    except Exception as exc:  # noqa: BLE001
        log.warning("wheel move_to failed: %s", exc)
    finally:
        _wheel_q["pending"] = False


def _on_wheel_target(e) -> None:
    """Convert wheel angle (deg, cumulative) → absolute microsteps → MOVE.

    ``e.args`` arrives as whatever JS ``emitEvent`` sent. NiceGUI 3.x
    wraps single arguments in a list — so a JS-side
    ``emitEvent('wheel_target', deg)`` shows up here as ``[deg]``, not
    ``deg``. We unpack defensively to tolerate both shapes.
    """
    if state.params is None or state.transport is None:
        log.warning("wheel event dropped: state not initialised "
                    "(params=%s transport=%s)",
                    state.params is not None, state.transport is not None)
        return
    raw = e.args
    if isinstance(raw, (list, tuple)) and raw:
        raw = raw[0]
    try:
        angle_deg = float(raw)
    except (TypeError, ValueError):
        log.warning("wheel event dropped: cannot float() %r (e.args=%r)",
                    raw, e.args)
        return
    target = int(angle_deg / 360.0 * microsteps_per_revolution(state.params))
    log.info("wheel target %.1f° → %d µsteps", angle_deg, target)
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


def _transport_ready() -> bool:
    """Guard for handlers: returns False (with a toast) if no transport
    is currently usable. Replaces fragile `assert` statements that fired
    during the autodetect close/reopen window."""
    if state.params is None or state.transport is None:
        _safe_notify("transport not ready — try again in a moment", type="warning")
        return False
    return True


def _step_subdivision_factor() -> int:
    """Microsteps (TMC2208) or half-steps (ULN2003) per *full motor step*.

    The UI stores ``motion.step_target`` in **full motor steps** — a
    universal unit. The firmware itself works in whatever sub-step
    granularity its driver offers, so we multiply by this factor before
    sending the STEP command.
    """
    assert state.params is not None
    if state.params.get_value("driver.type") == "uln2003":
        return 2  # firmware drives 28BYJ-48 in half-step mode
    try:
        return int(state.params.get_value("driver.microstepping"))
    except (KeyError, ValueError):
        return 1


# Host-side gate: the firmware accepts only one STEP at a time and
# replies `ERR STEP already in flight` if a second one arrives before
# the first completes. Without this flag, a second click while the
# motor was still moving would write a colliding STEP, get an ERR
# queued, leave its own future hanging forever, and pollute the next
# POS? read so the first click's success toast turned into an error.
# The flag suppresses overlapping clicks at the source so the firmware
# never sees a collision.
_step_in_flight = False


async def _do_step() -> None:
    global _step_in_flight
    if _step_in_flight:
        _safe_notify(
            "step already in progress — wait for the motor to finish",
            type="warning",
        )
        return
    if not _transport_ready():
        return
    assert state.params is not None and state.transport is not None  # for type-checker
    # Direction inversion is applied firmware-side (DIR was pushed by the
    # renderer when the user toggled it). Do not pre-invert here, or the
    # two negates cancel out.
    full_steps = int(state.params.get_value("motion.step_target"))
    delta = full_steps * _step_subdivision_factor()
    _step_in_flight = True
    try:
        new_pos = await state.transport.step(delta)
    except Exception as exc:  # noqa: BLE001
        _safe_notify(f"step failed: {exc}", type="negative")
        return
    finally:
        _step_in_flight = False
    state.last_position = new_pos
    _safe_notify(
        f"step done; pos = {new_pos} (= {full_steps} full motor steps)"
        f"{_stub_suffix()}"
    )


async def _do_zero() -> None:
    if not _transport_ready():
        return
    assert state.params is not None and state.transport is not None
    try:
        pos = await state.transport.position()
        state.params.set("disk.slot0_offset", pos)
        await state.transport.zero()
    except Exception as exc:  # noqa: BLE001
        _safe_notify(f"zero failed: {exc}", type="negative")
        return
    state.last_position = 0
    _safe_notify(f"slot 0 set (previous absolute pos = {pos}){_stub_suffix()}")


async def _toggle_enable(e) -> None:
    if state.params is None:
        return
    state.params.set("driver.enable", e.value)
    if state.transport is None:
        _safe_notify("transport not ready", type="warning")
        return
    try:
        await state.transport.enable(bool(e.value))
    except Exception as exc:  # noqa: BLE001
        _safe_notify(f"enable failed: {exc}", type="negative")


async def _on_port_change(e) -> None:
    if state.params is None:
        return
    state.params.set("serial.port", e.value)
    await reopen_transport()
    mode = "stub" if state.transport is None or state.transport.is_stub else "serial"
    _safe_notify(f"transport: {mode}")


def _select_options() -> dict[str, str]:
    """Render the dropdown choices as {device_path: human_label}.

    NiceGUI's ``ui.select`` accepts a dict where keys are values and
    values are display labels. We use the device path as the value
    (matches what serial.port stores) and the friendly label for the
    display.
    """
    labels: dict[str, str] = state.extras.get("port_labels", {})  # type: ignore[assignment]
    options: dict[str, str] = {"": "(stub — no Arduino)"}
    for device, label in sorted(labels.items()):
        options[device] = label
    return options


async def _autodetect_clicked() -> None:
    """PING-probe candidates and select the first one that answers our firmware."""
    assert state.params is not None
    # Close the current transport so the probe can open the same port.
    from ..state import state as state_mod
    if state_mod.transport is not None and not state_mod.transport.is_stub:
        try:
            await state_mod.transport.close()
        except Exception:  # noqa: BLE001
            pass
        state_mod.transport = None
    found = await autodetect_arduino(probe=True)
    if found is None:
        candidates = list_arduino_ports()
        if not candidates:
            _safe_notify(
                "no Arduino-like USB device found — is it plugged in?",
                type="negative",
            )
        else:
            _safe_notify(
                f"{len(candidates)} candidate(s) but none answered PING — "
                "check firmware is flashed",
                type="warning",
            )
        # Reopen whatever the params still point at (probably nothing).
        await reopen_transport()
        return
    state.params.set("serial.port", found.device)
    await reopen_transport()
    _safe_notify(f"auto-detected {found.label}", type="positive")


async def _ping() -> None:
    if not _transport_ready():
        return
    assert state.transport is not None
    if state.transport.is_stub:
        _safe_notify(
            "no Arduino — stub responded. Select a serial port to ping a "
            "real device.",
            type="warning",
        )
        return
    try:
        reply = await state.transport.ping()
    except Exception as exc:  # noqa: BLE001
        _safe_notify(f"ping failed: {exc}", type="negative")
        return
    _safe_notify(f"ping → {reply}", type="positive")


async def _probe_driver() -> None:
    """Report TMC2208 UART status; only meaningful when UART mode is on."""
    if not _transport_ready():
        return
    assert state.transport is not None
    try:
        status = await state.transport.uart_status()
    except Exception as exc:  # noqa: BLE001
        _safe_notify(f"probe failed: {exc}", type="negative")
        return
    if status == 0:
        _safe_notify("UART mode is OFF — running in pin mode", type="info")
        return
    if status == 2:
        _safe_notify(
            "UART enabled but driver not responding — check D4 → 1 kΩ → "
            "PDN_UART wiring", type="negative",
        )
        return
    try:
        drv = await state.transport.driver_status()
    except Exception as exc:  # noqa: BLE001
        _safe_notify(f"UART OK; DRV? failed: {exc}", type="warning")
        return
    _safe_notify(f"UART OK — DRV_STATUS = 0x{drv:08X}", type="positive")


# ----------------------------------------------------- firmware flash dialog

def _resolve_pio() -> list[str] | None:
    """Return the argv prefix to run PlatformIO, or None if it's not installed.

    Tries the ``pio`` binary on PATH first; falls back to ``uv tool run
    platformio`` so a uv-installed PlatformIO that hasn't been added to
    PATH still works.
    """
    pio = shutil.which("pio") or shutil.which("platformio")
    if pio:
        return [pio]
    uv = shutil.which("uv")
    if uv:
        # `uv tool list` is cheap; check if platformio is installed.
        # We don't actually run it here because tool-run resolution is
        # async; we just trust uv to error helpfully if it isn't.
        return [uv, "tool", "run", "platformio"]
    return None


async def _flash_dialog() -> None:
    """Open a modal dialog that streams ``pio run -t upload`` output.

    Pre-flight: PlatformIO present, firmware directory exists. The
    confirmation lives in the dialog itself (Start button). On success
    the transport is reopened and a PING-probe confirms the firmware
    is responding.
    """
    if not _FIRMWARE_DIR.is_dir() or not (_FIRMWARE_DIR / "platformio.ini").is_file():
        _safe_notify(
            f"firmware/ not found at {_FIRMWARE_DIR}",
            type="negative",
        )
        return
    pio_argv = _resolve_pio()
    if pio_argv is None:
        with ui.dialog() as d, ui.card():
            ui.label("PlatformIO not installed").classes("text-lg font-medium")
            ui.markdown(
                "Run this once in a terminal, then click Flash firmware "
                "again:\n\n```sh\nuv tool install platformio\n```\n\n"
                "On first build PlatformIO will download the AVR-GCC "
                "toolchain (~100 MB) into `~/.platformio/`.",
            )
            ui.button("Close", on_click=d.close).props("flat")
        d.open()
        return

    # Pick the PlatformIO env from driver.type. The two envs build
    # distinct firmware binaries — flashing the wrong one means the chip
    # tries to drive nonexistent pins.
    assert state.params is not None
    driver_type = str(state.params.get_value("driver.type"))
    env_name = f"uno_{driver_type}"

    with ui.dialog() as dialog, ui.card().classes("w-[760px] max-w-full"):
        ui.label(f"Flash firmware  ·  env: {env_name}").classes(
            "text-lg font-medium"
        )
        ui.label(
            f"This will reset the Arduino and replace its current sketch "
            f"with the diascan firmware compiled for **{driver_type}** "
            "(matches the currently selected *Driver type*). The disk's "
            "slot-0 offset is lost for the duration of the reset. First "
            "build downloads the AVR toolchain (~100 MB) and may take "
            "several minutes; subsequent flashes are <5 s.",
        ).classes("text-xs text-gray-500")
        log_widget = (
            ui.log(max_lines=4000)
            .classes("w-full h-96 font-mono text-xs whitespace-pre")
        )
        status_label = ui.label("ready").classes("text-sm")
        with ui.row().classes("w-full justify-end gap-2"):
            close_btn = ui.button("Close", on_click=dialog.close).props("flat")
            start_btn = ui.button("Start", color="primary")

    async def _stream_pio() -> int:
        start_btn.disable()
        close_btn.disable()
        status_label.text = f"building + uploading {env_name}… (do not unplug)"
        log_widget.push(
            f"--- pio cmd: {' '.join(pio_argv)} run -e {env_name} -t upload"
        )
        log_widget.push(f"--- cwd:     {_FIRMWARE_DIR}")
        # Close transport so /dev/ttyACM0 is free for avrdude.
        if state.transport is not None and not state.transport.is_stub:
            try:
                await state.transport.close()
            except Exception:  # noqa: BLE001
                pass
            state.transport = None
            log_widget.push("--- transport closed; port released")
        try:
            proc = await asyncio.create_subprocess_exec(
                *pio_argv, "run", "-e", env_name, "-t", "upload",
                cwd=str(_FIRMWARE_DIR),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError as exc:
            log_widget.push(f"!!! could not start pio: {exc}")
            close_btn.enable()
            status_label.text = "failed to start"
            return -1
        assert proc.stdout is not None
        async for raw in proc.stdout:
            log_widget.push(raw.decode(errors="replace").rstrip("\n"))
        rc = await proc.wait()
        log_widget.push(f"--- pio exited with code {rc}")
        # Reopen transport whatever the result.
        await reopen_transport()
        if rc == 0:
            log_widget.push("--- transport reopened; running PING…")
            try:
                if state.transport is not None:
                    reply = await state.transport.ping()
                    log_widget.push(f"--- PING → {reply!r}")
                    if reply == "OK PONG":
                        status_label.text = "✓ flashed and verified"
                        _safe_notify("firmware flashed + verified", type="positive")
                    else:
                        status_label.text = "flashed; PING returned unexpected reply"
                else:
                    status_label.text = "flashed; transport not reopened"
            except Exception as exc:  # noqa: BLE001
                log_widget.push(f"--- PING failed: {exc}")
                status_label.text = "flashed; PING failed (check serial port)"
        else:
            status_label.text = f"✗ flash failed (exit {rc})"
            _safe_notify(f"flash failed (exit {rc})", type="negative")
        close_btn.enable()
        return rc

    start_btn.on_click(_stream_pio)
    dialog.open()


_did_initial_sync = False


def build() -> None:
    global _did_initial_sync
    assert state.params is not None
    forced_reset, auto_picked = _refresh_port_choices()
    if forced_reset or auto_picked:
        # Either the previous port disappeared, or we silently auto-picked
        # the one Arduino plugged in. Either way, refresh the transport
        # (which itself triggers the param sync).
        asyncio.create_task(reopen_transport())
    elif not _did_initial_sync:
        # state.init() opened the transport at module-import time, before
        # an event loop existed — so the sync couldn't fire there. Do it
        # now on the first page render so the firmware ends up matching
        # the DB even if no reopen happened.
        _did_initial_sync = True
        asyncio.create_task(_sync_params_to_firmware())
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
                opts = _select_options()
                port_select = ui.select(
                    options=opts, value=port_param.value_text, label="Serial port",
                    on_change=_on_port_change,
                ).classes("w-72")

                async def _rescan() -> None:
                    forced, picked = _refresh_port_choices()
                    refreshed = state.params.get("serial.port")
                    port_select.options = _select_options()
                    port_select.value = refreshed.value_text
                    port_select.update()
                    if forced or picked:
                        await reopen_transport()
                    if picked:
                        _safe_notify(
                            f"auto-selected {refreshed.value_text}",
                            type="positive",
                        )
                    else:
                        _safe_notify("ports rescanned")

                ui.button("Rescan", icon="refresh", on_click=_rescan)
                ui.button(
                    "Auto-detect", icon="auto_fix_high",
                    on_click=_autodetect_clicked,
                ).props("color=secondary")
                ui.button("Ping", icon="network_check", on_click=_ping)

            # --- Driver selector + flash button (a row of their own) ---
            # The Flash button compiles+uploads the env that matches the
            # selected Driver type, so the two controls live side-by-side
            # at the top of the page where the new-hardware workflow
            # naturally starts.
            with ui.row().classes("items-center gap-2"):
                async def _on_driver_type_change(e) -> None:
                    assert state.params is not None
                    state.params.set("driver.type", e.value)
                    _safe_notify(
                        f"driver type → {e.value}. Reloading page so the "
                        "pin map + parameter list match the new driver.",
                        type="info",
                    )
                    # Conditional sections (pin map, UART card, the
                    # visible_when filter on parameter rows) are decided
                    # at build() time, so a full page reload is required
                    # to swap them. ~300 ms lets the toast render first.
                    ui.run_javascript(
                        "setTimeout(() => window.location.reload(), 300);"
                    )

                ui.select(
                    options={"tmc2208": "TMC2208 (NEMA 17)",
                             "uln2003": "ULN2003 (28BYJ-48)"},
                    value=str(state.params.get_value("driver.type")),
                    label="Driver type",
                    on_change=_on_driver_type_change,
                ).classes("w-64")

                async def _apply_preset_clicked() -> None:
                    assert state.params is not None
                    dt = str(state.params.get_value("driver.type"))
                    n = apply_driver_preset(state.params, dt)
                    # The DB-only write doesn't reach the firmware on its
                    # own — push every preset entry that has a push_cmd
                    # so the chip ends up in sync with the new values
                    # (live max_speed/accel/microstepping/etc.).
                    pushed = 0
                    if state.transport is not None and not state.transport.is_stub:
                        for key in DRIVER_PRESETS.get(dt, {}):
                            try:
                                p = state.params.get(key)
                            except KeyError:
                                continue
                            if not p.push_cmd:
                                continue
                            try:
                                cmd = format_push(p, state.params.get_value(key))
                                if cmd is None:
                                    continue
                                await state.transport.send(cmd)
                                pushed += 1
                            except Exception as exc:  # noqa: BLE001
                                log.warning("preset push %s failed: %s",
                                            key, exc)
                    if n == 0:
                        _safe_notify(
                            f"defaults for {dt} already match current settings",
                            type="info",
                        )
                        return
                    _safe_notify(
                        f"reset {n} settings, pushed {pushed} to firmware "
                        "— page will reload",
                        type="positive",
                    )
                    ui.run_javascript(
                        "setTimeout(() => window.location.reload(), 400);"
                    )

                ui.button(
                    "Apply defaults", icon="restart_alt",
                    on_click=_apply_preset_clicked,
                ).props("flat").tooltip(
                    "Reset motor/disk/step-distance settings to the canonical "
                    "values for the selected driver so one Step press = 90°."
                )
                ui.button(
                    "Flash firmware", icon="memory",
                    on_click=_flash_dialog,
                ).props("color=accent")

            transport_label = ui.label().classes("text-sm text-gray-500")

            def _refresh_transport_label() -> None:
                # When NiceGUI tears the page down (page reload, browser
                # disconnect, hot-reload reconnect) old timer instances
                # may keep firing into deleted DOM slots. Swallow the
                # RuntimeError so the log isn't spammed every second.
                try:
                    mode = ("stub" if state.transport is None or state.transport.is_stub
                            else "serial")
                    transport_label.text = f"current transport: {mode}"
                except RuntimeError:
                    pass

            _refresh_transport_label()
            ui.timer(1.0, _refresh_transport_label)

        # --- Wiring guide --- (pin map depends on driver.type)
        driver_type = str(state.params.get_value("driver.type"))
        with ui.card().classes("w-full"):
            ui.label("Pin map").classes("text-lg font-medium")
            ui.markdown(
                PIN_MAP_ULN2003 if driver_type == "uln2003" else PIN_MAP_TMC2208
            )

        # --- TMC2208 UART setup help (only shown for TMC2208 build) ---
        if driver_type == "tmc2208":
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
                # Same guard as _refresh_transport_label — stale timer
                # callbacks from a previous page render must not throw.
                try:
                    pos_label.text = (
                        f"position: {state.last_position} µsteps · "
                        f"one slot ≈ {microsteps_per_slot(state.params)} µsteps"
                    )
                except RuntimeError:
                    pass

            _refresh_pos()
            ui.timer(0.5, _refresh_pos)

        # --- Auto-rendered parameter groups ---
        # `motion.step_target` is now stored in *full motor steps*
        # (universal unit), so no per-driver slider snap is needed —
        # `_do_step` multiplies by the subdivision factor before sending.
        #
        # The 28BYJ-48 + ULN2003 combo can't sustain step rates much
        # above ~2000 half-steps/s — the coil L/R time constant
        # (~0.83 ms) means there isn't enough time for current to ramp
        # up at each step, torque collapses, the rotor desynchronises
        # and the motor buzzes without turning. Cap the slider max so
        # the user can't accidentally crank it into missed-step
        # territory. Also clamp any pre-existing value above the cap
        # so a DB value from before this guard doesn't survive into the
        # firmware.
        overrides: dict[str, dict[str, object]] = {}
        if driver_type == "uln2003":
            # 28BYJ-48 starts missing steps around 2400 PPS half-step;
            # cap at 2300 to keep ~100 PPS / 4% headroom while still
            # using most of the motor's practical range.
            MAX_SPEED_ULN = 2300
            MAX_ACCEL_ULN = 23000       # 10× max_speed keeps ramps fast
            overrides["motion.max_speed"] = {"max": MAX_SPEED_ULN}
            overrides["motion.acceleration"] = {"max": MAX_ACCEL_ULN}
            for key, cap in (("motion.max_speed", MAX_SPEED_ULN),
                             ("motion.acceleration", MAX_ACCEL_ULN)):
                try:
                    current = int(state.params.get_value(key))
                except (KeyError, ValueError, TypeError):
                    continue
                if current > cap:
                    log.info("clamping %s %d → %d (ULN2003 driver cap)",
                             key, current, cap)
                    state.params.set(key, cap)
        render_group(
            state.params, "Arduino",
            exclude_keys={"driver.type"},
            overrides=overrides,
        )
