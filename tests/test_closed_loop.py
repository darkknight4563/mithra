"""Closed-loop acceptance tests: real Controller (1 s) vs IslandPlant (2 ms).

Asserts the three commissioning acceptance tests and hard pass criteria from
``docs/AI-TIER-REFERENCE.md`` on every CI run (synthetic model, indicative
parameters):
  1. Genset trip (81U relay + grid-forming BESS + 1 s target policy)
  2. AI step (training load swings + cold job start via Controller.precap_gpus)
  3. Fuel-gas sag (3.0 -> 1.8 MW over 60 s, with and without BESS)
"""

from __future__ import annotations

from app.sim.harness import run_closed_loop
from app.sim.plant import SITE


def test_acceptance_1_genset_trip_twospeed_with_bess():
    """Genset trip: AI survives, nadir >= 57.0 Hz, 81U trips 52-M, recovers <= 5 s."""
    res = run_closed_loop(
        event="trip",
        policy="target",
        bess_kw=500.0,
        relay_enabled=True,
        # 5% of 500 kW BESS rating avoids mistaking single-genset droop settling
        # tail (tau ~ 10 s) for a sustained capacity deficit.
        bess_discharge_threshold_kw=25.0,
        physics_dt=0.002,
        loop_interval=1,
        dur=60.0,
    )
    assert res.survived is True
    assert res.nadir >= 57.0, res.nadir
    assert res.peak < 66.0, res.peak
    assert res.relay_opened is True
    assert res.relay_reclose_t is not None
    # Hz must return inside +/- 0.3 Hz within 5 s of the trip.
    assert res.recovery_s is not None and res.recovery_s <= 5.0, res.recovery_s
    # After feeder reclose, target policy restores miners at bounded ramp rate.
    assert res.miners_final_kw > 150.0


def test_acceptance_2a_ai_training_swings_with_bess():
    """AI swings (30% <-> 100%) with 500 kW BESS hold 59.7-60.3 Hz and never trip 81U."""
    res = run_closed_loop(
        event="gpu",
        policy="target",
        bess_kw=500.0,
        relay_enabled=True,
        physics_dt=0.002,
        loop_interval=1,
        dur=30.0,
    )
    assert res.survived is True
    assert res.relay_opened is False
    assert res.nadir > 59.3, res.nadir
    assert res.nadir >= 59.7, res.nadir
    assert res.peak <= 60.3, res.peak


def test_acceptance_2b_ai_cold_job_start_precap_and_stepped_release():
    """Cold job start with precap_gpus releases in <= 50 kW steps with Hz > 59.3."""
    precapped = {"done": False}

    def gpu_cold_start(t: float) -> float:
        # Prolog applies pre-cap at t=2.5 s; job launches immediately after at t=3.0 s.
        return 0.3 * SITE.gpu_kw if t < 3.0 else SITE.gpu_kw

    def apply_precap(t: float, controller, _plant) -> None:
        if not precapped["done"] and t >= 2.0:
            controller.precap_gpus(250.0)
            precapped["done"] = True

    res = run_closed_loop(
        event="gpu",
        policy="target",
        bess_kw=500.0,
        relay_enabled=True,
        use_gpu_driver=True,
        gpu_fn=gpu_cold_start,
        on_tick_before=apply_precap,
        physics_dt=0.002,
        loop_interval=1,
        dur=80.0,
    )
    assert res.survived is True
    assert res.relay_opened is False
    assert res.nadir > 59.3, res.nadir
    assert res.gpu_precap_released is True
    assert len(res.gpu_limit_steps_kw) >= 4
    assert all(step <= 50.5 for step in res.gpu_limit_steps_kw), res.gpu_limit_steps_kw


def test_acceptance_3a_fuel_sag_target_policy_no_bess():
    """Fuel sag (3.0 -> 1.8 MW): 1 s target policy holds +/- 0.3 Hz with no AI loss."""
    res = run_closed_loop(
        event="gas",
        policy="target",
        bess_kw=0.0,
        relay_enabled=True,
        physics_dt=0.002,
        loop_interval=1,
        dur=120.0,
    )
    assert res.survived is True
    assert res.nadir >= 59.7, res.nadir
    assert res.peak <= 60.3, res.peak
    assert res.max_target_lag_ticks <= 2


def test_acceptance_3b_fuel_sag_with_bess_does_not_mask_deficit():
    """Fuel sag behind a BESS: battery does not sustain discharge past deficit limit."""
    res = run_closed_loop(
        event="gas",
        policy="target",
        bess_kw=500.0,
        relay_enabled=True,
        physics_dt=0.002,
        loop_interval=1,
        bess_discharge_seconds=5.0,
        report_capacity=True,
        dur=120.0,
    )
    assert res.survived is True
    assert res.nadir >= 59.7, res.nadir
    assert res.peak <= 60.3, res.peak
    # Hard limit: BESS not left discharging > BESS_DISCHARGE_SECONDS + 1 tick.
    assert res.max_bess_discharge_streak_s <= 6.0, res.max_bess_discharge_streak_s


def test_negative_control_legacy_fails_fuel_sag_and_nobess_swings_dip_below_59_3():
    """Negative controls match AI-TIER-REFERENCE.md: legacy loses bus; no-BESS swings fail."""
    legacy_gas = run_closed_loop(
        event="gas",
        policy="legacy",
        bess_kw=0.0,
        relay_enabled=False,
        physics_dt=0.01,
        loop_interval=10,
        dur=120.0,
    )
    assert legacy_gas.survived is False

    nobess_gpu = run_closed_loop(
        event="gpu",
        policy="target",
        bess_kw=0.0,
        relay_enabled=False,
        physics_dt=0.002,
        loop_interval=1,
        dur=20.0,
    )
    assert nobess_gpu.nadir < 59.3
