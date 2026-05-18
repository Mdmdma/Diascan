"""MJPEG placeholder feed.

Generates a moving test pattern via PIL so the Liveview tab has
*something* to display until the Sony Camera Remote SDK binding is
wired in. The Liveview FPS is read from the ``liveview.fps`` parameter
once and refreshed via :meth:`Parameters.subscribe`, so dragging the
slider takes effect live without a SQLite read per frame.
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from collections.abc import AsyncIterator

from fastapi import Response
from fastapi.responses import StreamingResponse
from nicegui import app
from PIL import Image, ImageDraw, ImageFont

from .state import state

log = logging.getLogger(__name__)

_BOUNDARY = "diascan-frame"

# Cached FPS, kept in sync via Parameters.subscribe. The very first
# request initialises it from the DB; subsequent param changes update
# it without a per-frame query.
_fps_cache: dict[str, int] = {"value": 15}
_fps_subscribed: bool = False


def _ensure_fps_subscription() -> None:
    global _fps_subscribed
    if _fps_subscribed or state.params is None:
        return
    try:
        _fps_cache["value"] = int(state.params.get_value("liveview.fps"))
    except Exception:  # noqa: BLE001
        pass

    def _on_change(key: str, value: object) -> None:
        if key == "liveview.fps":
            try:
                _fps_cache["value"] = int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                pass

    state.params.subscribe(_on_change)
    _fps_subscribed = True


def _draw_frame(t: float, size: tuple[int, int] = (640, 360)) -> bytes:
    w, h = size
    img = Image.new("RGB", size, (12, 14, 22))
    d = ImageDraw.Draw(img)

    # grid
    for x in range(0, w, 40):
        d.line([(x, 0), (x, h)], fill=(30, 34, 50))
    for y in range(0, h, 40):
        d.line([(0, y), (w, y)], fill=(30, 34, 50))

    # moving disk indicator (4 slots, rotates with t)
    import math
    cx, cy, r = w // 2, h // 2, 110
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(120, 200, 255), width=2)
    for i in range(4):
        ang = t * 0.6 + i * (math.pi / 2)
        sx = cx + int(r * math.cos(ang) * 0.7)
        sy = cy + int(r * math.sin(ang) * 0.7)
        d.ellipse([sx - 22, sy - 16, sx + 22, sy + 16],
                  outline=(200, 220, 255), width=2)

    # caption
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 16)
    except OSError:
        font = ImageFont.load_default()
    d.text((12, 8), "Diascan — liveview stub (no camera bound)",
           fill=(180, 200, 255), font=font)
    d.text((12, h - 24), f"t = {t:6.2f} s", fill=(140, 160, 200), font=font)

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=80)
    return out.getvalue()


async def _stream() -> AsyncIterator[bytes]:
    _ensure_fps_subscription()
    start = time.monotonic()
    try:
        while True:
            fps = max(1, min(30, int(_fps_cache["value"])))
            frame = _draw_frame(time.monotonic() - start)
            yield (
                b"--" + _BOUNDARY.encode() + b"\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n"
                + frame + b"\r\n"
            )
            await asyncio.sleep(1.0 / fps)
    except (asyncio.CancelledError, ConnectionResetError, GeneratorExit):
        # Browser closed the tab / navigated away. Exit cleanly so the
        # uvicorn access log doesn't get a noisy traceback.
        log.debug("liveview stream client disconnected")
        return


@app.get("/liveview.mjpg")
def liveview_mjpg() -> Response:
    return StreamingResponse(
        _stream(),
        media_type=f"multipart/x-mixed-replace; boundary={_BOUNDARY}",
    )
