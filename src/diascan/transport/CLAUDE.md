# `diascan.transport` — Host-side serial protocol

Talks to the Arduino over USB serial. The Arduino does the **mechanical work**: advancing each slide into the photography position, and routing it into a sort bin after capture.

## Python API

Today the package exposes an **async** ``TransportProtocol`` (typing.Protocol) implemented by both ``SerialTransport`` (real pyserial) and ``StubTransport`` (in-memory). The full surface — ``ping/enable/microstepping/direction/set_speed/set_acceleration/step/move_to/zero/position/uart_mode/uart_status/set_current/set_idle_current_pct/stealthchop/driver_status/send/close`` — is declared in ``__init__.py``. See the class docstrings for individual semantics; the wire protocol below is the source of truth.

A future *scan-time* layer (``home``/``advance``/``sort``/``status``) is planned but unimplemented — see the *Scan-time protocol* section below and the matching open questions in ``pipeline/CLAUDE.md``.

## Wire protocol

ASCII line-based, request/response. One command per line, terminated by `\n`. Responses begin with `OK` or `ERR`.

The protocol has two halves:

### Setup sub-protocol — implemented today

Used by the web setup UI to wire up and align the rig. Short commands reply immediately; `STEP` is sequence-numbered so the host can keep sending other commands (notably `RT_SPD` / `RT_ACC`) **while a move is in flight**.

| Command | Response | Meaning |
|---|---|---|
| `PING` | `OK PONG` | Liveness check. |
| `EN <0|1>` | `OK` | Driver enable (TMC2208 EN is active LOW; the firmware inverts). |
| `MS <n>` | `OK` / `ERR microstep needs UART mode` | Microstep mode. *Pin mode:* ``n ∈ {2,4,8,16}``. *UART mode:* full ``{1,2,4,8,16,32,64,128,256}`` set. |
| `DIR <0|1>` | `OK` | Logical reversal applied to subsequent `STEP`s. |
| `SPD <int>` | `OK` | `setMaxSpeed` (microsteps/s). Applied to next move. |
| `ACC <int>` | `OK` | `setAcceleration` (microsteps/s²). Applied to next move. |
| `RT_SPD <int>` | `OK` | Same as `SPD` but takes effect immediately, even mid-move. |
| `RT_ACC <int>` | `OK` | Same as `ACC` but takes effect immediately, even mid-move. |
| `ZERO` | `OK` | Set current position counter = 0 (software "mark slot 0"). |
| `POS?` | `OK <int>` | Current position in microsteps, in the **user frame** (with `dir_reverse` on, the value is flipped so `MOVE(POS?())` is a no-op). |
| `STEP <delta> <id>` | `OK <id>` | Move relative; reply arrives **after** the move completes. |
| `MOVE <abs>` | `OK` | Absolute-position target (jog wheel). Reply is **immediate**; motion continues asynchronously. Overrides any in-flight `STEP` — the abandoned `STEP` is *not* acked. |
| `UART <0|1>` | `OK` / `ERR UART probe failed` | Enable / disable TMC2208 UART mode. Default off. |
| `UART?` | `OK <0|1|2>` | 0 = pin mode, 1 = UART up, 2 = UART requested but driver not responding. |
| `CUR <mA>` | `OK` (UART only) | RMS motor current in milliamps. |
| `IHOLD <pct>` | `OK` (UART only) | Idle hold current as percent of run current (0–100). |
| `STEALTH <0|1>` | `OK` (UART only) | 1 = StealthChop2 (quiet), 0 = SpreadCycle. |
| `DRV?` | `OK <hex>` (UART only) | Raw `DRV_STATUS` register read-back. |

`STEP` is the only setup command that is not immediate. Concurrency: short commands take the host-side write lock briefly; `STEP` writes once and then releases the lock so live tuning can proceed. The host correlates replies via the `<id>`.

UART commands return `ERR UART mode off` when UART has not been enabled. `MS` in pin mode accepts only 2/4/8/16 and returns `ERR microstep needs UART mode` for higher values; UART mode supports the full 1/2/4/8/16/32/64/128/256 set.

`STEP` and `MOVE` are alternative motion primitives — they share `dir_reverse` semantics but not the ack model. `STEP` is request/response with sequence-numbered completion; `MOVE` acks immediately and lets motion continue asynchronously. Issuing `MOVE` while a `STEP` is in flight silently abandons the `STEP` (the host is in jog mode and is no longer waiting on its ack); this is deliberate.

`SPD`, `ACC`, `RT_SPD`, `RT_ACC` clamp values below 1 to 1 — passing 0 would deadlock any in-flight `STEP` because AccelStepper's ramp stalls.

**Reader contract**: firmware reply lines always begin with `OK` or `ERR`. Any other output — boot banners like `# READY tmc2208`, lines beginning with `#`, anything unsolicited — is dropped by the host's reader. Don't print bare informational lines from the firmware: the next short-command response read would consume them.

**Driver-specific replies**: some commands only make sense for one of the supported firmware builds. The current matrix:

| Command | `uno_tmc2208` | `uno_uln2003` |
|---|---|---|
| `MS`, `UART`, `CUR`, `IHOLD`, `STEALTH`, `DRV?` | implemented | `ERR not supported (ULN2003)` |
| `UART?` | reports actual UART state | always `OK 0` (pin/fixed mode, no UART option) |
| `EN` | toggles the driver-enable pin (active LOW) | reinterpreted as "energise coils" via `enableOutputs`/`disableOutputs` — `EN 0` cuts all four IN pins LOW so the coils relax (status LED on D13 mirrors the state) |
| Everything else (`PING`, `STEP`, `MOVE`, `POS?`, `ZERO`, `DIR`, `SPD`/`ACC`/`RT_*`) | identical |

Which build is on the chip is determined by the host-side `driver.type` parameter; the Flash button in the UI auto-picks the matching PlatformIO env.

### Scan-time protocol — planned, not implemented yet

| Command | Response | Meaning |
|---|---|---|
| `HOME` | `OK` / `ERR <msg>` | Home all axes (requires hall sensor wiring; pin D2 reserved). |
| `ADV` | `OK <slide_id>` / `ERR <msg>` | Advance one slide. |
| `SORT <bin>` | `OK` / `ERR <msg>` | Push currently-viewed slide to bin. |
| `STAT` | `OK <kv>` | Status dump. |

Rationale: ASCII is debuggable from a serial monitor; framing is trivial; throughput is plenty for one-slide-at-a-time work.

The **firmware side** of this protocol lives in `firmware/`. Both sides must change together — the manifest hook will flag drift.

## Backends in this package

| File | Class | Purpose |
|---|---|---|
| `serial_transport.py` | `SerialTransport` | Real pyserial backend with async lock + reader task. |
| `stub_transport.py`   | `StubTransport`   | In-memory fake for dev/test (no Arduino attached). |
| `__init__.py`         | `open_transport`  | Factory: returns the stub when the port is empty or unopenable. |

## Autodetection

`__init__.py` also exposes helpers for finding which `/dev/tty*` is our Arduino:

| Function | Purpose |
|---|---|
| `list_arduino_ports() -> list[ArduinoCandidate]` | VID-filter pass over `serial.tools.list_ports.comports()`. Cheap (no port opens); eliminates motherboard fake-serial entries by ignoring any port whose USB VID is not in `KNOWN_USB_VIDS` (Arduino genuine + the common clone bridges CH340/FTDI/CP210x). |
| `probe_port(device) -> bool` | Open the port, send `PING`, return whether `OK PONG` came back within a short timeout. Authoritative ("this is *our* firmware"), but invasive. |
| `autodetect_arduino(probe=True)` | Combined policy: 0 candidates → None; 1 candidate → return it directly (no probe) when `probe=False`, else PING-probe; 2+ candidates → PING-probe each in order, return the first match. |

The UI calls `list_arduino_ports()` on every dropdown rebuild (so only Arduino-shaped devices appear), silently auto-picks the single-candidate case on first page load, and exposes an explicit *Auto-detect* button that calls `autodetect_arduino(probe=True)` to disambiguate the multi-Arduino case.

`KNOWN_USB_VIDS` is deliberately VID-only (no PID filtering) because clone-board manufacturers reuse Uno/Nano/Mega PIDs freely. PIDs are surfaced via `ArduinoCandidate.pid` for diagnostic purposes only.

## Open questions

- Number of sort bins.
- Should `advance()` block until the slide is mechanically settled, or return immediately and let the caller poll `status()`?
- Error recovery — does a jam abort the whole run, or can `home()` recover mid-run?

```manifest
# Auto-generated by scripts/update_manifest.py. Do not edit by hand.
files:
  __init__.py: d4d3632b05a85c6b04862e40807f2bff098917f692b48b10e9d5627ad73f421c
  serial_transport.py: f323dc9a87f4504475786e735155b8362b68b633bf0d5e8a4371e530ee5c5317
  stub_transport.py: f41c5c3b9f535db81cf6c6ed378171ca2fde2c0e522824f15d3a8565e2e1ffb8
```
