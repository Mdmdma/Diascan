"""Render Parameter rows as NiceGUI widgets.

The renderer is a flat ``dict[ParamType, factory]`` — *not* a class
hierarchy — so that the codebase stays in lockstep with the table schema.
A row with ``min`` *and* ``max`` becomes a slider; otherwise a number
input. Boolean becomes a switch; enum becomes a select; string becomes
an input.

Side-effects on change:

1. The new value is persisted via :py:meth:`Parameters.set`.
2. If the row has ``push_cmd``, the formatted command is sent to the
   transport (which may be a stub).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from nicegui import ui

from ..db import Parameter, Parameters, ParamType, choices, coerce, format_push
from .state import state

log = logging.getLogger(__name__)


async def _on_change(p: Parameter, raw_value: Any) -> None:
    """Persist + push a parameter change.

    Order is important: validate the push-command *first*, so a value
    rejected by :func:`format_push` (newline injection, control chars,
    bad type) never reaches the DB and can't poison subsequent loads.
    """
    assert state.params is not None and state.transport is not None
    # 1) Coerce + validate the wire command before touching the DB.
    try:
        coerced = coerce(p, raw_value)
    except (ValueError, TypeError) as exc:
        ui.notify(f"invalid value for {p.key}: {exc}", type="negative")
        return
    try:
        cmd = format_push(p, coerced)
    except ValueError as exc:
        ui.notify(f"unsafe value for {p.key}: {exc}", type="negative")
        return
    # 2) Persist.
    try:
        state.params.set(p.key, coerced)
    except Exception as exc:  # noqa: BLE001
        log.warning("failed to persist %s=%r: %s", p.key, coerced, exc)
        ui.notify(f"could not save {p.key}: {exc}", type="negative")
        return
    # 3) Push to firmware if applicable.
    if cmd is not None:
        try:
            await state.transport.send(cmd)
        except Exception as exc:  # noqa: BLE001
            # The DB has the new value but the hardware did not ack it. Be
            # explicit so the user knows the UI is ahead of reality.
            ui.notify(
                f"{p.key} saved locally; hardware did not ack: {exc}",
                type="warning",
            )


def _fire(p: Parameter, value: Any) -> None:
    """Schedule the async change handler from a sync widget callback."""
    asyncio.create_task(_on_change(p, value))


# ----------------------------------------------------------- widget factories

def _slider_or_number(p: Parameter) -> None:
    """Render an INT/FLOAT parameter as a slider + number-input pair.

    When min/max are set the user gets both: drag the slider for quick
    coarse adjustment, type into the number input for precision. The
    two are bound two-way so they always show the same value. When
    min/max are not set, there's nothing to draw a slider against —
    fall back to a number input on its own.
    """
    value = coerce(p, p.value_text)
    if p.min is not None and p.max is not None:
        step = p.step if p.step is not None else (1 if p.type is ParamType.INT else 0.01)
        with ui.row().classes("w-full items-center gap-4"):
            ui.label(
                f"{p.label}{f' [{p.unit}]' if p.unit else ''}"
            ).classes("min-w-[12rem] text-sm")
            sl = (
                ui.slider(min=p.min, max=p.max, step=step, value=value)
                .props("label-always")
                .classes("flex-grow")
                .on(
                    "update:model-value",
                    lambda e, p=p: _fire(p, e.args),
                    throttle=0.1,
                )
            )
            num = (
                ui.number(
                    value=value, min=p.min, max=p.max, step=step,
                    on_change=lambda e, p=p: _fire(p, e.value),
                )
                .classes("w-28")
            )
            # Two-way bind: slider drags update the number input, typed
            # numbers move the slider. NiceGUI's bind_value mutates the
            # underlying model without re-firing on_change, so the
            # _fire() callbacks above only run from genuine user input.
            sl.bind_value(num)
    else:
        ui.number(
            label=p.label,
            value=value,
            on_change=lambda e, p=p: _fire(p, e.value),
            suffix=p.unit or None,
        ).classes("w-64")


def _switch(p: Parameter) -> None:
    ui.switch(
        text=p.label,
        value=coerce(p, p.value_text),
        on_change=lambda e, p=p: _fire(p, e.value),
    )


def _select(p: Parameter) -> None:
    opts = choices(p) or [p.value_text]
    ui.select(
        options=opts,
        value=p.value_text,
        label=p.label,
        on_change=lambda e, p=p: _fire(p, e.value),
    ).classes("w-64")


def _input(p: Parameter) -> None:
    ui.input(
        label=p.label,
        value=p.value_text,
        on_change=lambda e, p=p: _fire(p, e.value),
    ).classes("w-64")


RENDERERS: dict[ParamType, Callable[[Parameter], None]] = {
    ParamType.INT: _slider_or_number,
    ParamType.FLOAT: _slider_or_number,
    ParamType.BOOL: _switch,
    ParamType.ENUM: _select,
    ParamType.STR: _input,
}


def render(p: Parameter) -> None:
    RENDERERS[p.type](p)


def _visible(p: Parameter, params: Parameters) -> bool:
    """Honour a row's ``visible_when="<key>=<value>"`` predicate.

    Lets the seed table mark TMC2208-only rows so they disappear when the
    user selects ULN2003. Predicate is intentionally tiny — one equality
    check; if the targeted key doesn't exist, the row stays visible (fail
    open is the safer default).
    """
    cond = (p.visible_when or "").strip()
    if not cond or "=" not in cond:
        return True
    key, _, expected = cond.partition("=")
    try:
        current = params.get_value(key.strip())
    except KeyError:
        return True
    return str(current) == expected.strip()


def render_group(
    params: Parameters,
    tab: str,
    *,
    exclude_keys: set[str] | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Iterate parameters for a tab and render them, grouped.

    Rows whose ``visible_when`` predicate doesn't match are skipped;
    groups left empty after the filter aren't rendered at all (so the
    "Driver (UART, optional)" card disappears when ULN2003 hides every
    row inside it). ``exclude_keys`` lets the caller suppress specific
    rows that are rendered manually elsewhere on the page.

    ``overrides`` patches per-row metadata at render time without
    touching the DB — e.g. ``{"motion.step_target": {"step": 16}}``
    snaps the step-distance slider to multiples of 16. Rows come back
    from ``iter_for_tab`` already detached from their session, so
    mutating them here is safe; the next render reads fresh values
    from the DB.
    """
    exclude = exclude_keys or set()
    overrides = overrides or {}
    grouped: dict[str, list[Parameter]] = {}
    for p in params.iter_for_tab(tab):
        if p.key in exclude:
            continue
        if not _visible(p, params):
            continue
        if p.key in overrides:
            for col, val in overrides[p.key].items():
                setattr(p, col, val)
        grouped.setdefault(p.group, []).append(p)
    for group_name, rows in grouped.items():
        if not rows:
            continue
        with ui.card().classes("w-full"):
            ui.label(group_name).classes("text-lg font-medium")
            for p in rows:
                render(p)
                if p.help:
                    ui.label(p.help).classes("text-xs text-gray-500 mb-2")
