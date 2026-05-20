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
    # Optional visibility condition: a string of the form "key=value"
    # (e.g. ``driver.type=tmc2208``). The renderer skips the row when
    # the named param's current value differs. Empty / None = always show.
    visible_when: str | None = None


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
     "min": 1, "max": 8192, "step": 1,
     "group": "Mechanics", "tab": "Arduino", "order": 100,
     "help": ("Step count per output revolution. NEMA 17 at 1.8° → 200. "
              "28BYJ-48 + ULN2003 (half-step, as the firmware uses) → 4076.")},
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

    # Driver — type selector. Compile-time switch: the *Flash firmware*
    # button picks the matching PlatformIO env from this value.
    {"key": "driver.type", "label": "Driver type",
     "type": ParamType.ENUM, "value_text": "tmc2208",
     "choices_json": json.dumps(["tmc2208", "uln2003"]),
     "group": "Driver", "tab": "Arduino", "order": 190,
     "help": (
         "`tmc2208` → NEMA 17 via STEP/DIR/EN/MS1/MS2 (+ optional UART). "
         "`uln2003` → 28BYJ-48 via IN1–IN4. Changing this and clicking "
         "*Flash firmware* uploads the matching build env."
     )},

    # Driver — pin mode (TMC2208 only; ULN2003 has no microstepping)
    {"key": "driver.microstepping", "label": "Microstepping",
     "type": ParamType.ENUM, "value_text": "16",
     "choices_json": json.dumps(["2", "4", "8", "16", "32", "64", "128", "256"]),
     "unit": "×",
     "group": "Driver", "tab": "Arduino", "order": 200,
     "push_cmd": "MS {v}",
     "visible_when": "driver.type=tmc2208",
     "help": "1/2…1/16 work in pin mode (MS1/MS2). 1/32 and finer require UART mode."},
    # `driver.enable` is meaningful on both drivers (TMC2208 toggles the
    # EN line, ULN2003 just blinks the status LED) — always visible.
    {"key": "driver.enable", "label": "Driver enabled",
     "type": ParamType.BOOL, "value_text": "false",
     "group": "Driver", "tab": "Arduino", "order": 210,
     "push_cmd": "EN {v}",
     "help": "When disabled, the motor is free to be rotated by hand."},
    {"key": "motion.direction", "label": "Reverse direction",
     "type": ParamType.BOOL, "value_text": "false",
     "group": "Driver", "tab": "Arduino", "order": 220,
     "push_cmd": "DIR {v}"},

    # Driver — UART mode (TMC2208 only)
    {"key": "driver.uart_mode", "label": "TMC2208 UART mode",
     "type": ParamType.BOOL, "value_text": "false",
     "group": "Driver (UART, optional)", "tab": "Arduino", "order": 300,
     "push_cmd": "UART {v}",
     "visible_when": "driver.type=tmc2208",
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
     "visible_when": "driver.type=tmc2208",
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
     "visible_when": "driver.type=tmc2208",
     "help": "Hold current as a percentage of run current. Lower = less heat at standstill."},
    {"key": "driver.stealthchop", "label": "StealthChop (quiet)",
     "type": ParamType.BOOL, "value_text": "true",
     "group": "Driver (UART, optional)", "tab": "Arduino", "order": 330,
     "push_cmd": "STEALTH {v}",
     "visible_when": "driver.type=tmc2208",
     "help": "On = StealthChop2 (silent, lower torque at speed). Off = SpreadCycle."},

    # Motion profile (live-tuning during a STEP). Defaults aimed at
    # the TMC2208/NEMA17 path; the ULN2003 preset drops them to values
    # the 28BYJ-48 can actually sustain.
    {"key": "motion.max_speed", "label": "Max speed",
     "type": ParamType.INT, "value_text": "6000", "unit": "steps/s",
     "min": 50, "max": 10000, "step": 50,
     "group": "Motion", "tab": "Arduino", "order": 300,
     "push_cmd": "RT_SPD {v}",
     "help": (
         "Cruise speed in firmware steps/s (µsteps under TMC2208, "
         "half-steps under ULN2003). The 28BYJ-48's coil L/R time "
         "constant (~0.83 ms) caps its sustainable half-step rate at "
         "around 2400 PPS; above that the coil can't ramp current "
         "fast enough between steps and the rotor desyncs. The slider's "
         "upper bound is reduced to 2300 automatically when the ULN2003 "
         "driver is selected (a ~4 % safety margin below the observed "
         "missed-step threshold)."
     )},
    {"key": "motion.acceleration", "label": "Acceleration",
     "type": ParamType.INT, "value_text": "12000", "unit": "steps/s²",
     "min": 50, "max": 40000, "step": 50,
     "group": "Motion", "tab": "Arduino", "order": 310,
     "push_cmd": "RT_ACC {v}",
     "help": (
         "Higher = snappier ramps but more risk of missed steps when "
         "the motor's torque can't keep up with the angular acceleration. "
         "Capped at 23000 under ULN2003."
     )},
    {"key": "motion.step_target", "label": "Step distance",
     "type": ParamType.INT, "value_text": "50", "unit": "full steps",
     "min": 1, "max": 5000, "step": 1,
     "group": "Motion", "tab": "Arduino", "order": 320,
     "help": (
         "Whole motor steps moved by one press of 'Step'. The host "
         "multiplies by the driver's subdivision factor before sending "
         "to the firmware: ×N for TMC2208 at 1/N microstepping, ×2 for "
         "ULN2003 (half-step mode). For the 28BYJ-48 + ULN2003 with a "
         "1:64 gearbox (2048 full steps per output revolution), 512 ≈ "
         "90°. For a NEMA 17 (200 steps/rev), 50 ≈ 90°."
     )},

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
        """Create tables (if needed), add columns, insert/reconcile seed rows.

        Idempotent and additive on four levels:
        1. ``create_all`` creates the table if the file is new.
        2. ``_ensure_schema`` adds new columns introduced by code updates
           (SQLAlchemy ``create_all`` won't ALTER an existing table).
        3. Missing seed rows are inserted.
        4. Existing rows have their **static metadata** (label, help,
           push_cmd, choices_json, visible_when, min/max/step/unit,
           group/tab/order, type) refreshed from ``_SEED``. The user's
           tuned ``value_text`` is left untouched. This means a code
           update that adds (say) a ``visible_when`` predicate to an
           already-seeded row picks up the new value on next launch
           instead of silently keeping the stale metadata.
        """
        SQLModel.metadata.create_all(self._engine)
        self._ensure_schema()
        with Session(self._engine) as s:
            existing = {p.key: p for p in s.exec(select(Parameter)).all()}
            for row in _SEED:
                key = row["key"]
                if key not in existing:
                    s.add(Parameter(**row))
                    continue
                # Reconcile static metadata; preserve the user's value.
                p = existing[key]
                for col, val in row.items():
                    if col in ("key", "value_text"):
                        continue
                    if getattr(p, col, None) != val:
                        setattr(p, col, val)
                s.add(p)
            s.commit()

    def _ensure_schema(self) -> None:
        """Add any columns that newer code declares but the on-disk schema lacks.

        SQLite tolerates ALTER TABLE ADD COLUMN cheaply. All new columns
        in this codebase have been added nullable, so no default values
        need backfilling. If a future change adds a NOT NULL column, this
        helper would need extending — keep it simple for now.
        """
        from sqlalchemy import inspect, text

        insp = inspect(self._engine)
        if "parameter" not in insp.get_table_names():
            return
        have = {c["name"] for c in insp.get_columns("parameter")}
        want = {c.name: c for c in Parameter.__table__.columns}
        for name in want.keys() - have:
            col = want[name]
            col_type = col.type.compile(self._engine.dialect)
            with self._engine.begin() as conn:
                conn.execute(
                    text(f"ALTER TABLE parameter ADD COLUMN {name} {col_type}")
                )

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
    """Derived: firmware-level steps per disk revolution.

    The "ms" factor depends on the active driver — TMC2208 uses the
    configured microstepping count, ULN2003 always uses 2 (firmware
    drives the 28BYJ-48 in half-step mode and ignores
    ``driver.microstepping`` entirely). Without this driver-aware
    branch the wheel's angle-to-firmware-step math would be wrong by
    a factor of ``microstepping / 2`` under ULN2003.

    Pure integer floor division so an unrepresentable geometry (e.g.
    odd numerator with even denominator) does not silently FP-round.
    """
    spr = int(params.get_value("motor.steps_per_rev"))
    num = int(params.get_value("drive.reduction_num"))
    den = int(params.get_value("drive.reduction_denom"))
    if params.get_value("driver.type") == "uln2003":
        ms = 2
    else:
        ms = int(params.get_value("driver.microstepping"))
    return (spr * num * ms) // den


# Per-driver "preset" parameter values applied by the *Apply defaults*
# button. Each preset assumes the canonical hardware for that driver
# (NEMA 17 + belt for TMC2208, 28BYJ-48 with no external reduction for
# ULN2003) and configures the geometry so one Step-button press rotates
# the 4-slot disk by exactly 90°.
DRIVER_PRESETS: dict[str, dict[str, Any]] = {
    "tmc2208": {
        "motor.steps_per_rev": 200,     # NEMA 17 at 1.8°/step
        "drive.reduction_num": 60,      # 60:16 belt as on the rig
        "drive.reduction_denom": 16,
        "disk.slots": 4,
        # one slot = 200 * 60/16 / 4 = 187.5 full steps → 188 ≈ 90.24°
        "motion.step_target": 188,
        "driver.microstepping": "16",
        # NEMA 17 in StealthChop comfortably runs at several kHz step
        # rate; these are conservative-but-snappy on a Uno.
        "motion.max_speed": 6000,
        "motion.acceleration": 12000,
    },
    "uln2003": {
        "motor.steps_per_rev": 2048,    # 28BYJ-48 full-step count (clean ÷4)
        "drive.reduction_num": 1,       # direct couple — gearbox is internal
        "drive.reduction_denom": 1,
        "disk.slots": 4,
        # one slot = 2048 / 4 = 512 full steps → exactly 90°
        "motion.step_target": 512,
        # 28BYJ-48 datasheet caps half-step at ~600 PPS continuous, but
        # the gearbox-no-load case tolerates 700+ for short bursts.
        # Acceleration well above the datasheet PPS gives sub-second
        # 90° moves with crisp ramps.
        "motion.max_speed": 700,
        "motion.acceleration": 3000,
    },
}


def apply_driver_preset(params: Parameters, driver_type: str) -> int:
    """Write the canonical preset values for ``driver_type`` to the DB.

    Returns the count of rows actually changed. Skips keys whose value
    already matches the preset, so the subscriber notification storm is
    proportional to what truly changed.
    """
    preset = DRIVER_PRESETS.get(driver_type, {})
    changes = 0
    for key, value in preset.items():
        try:
            current = params.get_value(key)
        except KeyError:
            continue
        if str(current) == str(value):
            continue
        params.set(key, value)
        changes += 1
    return changes


def microsteps_per_slot(params: Parameters) -> int:
    """Derived: how many microsteps one slot advance moves the disk.

    Computed from the *revolution* count to avoid the previous
    truncation-per-slot-then-multiply round-tripping artefact.
    """
    slots = int(params.get_value("disk.slots"))
    return microsteps_per_revolution(params) // slots
