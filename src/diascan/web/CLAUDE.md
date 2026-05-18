# `diascan.web` — Setup & control UI (NiceGUI)

The host-side UI for the scanner. Built on **NiceGUI** (which is itself a FastAPI app under the hood) so the existing tech-stack decision — Python everywhere on the host — extends cleanly to the browser side.

Currently scoped to **setup**: two tabs, *Liveview* and *Arduino*. Scanning-time tabs will be added alongside, not by replacing this code.

## Core principle: parameter-driven UI

**Every user-tunable setting is a row in the `parameter` table** (`src/diascan/db.py`). The renderer (`renderer.py`) iterates rows for a given tab and picks a widget based on the row's `type` discriminator:

| `type` | min+max set? | widget |
|---|---|---|
| `INT` / `FLOAT` | yes | `ui.slider` with a live label |
| `INT` / `FLOAT` | no  | `ui.number` |
| `BOOL` | — | `ui.switch` |
| `ENUM` | — | `ui.select` (options from `choices_json`) |
| `STR`  | — | `ui.input` |

On change the renderer:
1. Persists the new value via `Parameters.set(key, value)`.
2. If the row has `push_cmd` (e.g. `"RT_SPD {v}"`), formats it and sends it to the transport.

**Consequence**: **adding a new row to the `parameter` table makes a widget appear on next page load with zero code changes.** This is the property the user asked for explicitly. Keep it: do not bake the parameter list into Python. The only widgets that are *not* parameter rows are the action buttons (Step / Mark zero / Ping / Rescan) and the static pin-map markdown — these are in `tabs/arduino.py` because they're either side-effects or content, not state.

## Layout

```
web/
├── app.py                  ← NiceGUI entry; `main()` builds tabs and ui.run()s.
├── __main__.py             ← legacy `python -m diascan.web` entry (works without reload).
├── state.py                ← module-level singletons (Parameters, Transport).
├── renderer.py             ← Parameter → widget mapping.
├── mjpeg.py                ← /liveview.mjpg StreamingResponse (test pattern stub).
└── tabs/
    ├── liveview.py         ← image element + Liveview parameter group.
    └── arduino.py          ← jog wheel, pin map, port dropdown, action buttons, Arduino parameter groups.
```

Canonical dev launcher is **`uv run python serve.py`** at the repo root (hot reload). `__main__.py` and the `diascan-setup` console script also work, but only without reload — see the *Singletons and concurrency* section for why.

## Singletons and concurrency

NiceGUI runs on a single uvicorn worker. Anything that wraps hardware (the serial Transport) or DB state lives as a module-level singleton in `state.py`. All sessions share them.

Pyserial is blocking. The `SerialTransport` (`diascan.transport`) wraps every `read`/`write` in `loop.run_in_executor(...)`, so widget callbacks (`async def`) never block the event loop. A single `asyncio.Lock` serialises writes; a background reader task demuxes responses, allowing `RT_SPD`/`RT_ACC` to be sent **while a `STEP` is in flight**.

Hot reload is **on by default** (`ui.run(reload=True)`) for the dev loop — edits anywhere in `src/diascan/` restart the server within ~1 s.

Launch with **`uv run python serve.py`** at the repo root. The thin `serve.py` launcher is required because NiceGUI's reload (via uvicorn + watchfiles) captures `sys.argv` and re-execs the same command in a worker process: `python -m diascan.web` would re-exec the absolute path to `__main__.py`, losing the package context that relative imports need. `serve.py` uses absolute imports, so the worker re-runs it verbatim.

Disable reload when iterating against a real Arduino with `DIASCAN_RELOAD=0 uv run python serve.py`, because every reload re-opens the serial port. The console-script entry `uv run diascan-setup` can also be used — it's reload-safe when off but doesn't support reload at all (same `sys.argv` problem as `-m`).

## Jog wheel

The Arduino tab's **Jog wheel** card is an interactive SVG disk that the user grabs with the mouse: dragging it rotates the physical disk live via `MOVE <abs>` (see `transport/CLAUDE.md`). Implementation pieces:

- `WHEEL_SVG` — the static SVG markup (four-slot rotor + fixed camera marker + slot-0 ridge). Injected via `ui.html`.
- `WHEEL_JS` — drag math + throttled `emitEvent('wheel_target', deg)`. Exposes `window.initDiascanWheel(initialAngleDeg)` so the page builder can seed the wheel to the firmware's current position (otherwise the first grab would snap back to 0). Injected via `ui.add_body_html` because `ui.html` strips `<script>` tags; the init call is deferred one tick with `ui.timer(0.1, once=True)` so the script tag is parsed before the call.
- `_on_wheel_target` — Python handler subscribed via `ui.on('wheel_target', …)`. Converts degrees to absolute microsteps using `microsteps_per_revolution(params)` and calls `transport.move_to(target)`. Calling `move_to` also cancels any in-flight `step()` futures so callers don't hang when the user grabs the wheel mid-step.
- `_flush_wheel` — coalescing send loop: only the *latest* target is ever in flight. Drops older targets queued during a slow serial write so the disk always heads toward where the cursor is *now*, not where it was 200 ms ago.

Registration lives inside `build()` behind a one-time `_wheel_handler_registered` flag — module-level `ui.on(...)` is forbidden by NiceGUI when `@ui.page` is in use, but we still only want one handler per process.

## MJPEG stub

`mjpeg.py` registers `GET /liveview.mjpg` on NiceGUI's underlying FastAPI app and yields a `multipart/x-mixed-replace` JPEG stream. Frames are drawn with PIL: a four-slot disk rotating against a grid. The FPS is cached in module state and refreshed via `Parameters.subscribe` — dragging the slider updates the cache, but a SQLite read does *not* happen per frame. Client disconnects (browser tab closed, navigation) raise `CancelledError`/`ConnectionResetError` inside the generator and are caught to keep the access log clean.

**Swap-in point for Sony liveview**: replace the body of `_draw_frame`/`_stream` in `mjpeg.py` with calls into the native binding (see `native/CLAUDE.md`). Nothing else in `web/` needs to change.

## Not in scope here

- Scanning orchestration → `diascan.pipeline`.
- Hardware abstraction → `diascan.transport` and (future) `diascan.camera`.
- The parameter *values* should not be hard-coded in `web/`; they belong in `db.py`'s `_SEED` list.

```manifest
# Auto-generated by scripts/update_manifest.py. Do not edit by hand.
files:
  __init__.py: 338d7add5d496615b19b3255d1e7552b5d5d9c6eeb8b4688c34825065882a63d
  __main__.py: bbd8ad9b60324c5265a3f0515742f5daf53917f31f06f34cf6de6c215aa8a78a
  app.py: b270fff46818ed717ea27d22060e7e03ea230c61a225aa2b5f41724ce4834901
  mjpeg.py: 9a72e220cc56ff19358e8eb01fd66d93b74163f9d0d4ee481ecacb67b7d03688
  renderer.py: d493b63710018814fc67fbd7e8f0f3c80aee11a51dfb47dfa69507750438eb71
  state.py: 7d5aa80c970f0b7226925c94f9bc7249387379d7483034dc212811f718560a35
  tabs/__init__.py: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
  tabs/arduino.py: b166241e6679325630d7b2d2a5a210bda880628d354ff8ab319671001aafdafd
  tabs/liveview.py: 038b3c2109bba2a1abd00376f166ea779eaac63dafa0526477baf18709319534
```
