"""Liveview tab — placeholder MJPEG feed + stream parameters."""
from __future__ import annotations

from nicegui import ui

from ..renderer import render_group
from ..state import state


def build() -> None:
    assert state.params is not None
    with ui.column().classes("w-full gap-4"):
        ui.label("Camera liveview").classes("text-2xl font-semibold")
        ui.label(
            "Stub feed — replaced by Sony SDK liveview once the pybind11 "
            "binding lands. Use this to find slot 0 by hand."
        ).classes("text-sm text-gray-500")
        ui.image("/liveview.mjpg").classes(
            "w-full max-w-[720px] rounded-lg shadow"
        )
        render_group(state.params, "Liveview")
