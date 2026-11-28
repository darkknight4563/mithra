"""Tests for the opt-in "target" control policy."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.models import BessReading, PlcReading
from app.services.bess import BessInterface
from app.services.controller import Controller, build_controller, miner_target_kw
from app.services.miners import MinerService
from app.services.plc import PlcInterface

from .conftest import FakeClock

T0 = datetime(2026, 11, 28, tzinfo=timezone.utc)


class SitePlc(PlcInterface):
    """PLC stub with settable kW, Hz, capacity inputs and reading age."""

    def __init__(self, now, hz=60.0, kw=80.0, units_online=None, fuel_limited_kw=None):
        """Store the reading fields; ``now`` stamps each reading."""
        self.now = now
        self.hz = hz
        self.kw = kw
        self.units_online = units_online
        self.fuel_limited_kw = fuel_limited_kw
        self.age_s = 0.0

    def read_power(self) -> PlcReading:
        """Return an OK reading stamped ``age_s`` seconds in the past."""
        return PlcReading(
            timestamp=self.now() - timedelta(seconds=self.age_s),
            generator_kw=self.kw,
            frequency_hz=self.hz,
            units_online=self.units_online,
            fuel_limited_kw=self.fuel_limited_kw,
        )


class StubBess(BessInterface):
    """Battery stub stamped with the test clock."""

    def __init__(self, now, power_kw=0.0, soc_pct=80.0):
        """Store power, SOC and the clock."""
        self.now = now
        self.power_kw = power_kw
        self.soc_pct = soc_pct

    def read(self) -> BessReading:
        """Return the configured reading stamped now."""
        return BessReading(timestamp=self.now(), power_kw=self.power_kw, soc_pct=self.soc_pct)


def _site(bess_kw=None, **kw):
    """Target-policy controller on a 2 x 60 kW site at 60 Hz with a fake clock.

    Default fleet: miners 1-24 ON (~73 kW), 25-32 OFF, 33 ERROR.
    """
    clock = FakeClock()

    def now():
        return T0 + timedelta(seconds=clock())

    plc = SitePlc(now)
    bess = StubBess(now, power_kw=bess_kw) if bess_kw is not None else None
    params = dict(
        plc=plc,
        miners=MinerService(boot_seconds=0),
        buffer_factor=0.85,
        hysteresis=0.05,
        loop_interval=1,
        nominal_hz=60.0,
        control_policy="target",
        bess=bess,
        genset_rated_kw=60.0,
        gensets_installed=2,
        restore_ramp_kw=10.0,
        stale_after_s=30.0,
        stale_target_kw=40.0,
        bess_discharge_threshold_kw=5.0,
        bess_discharge_seconds=5.0,
        now=now,
    )
    params.update(kw)
    return Controller(**params), plc, bess, clock


def _on_ids(ctrl):
    return [m.id for m in ctrl.miners.list_miners() if m.status in ("ON", "BOOTING")]


# ---- target computation -----------------------------------------------------


def test_miner_target_formula_reference_site():
    """2 x 1.5 MW, 680 kW priority, 1.31 MW fleet: the model's numbers."""
    args = dict(headroom=0.85, reserved_kw=680.0, fleet_max_kw=1310.0, mining_load_kw=1000.0)
    assert miner_target_kw(3000.0, **args) == 1310.0  # 1870 clamped to the fleet
    assert miner_target_kw(1500.0, **args) == pytest.approx(595.0)  # one unit lost
    assert miner_target_kw(500.0, **args) == 0.0  # clamped at zero
    # Sustained 300 kW discharge: cut to at most load minus the deficit.
    assert miner_target_kw(3000.0, battery_deficit_kw=300.0, **args) == pytest.approx(700.0)
    assert miner_target_kw(1500.0, battery_deficit_kw=300.0, **args) == pytest.approx(295.0)


def test_capacity_from_rating_units_and_fuel_limit():
    """Rating x online units (all installed if unreported), capped by fuel."""
    ctrl, plc, _, _ = _site()
    reading = plc.read_power()
    assert ctrl.available_capacity_kw(reading) == 120.0
    reading.units_online = 1
    assert ctrl.available_capacity_kw(reading) == 60.0
    reading.units_online = 2
    reading.fuel_limited_kw = 90.0
    assert ctrl.available_capacity_kw(reading) == 90.0
    ctrl.genset_rated_kw = 0.0  # no rating: measured kW stands in
    reading.fuel_limited_kw = None
    assert ctrl.available_capacity_kw(reading) == plc.kw


# ---- shedding and restore ------------------------------------------------------


def test_one_tick_sheds_many_miners_lowest_priority_first():
    """Losing a genset sheds to target in a single tick, not one miner per tick."""
    ctrl, plc, _, _ = _site()
    before = _on_ids(ctrl)
    plc.units_online = 1  # target = 0.85 x 60 = 51 kW, load ~73 kW

    assert ctrl.tick() == "REMOVE"

    after = _on_ids(ctrl)
    assert len(before) - len(after) >= 5
    assert after == before[: len(after)]  # highest priority numbers went first
    assert ctrl.state.mining_load_kw <= ctrl.state.target_kw == 51.0


def test_restore_is_bounded_per_tick_and_stops_at_target():
    """Restores add at most restore_ramp_kw per tick and stay under target."""
    ctrl, plc, _, _ = _site()
    plc.fuel_limited_kw = 100.0  # target = 85 kW, load ~73 kW
    load = sum(m.power_kw for m in ctrl.miners.list_miners() if m.status == "ON")

    assert ctrl.tick() == "ADD"
    added = ctrl.state.mining_load_kw - load
    assert 0 < added <= 10.0

    for _ in range(10):
        ctrl.tick()
    assert ctrl.state.mining_load_kw <= 85.0 * (1 - 0.05)


def test_restore_blocked_unless_frequency_healthy():
    """No restores while frequency is below the add margin."""
    ctrl, plc, _, _ = _site()
    plc.hz = 59.5  # HOLD at 60 Hz nominal
    before = _on_ids(ctrl)
    assert ctrl.tick() == "NONE"
    assert _on_ids(ctrl) == before


def test_restore_blocked_at_low_state_of_charge():
    """A depleted battery blocks restores even with headroom and no discharge."""
    ctrl, _, bess, _ = _site(bess_kw=0.0)
    bess.soc_pct = 10.0
    before = _on_ids(ctrl)
    assert ctrl.tick() == "NONE"
    assert _on_ids(ctrl) == before


# ---- battery masking -----------------------------------------------------------


def test_battery_masking_sheds_on_sustained_discharge():
    """Battery holds a steady 59.76 Hz while discharging: target policy sheds.

    Frequency alone looks healthy (above the 59.7 Hz add margin), so a
    frequency-only rule never sheds; the battery reading exposes the deficit.
    """
    ctrl, plc, bess, clock = _site(bess_kw=20.0)
    plc.hz = 59.76
    before = _on_ids(ctrl)

    assert ctrl.tick() == "NONE"  # discharge not yet sustained, no restore either
    assert _on_ids(ctrl) == before
    clock.advance(5)
    load = ctrl.state.mining_load_kw

    assert ctrl.tick() == "REMOVE"
    assert ctrl.state.mining_load_kw <= load - 20.0
    assert any("battery discharging" in e.message for e in ctrl.recent_logs())

    legacy = Controller(
        plc=SitePlc(plc.now, hz=59.76, kw=300.0),
        miners=MinerService(boot_seconds=0),
        buffer_factor=0.90,
        hysteresis=0.05,
        loop_interval=10,
        nominal_hz=60.0,
    )
    assert legacy.tick() != "REMOVE"  # frequency-only control is blind here


def test_short_discharge_does_not_shed():
    """A discharge that ends before the hold time is the battery doing its job."""
    ctrl, _, bess, clock = _site(bess_kw=20.0)
    assert ctrl.tick() == "NONE"
    clock.advance(3)
    bess.power_kw = 0.0
    ctrl.tick()  # battery idle: may restore, must not shed
    clock.advance(3)
    bess.power_kw = 20.0
    before = _on_ids(ctrl)
    assert ctrl.tick() == "NONE"  # timer restarted: 6 s of history, 0 s sustained
    assert _on_ids(ctrl) == before


# ---- stale data --------------------------------------------------------------------


def test_stale_data_sheds_to_conservative_target_and_holds():
    """Old readings: shed to stale_target_kw, then never add while stale."""
    ctrl, plc, _, _ = _site()
    plc.age_s = 60.0

    assert ctrl.tick() == "REMOVE"
    assert ctrl.state.data_stale is True
    assert ctrl.state.mining_load_kw <= 40.0
    held = _on_ids(ctrl)
    assert ctrl.tick() == "NONE"
    assert _on_ids(ctrl) == held


def test_stale_battery_reading_counts_as_stale():
    """A stale BESS reading is as untrustworthy as a stale genset reading."""
    ctrl, _, bess, _ = _site(bess_kw=0.0)
    now = bess.now
    bess.now = lambda: now() - timedelta(seconds=60)
    assert ctrl.tick() == "REMOVE"
    assert ctrl.state.data_stale is True


# ---- shared behaviour and config -----------------------------------------------------


def test_failsafe_still_applies_under_target_policy():
    """A FAULT reading trips every miner regardless of policy."""
    ctrl, plc, _, _ = _site()
    plc.kw = 0.0
    assert ctrl.tick() == "FAILSAFE"
    assert _on_ids(ctrl) == []


def test_default_policy_is_legacy_and_interval_floor_is_one_second():
    """Opt-in only; loop interval accepts 1 s and rejects 0."""
    s = Settings()
    assert s.control_policy == "legacy"
    assert build_controller(s).state.control_policy == "legacy"
    assert Settings(loop_interval=1).loop_interval == 1
    with pytest.raises(ValidationError):
        Settings(loop_interval=0)
