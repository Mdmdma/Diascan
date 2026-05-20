# `firmware/` — Arduino firmware

PlatformIO project. Drives the slide transport mechanism (advance) and the sorter.

## Responsibilities

- Listen on USB serial for the wire protocol defined in [`src/diascan/transport/CLAUDE.md`](../src/diascan/transport/CLAUDE.md). **The two sides must change together.**
- Drive the stepper(s) for slide advance.
- Drive the sorter actuator (servo? second stepper? solenoid gate? — TBD).
- Read end-stops / homing switches.
- Report jams and other faults via `ERR <msg>` responses.

## What firmware does *not* do

- Decide *which* sort bin a slide goes to. That's a host-side decision sent as `SORT <bin>`.
- Trigger the camera. Capture is host-driven over USB tether via the Sony SDK; the Arduino is not in the shutter path.
- Time exposures. The host owns timing.

## Target board

**Arduino Uno.** ATmega328P, 32 KB flash, 2 KB SRAM, single hardware UART shared with USB serial.

Constraints the rest of the firmware design must respect:

- **2 KB SRAM is tight.** No `String` class for protocol parsing; use fixed-size `char` buffers. No JSON-encoded `STAT` responses — switch to a compact key=value form if needed.
- **Single hardware UART.** The same UART carries host commands and any debug logging. Either gate debug behind a build flag, or send debug as lines beginning with `#` so the host parser can ignore them.
- **No native USB.** Serial goes through the ATmega16U2 bridge at 115200 baud — solid up to that rate, don't push higher without testing.
- **No floating-point hardware.** Keep motion math in integers (steps, not millimetres) wherever possible.
- **PlatformIO `board = uno`** in `platformio.ini` when the project is created.

## Current scope (setup phase)

Two interchangeable driver/motor pairings, selected at compile time via PlatformIO build envs:

| Env | Driver | Motor | Notes |
|---|---|---|---|
| `uno_tmc2208` (default) | TMC2208 (Pololu/SilentStepStick) | NEMA 17 | STEP/DIR/EN/MS1/MS2 + optional UART mode for 1/256 microstepping and programmable current. |
| `uno_uln2003` | ULN2003 | 28BYJ-48 | Four-coil unipolar drive via IN1–IN4 in half-step mode (4076 steps/output-rev). No microstepping, no driver-enable line, no current sense. |

Slides gravity-feed into a 4-slot disk; the slot in front of the camera is found visually (no homing sensor yet). The firmware exposes the setup sub-protocol documented in [`src/diascan/transport/CLAUDE.md`](../src/diascan/transport/CLAUDE.md). The protocol is **identical** across both builds; commands that don't apply to the active driver reply `ERR not supported (...)`.

The host-side `driver.type` parameter (`tmc2208` / `uln2003`) selects which env the *Flash firmware* button uploads. One firmware on the chip at a time.

## Pin map — `uno_tmc2208`

| Function | Pin | Notes |
|---|---|---|
| `STEP` | **D9** | AccelStepper toggles this. |
| `DIR`  | **D8** | |
| `EN`   | **D7** | TMC2208 EN is **active LOW** — drive LOW to enable. |
| `MS1`  | **D5** | Microstep select (pin mode). |
| `MS2`  | **D6** | Microstep select (pin mode). |
| `PDN_UART` | **D4** | TMC2208 UART line, single-wire half-duplex. **Optional.** |
| Status LED | **D13** | Mirrors driver-enable state. |
| Hall sensor (reserved) | **D2** | `INPUT_PULLUP`; ignored today. INT0-capable, kept for future homing. |
| `RX` / `TX` | D0 / D1 | USB serial — do not wire externally. |

**TMC2208 microstep table** (pin mode, `MS1` / `MS2`): `L L → 1/8`, `H L → 1/2`, `L H → 1/4`, `H H → 1/16`. 1/32, 1/64, 1/128, 1/256 require UART mode (see below).

D3, D10–D12 are left free for sorter actuators, end-stops, or future axes.

## Pin map — `uno_uln2003`

| Function | Pin | Notes |
|---|---|---|
| `IN1` | **D8** | ULN2003 input 1. |
| `IN2` | **D9** | ULN2003 input 2. |
| `IN3` | **D10** | ULN2003 input 3. |
| `IN4` | **D11** | ULN2003 input 4. |
| Status LED | **D13** | Logical driver-enable state only — ULN2003 has no hardware enable. |
| Hall sensor (reserved) | **D2** | As above. |
| `RX` / `TX` | D0 / D1 | USB serial. |

`AccelStepper` is constructed with the coil-sequence reorder `HALF4WIRE(IN1, IN3, IN2, IN4)` — not the literal IN1..IN4 order. The 28BYJ-48's stator wiring needs this twist; without it the motor just buzzes and doesn't turn. Don't change the constructor argument order without testing direction on a real motor.

In this build `D4`, `D5`, `D6`, `D7` are unused. `MS`/`UART`/`UART?`/`CUR`/`IHOLD`/`STEALTH`/`DRV?` reply `ERR not supported (ULN2003)`.

`EN` *is* meaningful — there's no hardware enable line, so the firmware reinterprets it as "energise / de-energise the coils" via AccelStepper's `enableOutputs()` / `disableOutputs()`. `EN 0` drives all four IN pins LOW (every breakout-board LED goes out) and puts AccelStepper into INPUT mode so `stepper.run()` becomes a no-op until `EN 1`. Without this the 28BYJ-48 holds the last position with continuous current through one coil — wasted heat for a gravity-loaded disk that the gearbox holds in place on its own.

## TMC2208 UART mode (optional)

UART mode is an opt-in alternative to MS1/MS2. It is **off by default** — the firmware boots in pin mode and existing wiring keeps working. Enable it from the web UI (`driver.uart_mode = true` → firmware command `UART 1`).

What UART buys you:

- Software microstepping up to **1/256** (vs. 1/16 cap in pin mode).
- Programmable **RMS current** via the IRUN register — the Vref pot is no longer the source of truth.
- **StealthChop2 ↔ SpreadCycle** at runtime.
- **Idle-current reduction** (IHOLD register), drops holding torque at standstill to reduce heat.
- Read-back of **DRV_STATUS** for over-temp / open-load detection.

### Hardware setup

1. Locate the **PDN/UART** pad on the SilentStepStick TMC2208 (EN side of the board).
2. **SilentStepStick v1.x only**: cut the small `PDN` bridge on the back of the driver. v3.x boards already include a series resistor — check the silkscreen, no cut needed.
3. Wire **Arduino D4 → 1 kΩ resistor → TMC2208 PDN_UART**. The resistor is mandatory because TX and RX share the same wire.
4. Leave MS1/MS2 connected to D5/D6 as before — they also set the chip's UART address at boot (both LOW → address `0b00`, which the firmware uses).

### Firmware path

`TMCStepper` (teemuatlut, v0.7.x) is the host library. The driver is constructed in single-wire mode:

```cpp
TMC2208Stepper driver(PIN_TMC_UART, PIN_TMC_UART, R_SENSE);  // R_SENSE = 0.11
```

On `UART 1` the firmware calls `driver.begin()`, sets sane defaults (500 mA RMS, 1/16, StealthChop, 50 % IHOLD) and probes `driver.test_connection()`. A failure rolls `uart_mode` back to false and replies `ERR UART probe failed` so the host can tell the difference between "not wired" and "wired but misbehaving".

`MS` in UART mode dispatches to `driver.microsteps(n)` and accepts the full 1, 2, 4, 8, 16, 32, 64, 128, 256 range. `MS` in pin mode still accepts 2/4/8/16 and replies `ERR microstep needs UART mode` for the rest.

## Decisions

- **Arduino Uno is fixed**, not a placeholder. If we outgrow it (more axes, faster steppers, live debug), the next step is an Uno R4 Minima for the bigger SRAM/flash — but only if a concrete need appears.
- **PlatformIO over Arduino IDE**: real dependency management, unit-testable, scriptable from CI.
- **ASCII line protocol**, not binary: debuggable with any serial monitor; latency is irrelevant for a slide scanner.
- **No autonomous behavior**: the firmware never advances or sorts on its own. Every motion is host-commanded. Keeps the system deterministic and the failure surface small.
- **Stepper driver: TMC2208** (user-supplied). Quiet at low microstep counts; MS1/MS2 driven from Arduino pins so the host can change microstepping at runtime. UART mode is available as an opt-in alternative for finer microstepping, programmable current, and StealthChop/SpreadCycle selection — see the *TMC2208 UART mode* section above.
- **AccelStepper** (waspinator) over FastAccelStepper. Per-slot moves take well under a second; AccelStepper's `setMaxSpeed` / `setAcceleration` are picked up on the *next* `run()` tick, which is exactly what enables live `RT_SPD` / `RT_ACC` tuning *during* a `STEP`.
- **Sequence-numbered `STEP`**: long-running `STEP <delta> <id>` replies `OK <id>` only after the move completes. Short commands (`EN`, `MS`, `SPD`, `ACC`, `RT_SPD`, `RT_ACC`, `DIR`, `ZERO`, `POS?`, `PING`, `MOVE`) reply immediately. This is what lets the host adjust acceleration mid-step.
- **`MOVE` is the jog primitive**: absolute-position target via `stepper.moveTo(target)`. The firmware replies `OK` immediately; motion continues asynchronously, and AccelStepper transparently re-targets without restarting the ramp when the next `MOVE` arrives. If a `STEP` was in flight, its pending id is silently dropped firmware-side; the host's `move_to()` mirrors this by cancelling pending step futures so callers awaiting `step()` don't hang forever.
- **Fixed-size `char buf[48]`** for protocol parsing — no `String`, no `printf` — to fit the 2 KB SRAM budget. Integer args via `atol`; no float math in the parser.
- **UART mode is opt-in, never the default.** The pin-mode path stays the boot configuration so a stock SilentStepStick continues to work with no hardware changes. UART activates only on `UART 1`; on disable, microstepping reverts to MS1/MS2.

## Open questions

- Sorter mechanism — fundamentally affects firmware complexity once we add it.
- Hall sensor wiring (when added): magnet position on the disk, polarity of the A3144 output, debouncing strategy.

```manifest
# Auto-generated by scripts/update_manifest.py. Do not edit by hand.
files:
  platformio.ini: f34a989a2a9241d627ee93b90eb649c6c01db4f8c75252eb1927b8203c1f2047
  src/main.cpp: 2980a083124ba6bc5ac4152b313c104c27d62985bcde11ea52338c4a815cd03a
```
