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
        "driver.type",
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


def test_driver_type_seed_offers_both_drivers(params: Parameters) -> None:
    """The Flash button picks an env from `driver.type`. The seeded
    choices must include the two supported builds."""
    import json as _json
    p = params.get("driver.type")
    assert _json.loads(p.choices_json or "[]") == ["tmc2208", "uln2003"]
    # Default is TMC2208 (the existing hardware) so users with that
    # setup don't need to touch anything.
    assert params.get_value("driver.type") == "tmc2208"


def test_tmc_only_rows_carry_visible_when(params: Parameters) -> None:
    """Per-row visibility predicates: TMC2208-specific params should
    declare `visible_when=driver.type=tmc2208` so they disappear under
    ULN2003. Pin the seed so the visibility-filtering UX can't regress."""
    tmc_only = {
        "driver.microstepping",
        "driver.uart_mode",
        "driver.rms_current_ma",
        "driver.idle_current_pct",
        "driver.stealthchop",
    }
    for key in tmc_only:
        p = params.get(key)
        assert p.visible_when == "driver.type=tmc2208", (
            f"{key} should be gated on driver.type=tmc2208 (got "
            f"{p.visible_when!r})"
        )
    # And cross-driver params should NOT carry the gate.
    always_visible = {
        "driver.enable", "motion.direction", "motion.max_speed",
        "motion.acceleration", "motion.step_target",
    }
    for key in always_visible:
        p = params.get(key)
        assert not p.visible_when, (
            f"{key} should be visible for both drivers (visible_when="
            f"{p.visible_when!r})"
        )


def test_visible_predicate_matches(params: Parameters) -> None:
    from diascan.web.renderer import _visible
    assert params.get_value("driver.type") == "tmc2208"
    assert _visible(params.get("driver.microstepping"), params) is True
    assert _visible(params.get("driver.uart_mode"), params) is True
    # Flip the driver and re-check.
    params.set("driver.type", "uln2003")
    assert _visible(params.get("driver.microstepping"), params) is False
    assert _visible(params.get("driver.uart_mode"), params) is False
    # No-gate rows always visible.
    assert _visible(params.get("motion.max_speed"), params) is True


def test_visible_predicate_fails_open_for_unknown_keys() -> None:
    """A typo in `visible_when` shouldn't hide the row from the UI."""
    # Create an in-memory Parameters with a single row.
    import tempfile

    from diascan.db import Parameter as P
    from diascan.web.renderer import _visible
    with tempfile.TemporaryDirectory() as d:
        ps = Parameters(db_path=Path(d) / "v.db")
        ps.init()
        p = P(key="x", label="x", type=ParamType.INT, value_text="0",
              visible_when="does.not.exist=42")
        assert _visible(p, ps) is True


def test_seed_is_idempotent(tmp_path: Path) -> None:
    p1 = Parameters(db_path=tmp_path / "x.db")
    p1.init()
    p1.set("motion.max_speed", 1234)
    p2 = Parameters(db_path=tmp_path / "x.db")
    p2.init()
    assert p2.get_value("motion.max_speed") == 1234


def test_init_reconciles_metadata_for_existing_rows(tmp_path: Path) -> None:
    """Regression: when the seed table grows a new metadata field
    (e.g. `visible_when`), already-seeded rows must pick it up on
    next init() — otherwise the UI keeps showing TMC-only rows under
    a ULN2003 driver because the predicate was never written to disk.

    User-tuned `value_text` must still be preserved across the
    reconciliation.
    """
    from sqlmodel import Session

    from diascan.db import Parameter

    db_path = tmp_path / "reconcile.db"
    p1 = Parameters(db_path=db_path)
    p1.init()
    # Tune a value, then stomp the metadata to simulate "seeded by older
    # code that didn't know about visible_when".
    p1.set("driver.microstepping", "8")
    with Session(p1.engine) as s:
        row = s.get(Parameter, "driver.microstepping")
        assert row is not None
        row.visible_when = None
        row.help = "old stale help text"
        s.add(row)
        s.commit()

    # New Parameters instance re-runs init() — must reconcile metadata
    # without touching the user's value.
    p2 = Parameters(db_path=db_path)
    p2.init()
    refreshed = p2.get("driver.microstepping")
    assert refreshed.visible_when == "driver.type=tmc2208"
    assert refreshed.help and refreshed.help != "old stale help text"
    assert p2.get_value("driver.microstepping") == "8"  # value preserved


def test_init_inserts_missing_keys_into_existing_db(tmp_path: Path) -> None:
    """Regression: when the seed gains a new row in a code update, the next
    init() against an existing DB must insert it instead of silently
    skipping (the old behaviour was 'seed only when table is empty')."""
    from sqlmodel import Session

    from diascan.db import Parameter

    db_path = tmp_path / "upgrade.db"
    p1 = Parameters(db_path=db_path)
    p1.init()
    # Simulate "this DB was seeded by an older code version" by deleting
    # one of the rows the current seed defines.
    with Session(p1.engine) as s:
        row = s.get(Parameter, "driver.type")
        assert row is not None  # sanity: seeded fine the first time
        s.delete(row)
        s.commit()
    # New Parameters instance re-runs init() and must re-insert the row.
    p2 = Parameters(db_path=db_path)
    p2.init()
    assert p2.get_value("driver.type") == "tmc2208"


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


def test_microsteps_per_revolution_uses_2_for_uln2003(params: Parameters) -> None:
    """Under ULN2003 the firmware runs half-step mode; the per-rev count
    must use a factor of 2 regardless of what driver.microstepping is."""
    from diascan.db import microsteps_per_revolution
    params.set("driver.type", "uln2003")
    params.set("driver.microstepping", "16")   # should be ignored
    params.set("motor.steps_per_rev", 2048)
    params.set("drive.reduction_num", 1)
    params.set("drive.reduction_denom", 1)
    # 2048 full steps × 2 half-steps each = 4096 firmware-level steps/rev
    assert microsteps_per_revolution(params) == 4096


def test_driver_presets_carry_motion_tuning(params: Parameters) -> None:
    """Each preset bundles snappy motion defaults so Apply defaults
    leaves the rig actually moving briskly, not just geometrically
    correct."""
    from diascan.db import DRIVER_PRESETS
    for dt, preset in DRIVER_PRESETS.items():
        assert "motion.max_speed" in preset, f"{dt} missing motion.max_speed"
        assert "motion.acceleration" in preset, f"{dt} missing motion.acceleration"
        # Sanity bounds — too low = sluggish, too high = missed steps.
        assert preset["motion.max_speed"] >= 500
        assert preset["motion.acceleration"] >= preset["motion.max_speed"]


def test_apply_driver_preset_uln2003_gives_90_degrees_per_step(
    params: Parameters,
) -> None:
    """Pin the ULN2003 preset: motor.steps_per_rev / disk.slots must
    equal motion.step_target, so one Step press rotates exactly one
    slot (= 90° on a 4-slot disk).
    """
    from diascan.db import DRIVER_PRESETS, apply_driver_preset
    apply_driver_preset(params, "uln2003")
    spr = params.get_value("motor.steps_per_rev")
    slots = params.get_value("disk.slots")
    step_target = params.get_value("motion.step_target")
    assert step_target * slots == spr
    # And the preset numerically: 2048 / 4 = 512.
    assert DRIVER_PRESETS["uln2003"]["motion.step_target"] == 512


def test_apply_driver_preset_skips_already_correct(params: Parameters) -> None:
    from diascan.db import apply_driver_preset
    apply_driver_preset(params, "uln2003")
    # Second call should change nothing.
    assert apply_driver_preset(params, "uln2003") == 0


def test_microsteps_per_revolution_handles_odd_ratio(params: Parameters) -> None:
    params.set("drive.reduction_num", 17)  # non-divisible by 16
    from diascan.db import microsteps_per_revolution
    # 200 * 17 * 16 // 16 = 3400 — exact
    assert microsteps_per_revolution(params) == 3400
