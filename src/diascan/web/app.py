"""NiceGUI entry point for the Diascan setup UI.

Run with:

    uv run python serve.py              # hot reload (dev default)
    DIASCAN_RELOAD=0 uv run diascan-setup    # one-shot, no reload

Why a top-level ``serve.py`` and not ``python -m diascan.web``: NiceGUI's
reload (uvicorn + watchfiles) captures ``sys.argv`` and re-execs it in a
worker. ``python -m pkg`` becomes ``python /abs/path/__main__.py``, which
loses package context and breaks relative imports. ``serve.py`` uses
absolute imports of this module, so the worker re-runs it cleanly.

Route registration and state init therefore happen at *module top level*
below: when the worker re-imports this module, the ``@ui.page`` decorator
and ``state.init()`` re-run as a side effect of the import.
"""
from __future__ import annotations

import logging
import os

from nicegui import ui

from . import mjpeg  # noqa: F401 - registers /liveview.mjpg on import
from . import state as _state_mod
from .tabs import arduino as arduino_tab
from .tabs import liveview as liveview_tab

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- module init
# Must run at import time, not inside main(), so the reload worker — which
# re-imports this module — finds the page registered and the DB ready.

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


class _SuppressDeletedSlot(logging.Filter):
    """Drop NiceGUI's noisy 'parent slot has been deleted' tracebacks.

    They come from ``ui.timer`` instances whose parent slot was torn
    down (page reload, browser reconnect, hot-reload). The error fires
    inside NiceGUI's own ``_get_context()`` *before* the user callback
    can catch it, so the only place to silence the spam is the logger
    itself. The behaviour is benign — the new page's timers work, only
    the old/stale ones complain — but at 1–2 Hz the tracebacks drown
    real warnings.
    """

    _NEEDLE = "parent slot of the element has been deleted"

    def filter(self, record: logging.LogRecord) -> bool:
        if self._NEEDLE in record.getMessage():
            return False
        if record.exc_info:
            exc = record.exc_info[1]
            if isinstance(exc, RuntimeError) and self._NEEDLE in str(exc):
                return False
        return True


logging.getLogger("nicegui").addFilter(_SuppressDeletedSlot())

_state_mod.init()


@ui.page("/")
def _page() -> None:
    with ui.header().classes("items-center justify-between"):
        ui.label("Diascan").classes("text-xl font-semibold")
        ui.label("setup").classes("text-sm opacity-70")

    with ui.tabs().classes("w-full") as tabs:
        liveview_t = ui.tab("Liveview", icon="videocam")
        arduino_t = ui.tab("Arduino", icon="memory")

    with ui.tab_panels(tabs, value=liveview_t).classes("w-full"):
        with ui.tab_panel(liveview_t):
            liveview_tab.build()
        with ui.tab_panel(arduino_t):
            arduino_tab.build()


def main() -> None:
    reload = os.environ.get("DIASCAN_RELOAD", "1") not in ("0", "false", "False")
    ui.run(
        host="127.0.0.1",
        port=8080,
        title="Diascan setup",
        reload=reload,
        show=False,
    )


if __name__ in {"__main__", "__mp_main__"}:
    main()
