from __future__ import annotations

from pathlib import Path

import pytest

from diascan.db import (
    Parameter,
    Parameters,
    ParamType,
    coerce,
    format_push,
    microsteps_per_revolution,
    microsteps_per_slot,
)


@pytest.fixture
def params(tmp_path: Path) -> Parameters:
    p = Parameters(db_path=tmp_path / "test.db")
    p.init()
    return p


def test_seed_inserts_known_keys(params: Parameters) -> None:
    keys = {p.key for p in params.all()}
    expected = {
        "serial.port",
        "serial.baud",
        "motor.steps_per_rev",
        "drive.reduction_num",
        "drive.reduction_denom",
        "disk.slots",
        "disk.slot0_offset",
        "driver.microstepping",
        "driver.enable",
        "motion.direction",
        "motion.max_speed",
        "motion.acceleration",
        "motion.step_target",
        "liveview.fps",
        # UART-mode params
        "driver.uart_mode",
        "driver.rms_current_ma",
        "driver.idle_current_pct",
        "driver.stealthchop",
    }
    assert expected <= keys


def test_seed_is_idempotent(tmp_path: Path) -> None:
    p1 = Parameters(db_path=tmp_path / "x.db")
    p1.init()
    p1.set("motion.max_speed", 1234)
    p2 = Parameters(db_path=tmp_path / "x.db")
    p2.init()
    assert p2.get_value("motion.max_speed") == 1234


def test_iter_for_tab_filters(params: Parameters) -> None:
    arduino = [p.key for p in params.iter_for_tab("Arduino")]
    liveview = [p.key for p in params.iter_for_tab("Liveview")]
    assert "motion.max_speed" in arduino
    assert "liveview.fps" in liveview
    assert "motion.max_speed" not in liveview


def test_int_coercion_and_persistence(params: Parameters) -> None:
    params.set("motion.max_speed", "1500")
    assert params.get_value("motion.max_speed") == 1500
    assert isinstance(params.get_value("motion.max_speed"), int)


def test_bool_coercion(params: Parameters) -> None:
    params.set("driver.enable", "true")
    assert params.get_value("driver.enable") is True
    params.set("driver.enable", 0)
    assert params.get_value("driver.enable") is False


def test_enum_round_trip(params: Parameters) -> None:
    params.set("driver.microstepping", "8")
    assert params.get_value("driver.microstepping") == "8"


def test_subscribe_fires_on_set(params: Parameters) -> None:
    events: list[tuple[str, object]] = []
    params.subscribe(lambda k, v: events.append((k, v)))
    params.set("motion.max_speed", 1800)
    assert ("motion.max_speed", 1800) in events


def test_format_push_for_bool_emits_0_or_1() -> None:
    p = Parameter(
        key="driver.enable",
        label="x",
        type=ParamType.BOOL,
        value_text="false",
        push_cmd="EN {v}",
    )
    assert format_push(p, True) == "EN 1"
    assert format_push(p, False) == "EN 0"


def test_format_push_returns_none_when_no_push_cmd() -> None:
    p = Parameter(key="x", label="x", type=ParamType.INT, value_text="0")
    assert format_push(p, 7) is None


def test_microsteps_per_slot_default(params: Parameters) -> None:
    # 200 * 60 / 16 * 16 / 4 = 3000
    assert microsteps_per_slot(params) == 3000


def test_microsteps_per_revolution_is_slot_times_slots(params: Parameters) -> None:
    assert microsteps_per_revolution(params) == 3000 * 4


def test_unknown_key_raises(params: Parameters) -> None:
    with pytest.raises(KeyError):
        params.get("not.a.real.key")


def test_coerce_handles_float_to_int() -> None:
    p = Parameter(key="x", label="x", type=ParamType.INT, value_text="0")
    assert coerce(p, "12.0") == 12


def test_coerce_int_rounds_instead_of_truncating() -> None:
    """Regression: previously `int(float("12.7"))` silently truncated to 12."""
    p = Parameter(key="x", label="x", type=ParamType.INT, value_text="0")
    assert coerce(p, "12.7") == 13
    assert coerce(p, "12.4") == 12
    assert coerce(p, "-0.6") == -1


def test_format_push_rejects_newline_injection() -> None:
    """Regression: a malicious ENUM choice could smuggle a second command."""
    from diascan.db import format_push

    p = Parameter(
        key="x", label="x", type=ParamType.ENUM,
        value_text="16",
        push_cmd="MS {v}",
    )
    with pytest.raises(ValueError):
        format_push(p, "16\nEN 0")
    with pytest.raises(ValueError):
        format_push(p, "16\rEN 0")


def test_microsteps_per_revolution_uses_integer_math(params: Parameters) -> None:
    """Regression: previously did `int(spr * num * ms / (den * slots))` —
    floor-divide via `//` keeps non-divisible geometries deterministic."""
    from diascan.db import microsteps_per_revolution
    # 200 * 60 * 16 // 16 = 12000 (matches default)
    assert microsteps_per_revolution(params) == 12_000


def test_microsteps_per_revolution_handles_odd_ratio(params: Parameters) -> None:
    params.set("drive.reduction_num", 17)  # non-divisible by 16
    from diascan.db import microsteps_per_revolution
    # 200 * 17 * 16 // 16 = 3400 — exact
    assert microsteps_per_revolution(params) == 3400
