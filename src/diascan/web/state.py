"""Process-wide singletons for the web app.

NiceGUI runs on uvicorn/asyncio; widget callbacks fire from many
sessions but share one server. Anything that wraps hardware
(``Transport``) or DB state (``Parameters``) lives here so all sessions
talk to the same instance.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from ..db import Parameters, format_push
from ..transport import TransportProtocol, open_transport

log = logging.getLogger(__name__)


@dataclass
class _State:
    params: Parameters | None = None
    transport: TransportProtocol | None = None
    last_position: int = 0
    extras: dict[str, object] = field(default_factory=dict)


state = _State()


def init() -> None:
    """Initialise the singletons on first import; safe to call twice."""
    if state.params is None:
        state.params = Parameters()
        state.params.init()
    if state.transport is None:
        port = state.params.get_value("serial.port") or None
        baud = int(state.params.get_value("serial.baud"))
        state.transport = open_transport(port, baud)


async def reopen_transport() -> None:
    """Close the current transport and open a new one from current params."""
    assert state.params is not None
    if state.transport is not None:
        try:
            await state.transport.close()
        except Exception:  # noqa: BLE001
            pass
    port = state.params.get_value("serial.port") or None
    baud = int(state.params.get_value("serial.baud"))
    state.transport = open_transport(port, baud)
    # When we open a real port, the Arduino resets (DTR toggle). Push
    # every push_cmd parameter so the firmware ends up matching the DB
    # rather than sitting on its own conservative boot defaults until
    # the user happens to wiggle a slider. Runs in the background so
    # the page handler isn't blocked.
    if state.transport is not None and not state.transport.is_stub:
        asyncio.create_task(_sync_params_to_firmware())


async def _sync_params_to_firmware() -> None:
    """Push every push_cmd param's current value to the live transport.

    Best-effort: each push has the SerialTransport's per-command
    timeout, and individual failures are logged but don't stop the loop.
    The initial sleep gives the Arduino's bootloader window (~1 s) time
    to finish before we start sending commands.

    Rows hidden by a ``visible_when`` predicate are skipped — there's no
    point pushing TMC2208-only params to a ULN2003 firmware that will
    cleanly reply ``ERR not supported`` and clutter the log. The renderer
    already uses the same predicate to decide what to display, so this
    keeps the "what the user sees" and "what the firmware hears" in step.
    """
    if state.params is None or state.transport is None or state.transport.is_stub:
        return
    await asyncio.sleep(2.0)
    if state.transport is None or state.transport.is_stub:
        return  # transport got swapped while we were waiting
    # Local import to avoid a circular module-load between web.state and
    # web.renderer at package init time.
    from .renderer import _visible
    pushed = 0
    skipped = 0
    for p in state.params.all():
        if not p.push_cmd:
            continue
        if not _visible(p, state.params):
            skipped += 1
            continue
        try:
            cmd = format_push(p, state.params.get_value(p.key))
            if cmd is None:
                continue
            await state.transport.send(cmd)
            pushed += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("sync %s → firmware failed: %s", p.key, exc)
    if skipped:
        log.info(
            "synced %d params to firmware (%d skipped as not applicable "
            "to current driver)", pushed, skipped,
        )
    else:
        log.info("synced %d params to firmware", pushed)
