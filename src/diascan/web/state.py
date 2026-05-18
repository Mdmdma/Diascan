"""Process-wide singletons for the web app.

NiceGUI runs on uvicorn/asyncio; widget callbacks fire from many
sessions but share one server. Anything that wraps hardware
(``Transport``) or DB state (``Parameters``) lives here so all sessions
talk to the same instance.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..db import Parameters
from ..transport import TransportProtocol, open_transport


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
