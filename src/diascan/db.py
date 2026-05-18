"""SQLite-backed parameter store for the Diascan UI.

Every user-tunable setting in the application lives as a row in the
`parameter` table. The web UI iterates rows for a given tab and renders
widgets dynamically: adding a new row makes a widget appear with no code
change. See the parameter-driven UI principle in
``src/diascan/web/CLAUDE.md``.

Values are always stored as text (``value_text``) and coerced on read
according to the row's ``type`` discriminator. This keeps the schema
stable as new parameter types appear.
"""
from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Iterable
from enum import StrEnum
from pathlib import Path
from typing import Any

from sqlmodel import Field, Session, SQLModel, create_engine, select


class ParamType(StrEnum):
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    STR = "str"
    ENUM = "enum"


class Parameter(SQLModel, table=True):
    key: str = Field(primary_key=True)
    label: str
    type: ParamType
    value_text: str
    unit: str | None = None
    min: float | None = None
    max: float | None = None
    step: float | None = None
    choices_json: str | None = None
    group: str = "general"
    tab: str = "Arduino"
    help: str | None = None
    push_cmd: str | None = None
    order: int = 0


DEFAULT_DB_PATH = Path(os.environ.get("DIASCAN_DB", "diascan.db"))


def _make_engine(db_path: Path):
    url = f"sqlite:///{db_path.as_posix()}"
    return create_engine(url, connect_args={"check_same_thread": False})


def coerce(p: Parameter, raw: Any) -> Any:
    """Coerce a stored string (or arbitrary user input) to the parameter's type.

    INT rounds half-to-even rather than truncating: previously ``"12.7"``
    silently became ``12``, which surprised users editing the DB by hand.
    """
    if p.type is ParamType.INT:
        if isinstance(raw, bool):
            return int(raw)
        return int(round(float(raw)))
    if p.type is ParamType.FLOAT:
        return float(raw)
    if p.type is ParamType.BOOL:
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    if p.type is ParamType.ENUM:
        return str(raw)
    return str(raw)


def choices(p: Parameter) -> list[str] | None:
    if p.choices_json is None:
        return None
    return list(json.loads(p.choices_json))


def format_push(p: Parameter, value: Any) -> str | None:
    """Render the firmware command for a parameter change, or None if no push.

    Rejects values containing any C0 control character (``\\n``, ``\\r``,
    ``\\t``, ``\\0``, ESC, etc.) so a maliciously seeded ``choices_json``
    cannot smuggle a second command (``"MS 16\\nEN 0"``) onto the wire,
    or hand the firmware parser something other than a clean ASCII line.
    """
    if not p.push_cmd:
        return None
    if p.type is ParamType.BOOL:
        v: Any = 1 if coerce(p, value) else 0
    else:
        v = coerce(p, value)
    s = p.push_cmd.format(v=v)
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        raise ValueError(f"push_cmd for {p.key!r} produced an unsafe line: {s!r}")
    return s


_SEED: list[dict[str, Any]] = [
    # Connection
    {"key": "serial.port", "label": "Serial port", "type": ParamType.ENUM,
     "value_text": "", "choices_json": json.dumps([""]), "group": "Connection",
     "tab": "Arduino", "order": 10,
     "help": "USB port the Arduino is on. Leave empty to run in stub mode."},
    {"key": "serial.baud", "label": "Baud rate", "type": ParamType.ENUM,
     "value_text": "115200",
     "choices_json": json.dumps(["9600", "57600", "115200", "230400"]),
     "group": "Connection", "tab": "Arduino", "order": 20},

    # Mechanics
    {"key": "motor.steps_per_rev", "label": "Motor full steps / rev",
     "type": ParamType.INT, "value_text": "200", "unit": "steps",
     "min": 1, "max": 400, "step": 1,
     "group": "Mechanics", "tab": "Arduino", "order": 100,
     "help": "Native step count of the stepper. NEMA 17 at 1.8° = 200."},
    {"key": "drive.reduction_num", "label": "Reduction (driven teeth)",
     "type": ParamType.INT, "value_text": "60", "unit": "teeth",
     "min": 1, "max": 200, "step": 1,
     "group": "Mechanics", "tab": "Arduino", "order": 110},
    {"key": "drive.reduction_denom", "label": "Reduction (motor teeth)",
     "type": ParamType.INT, "value_text": "16", "unit": "teeth",
     "min": 1, "max": 200, "step": 1,
     "group": "Mechanics", "tab": "Arduino", "order": 120},
    {"key": "disk.slots", "label": "Slots per disk",
     "type": ParamType.INT, "value_text": "4", "unit": "slots",
     "min": 1, "max": 64, "step": 1,
     "group": "Mechanics", "tab": "Arduino", "order": 130},
    {"key": "disk.slot0_offset", "label": "Slot-0 offset (persisted zero)",
     "type": ParamType.INT, "value_text": "0", "unit": "µsteps",
     "group": "Mechanics", "tab": "Arduino", "order": 140,
     "help": "Position recorded the last time you pressed 'Mark current as slot 0'."},

    # Driver — pin mode (always available)
    {"key": "driver.microstepping", "label": "Microstepping",
     "type": ParamType.ENUM, "value_text": "16",
     "choices_json": json.dumps(["2", "4", "8", "16", "32", "64", "128", "256"]),
     "unit": "×",
     "group": "Driver", "tab": "Arduino", "order": 200,
     "push_cmd": "MS {v}",
     "help": "1/2…1/16 work in pin mode (MS1/MS2). 1/32 and finer require UART mode."},
    {"key": "driver.enable", "label": "Driver enabled",
     "type": ParamType.BOOL, "value_text": "false",
     "group": "Driver", "tab": "Arduino", "order": 210,
     "push_cmd": "EN {v}",
     "help": "When disabled, the motor is free to be rotated by hand."},
    {"key": "motion.direction", "label": "Reverse direction",
     "type": ParamType.BOOL, "value_text": "false",
     "group": "Driver", "tab": "Arduino", "order": 220,
     "push_cmd": "DIR {v}"},

    # Driver — UART mode (opt-in; requires PDN_UART wired to D4 via 1 kΩ)
    {"key": "driver.uart_mode", "label": "TMC2208 UART mode",
     "type": ParamType.BOOL, "value_text": "false",
     "group": "Driver (UART, optional)", "tab": "Arduino", "order": 300,
     "push_cmd": "UART {v}",
     "help": (
         "Enable software control of microstepping, motor current and "
         "StealthChop/SpreadCycle. Requires the PDN_UART wiring described "
         "in the UART setup card. Leave OFF for the standard pin-mode setup."
     )},
    {"key": "driver.rms_current_ma", "label": "Motor RMS current",
     "type": ParamType.INT, "value_text": "500", "unit": "mA",
     "min": 100, "max": 1800, "step": 50,
     "group": "Driver (UART, optional)", "tab": "Arduino", "order": 310,
     "push_cmd": "CUR {v}",
     "help": (
         "RMS phase current. Sets the driver's internal current limit; "
         "replaces the Vref pot when UART mode is on. NEMA 17 is typically "
         "500–1000 mA depending on the motor."
     )},
    {"key": "driver.idle_current_pct", "label": "Idle current",
     "type": ParamType.INT, "value_text": "50", "unit": "%",
     "min": 0, "max": 100, "step": 5,
     "group": "Driver (UART, optional)", "tab": "Arduino", "order": 320,
     "push_cmd": "IHOLD {v}",
     "help": "Hold current as a percentage of run current. Lower = less heat at standstill."},
    {"key": "driver.stealthchop", "label": "StealthChop (quiet)",
     "type": ParamType.BOOL, "value_text": "true",
     "group": "Driver (UART, optional)", "tab": "Arduino", "order": 330,
     "push_cmd": "STEALTH {v}",
     "help": "On = StealthChop2 (silent, lower torque at speed). Off = SpreadCycle."},

    # Motion profile (live-tuning during a STEP)
    {"key": "motion.max_speed", "label": "Max speed",
     "type": ParamType.INT, "value_text": "2000", "unit": "µsteps/s",
     "min": 50, "max": 8000, "step": 50,
     "group": "Motion", "tab": "Arduino", "order": 300,
     "push_cmd": "RT_SPD {v}"},
    {"key": "motion.acceleration", "label": "Acceleration",
     "type": ParamType.INT, "value_text": "4000", "unit": "µsteps/s²",
     "min": 50, "max": 40000, "step": 50,
     "group": "Motion", "tab": "Arduino", "order": 310,
     "push_cmd": "RT_ACC {v}"},
    {"key": "motion.step_target", "label": "Step distance",
     "type": ParamType.INT, "value_text": "3000", "unit": "µsteps",
     "min": 1, "max": 100000, "step": 1,
     "group": "Motion", "tab": "Arduino", "order": 320,
     "help": "Microsteps moved by one press of 'Step'."},

    # Liveview
    {"key": "liveview.fps", "label": "Liveview FPS",
     "type": ParamType.INT, "value_text": "15", "unit": "fps",
     "min": 1, "max": 30, "step": 1,
     "group": "Stream", "tab": "Liveview", "order": 10},
]


class Parameters:
    """Thread-safe facade over the Parameter table.

    Subscribers registered via :meth:`subscribe` are notified after every
    successful :meth:`set` with ``(key, coerced_value)``. The notification
    runs synchronously on the calling thread.
    """

    def __init__(self, engine=None, db_path: Path | None = None) -> None:
        self._engine = engine or _make_engine(db_path or DEFAULT_DB_PATH)
        self._lock = threading.Lock()
        self._subscribers: list[Callable[[str, Any], None]] = []

    @property
    def engine(self):
        return self._engine

    def init(self) -> None:
        SQLModel.metadata.create_all(self._engine)
        with Session(self._engine) as s:
            any_row = s.exec(select(Parameter)).first()
            if any_row is None:
                for row in _SEED:
                    s.add(Parameter(**row))
                s.commit()

    def get(self, key: str) -> Parameter:
        with Session(self._engine) as s:
            row = s.get(Parameter, key)
            if row is None:
                raise KeyError(key)
            return row

    def get_value(self, key: str) -> Any:
        row = self.get(key)
        return coerce(row, row.value_text)

    def set(self, key: str, value: Any) -> Any:
        """Persist ``value`` under ``key``; notify subscribers.

        Numeric values are clamped to the row's ``min``/``max`` if set.
        This protects non-slider callers (the wheel, direct admin writes,
        future API endpoints) from writing garbage like ``den=0`` that
        would crash the derived helpers.

        Returns the (coerced and possibly clamped) value.
        """
        with self._lock, Session(self._engine) as s:
            row = s.get(Parameter, key)
            if row is None:
                raise KeyError(key)
            coerced = coerce(row, value)
            if row.type in (ParamType.INT, ParamType.FLOAT):
                if row.min is not None and coerced < row.min:
                    coerced = type(coerced)(row.min)
                if row.max is not None and coerced > row.max:
                    coerced = type(coerced)(row.max)
            row.value_text = (
                ("true" if coerced else "false")
                if row.type is ParamType.BOOL
                else str(coerced)
            )
            s.add(row)
            s.commit()
        for cb in list(self._subscribers):
            try:
                cb(key, coerced)
            except Exception:  # noqa: BLE001 - subscriber faults must not break writes
                pass
        return coerced

    def iter_for_tab(self, tab: str) -> Iterable[Parameter]:
        with Session(self._engine) as s:
            stmt = (
                select(Parameter)
                .where(Parameter.tab == tab)
                .order_by(Parameter.order, Parameter.key)
            )
            return list(s.exec(stmt))

    def all(self) -> Iterable[Parameter]:
        with Session(self._engine) as s:
            return list(s.exec(select(Parameter).order_by(Parameter.order, Parameter.key)))

    def subscribe(self, cb: Callable[[str, Any], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(cb)

        def unsubscribe() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(cb)
                except ValueError:
                    pass

        return unsubscribe


def microsteps_per_revolution(params: Parameters) -> int:
    """Derived: how many microsteps the disk turns in one full revolution.

    Pure integer floor division so an unrepresentable geometry (e.g.
    odd numerator with even denominator) does not silently FP-round.
    """
    spr = int(params.get_value("motor.steps_per_rev"))
    num = int(params.get_value("drive.reduction_num"))
    den = int(params.get_value("drive.reduction_denom"))
    ms = int(params.get_value("driver.microstepping"))
    return (spr * num * ms) // den


def microsteps_per_slot(params: Parameters) -> int:
    """Derived: how many microsteps one slot advance moves the disk.

    Computed from the *revolution* count to avoid the previous
    truncation-per-slot-then-multiply round-tripping artefact.
    """
    slots = int(params.get_value("disk.slots"))
    return microsteps_per_revolution(params) // slots
