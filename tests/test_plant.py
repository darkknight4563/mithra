"""Parity and physics tests for the Python island-bus plant model (app/sim/plant.py).

Reference values were captured directly from ``model.mjs`` (28 Nov 2026
reference site, synthetic model / indicative parameters). Every event must match
``model.mjs`` within 0.05 Hz (acceptance criterion in MITHRA-STATUS-AND-GAPS.md);
in practice floating-point parity is far tighter (~1e-4 Hz).
"""

from __future__ import annotations

import pytest

from app.sim.plant import ARCH, EVENTS, SITE, IslandPlant, SiteParams, simulate

# (event, arch, bess_kw, survived, collapsed, nadir, peak, nadir_late, peak_late, rows)
MODEL_MJS_CASES = [
    ("trip", "today", 0, False, 2.32, 53.968529, 60.0, 60.0, 60.0, 1201),
    ("trip", "fast", 0, False, 2.32, 53.968529, 60.0, 60.0, 60.0, 1201),
    ("trip", "twospeed", 0, True, None, 55.503484, 61.699173, 59.548665, 60.151416, 1201),
    ("trip", "twospeed", 400, True, None, 57.014897, 60.548996, 59.73041, 60.133373, 1201),
    ("trip", "twospeed", 500, True, None, 57.393619, 60.494124, 59.763293, 60.125127, 1201),
    ("trip", "fast", 700, True, None, 57.053453, 60.21859, 60.0, 60.003505, 1201),
    ("gpu", "fast", 0, True, None, 59.005446, 60.586555, 59.131353, 60.586555, 601),
    ("gpu", "twospeed", 0, True, None, 59.028465, 62.385197, 59.178619, 60.749793, 601),
    ("gpu", "twospeed", 500, True, None, 59.712512, 60.191912, 59.757851, 60.191912, 601),
    ("gas", "today", 0, False, 68.19, 54.0, 60.0, 54.432756, 60.0, 7201),
    ("gas", "fast", 0, True, None, 59.902461, 60.10138, 59.902461, 60.10138, 7201),
    ("gas", "twospeed", 500, True, None, 59.914349, 60.085931, 59.914349, 60.085931, 7201),
]


@pytest.mark.parametrize(
    "event,arch,bess_kw,survived,collapsed,nadir,peak,nadir_late,peak_late,row_count",
    MODEL_MJS_CASES,
)
def test_matches_model_mjs_within_tolerance(
    event, arch, bess_kw, survived, collapsed, nadir, peak, nadir_late, peak_late, row_count
):
    """Python plant model matches model.mjs outputs well within 0.05 Hz on all events."""
    res = simulate(event=event, arch=arch, bess_kw=bess_kw)
    assert res.survived is survived
    if collapsed is None:
        assert res.collapsed is None
    else:
        assert res.collapsed is not None
        assert abs(res.collapsed - collapsed) <= 0.02
    assert abs(res.nadir - nadir) < 0.05
    assert abs(res.peak - peak) < 0.05
    assert abs(res.nadir_late - nadir_late) < 0.05
    assert abs(res.peak_late - peak_late) < 0.05
    assert len(res.rows) == row_count
    # Check tight numerical parity (1e-3 Hz) as well.
    assert abs(res.nadir - nadir) < 1e-3
    assert abs(res.peak - peak) < 1e-3


def test_presets_and_validation():
    """Standard presets are present and unknown names raise ValueError."""
    assert set(EVENTS) == {"trip", "gpu", "gas"}
    assert set(ARCH) == {"today", "fast", "twospeed"}
    with pytest.raises(ValueError):
        simulate(event="unknown")
    with pytest.raises(ValueError):
        simulate(arch="unknown")


def test_island_plant_steady_state_and_manual_commands():
    """IslandPlant holds 60.0 Hz in steady state and honours delayed miner commands."""
    plant = IslandPlant(SITE, bess_kw=0.0, relay_enabled=True)
    initial_miners = plant.miners_act
    for k in range(100):
        plant.step(0.01, prio_kw=SITE.priority_full_kw, avail_kw=[SITE.rated_kw, SITE.rated_kw],
                   t=k * 0.01)
    assert plant.survived
    assert abs(plant.f - SITE.f0) < 1e-6

    # Command a shed with 1.5 s latency: power stays unchanged until 1.5 s elapses.
    plant.command_miners(initial_miners - 200.0, delay_s=1.5, t=1.0)
    plant.step(0.01, prio_kw=SITE.priority_full_kw, avail_kw=[SITE.rated_kw, SITE.rated_kw], t=2.0)
    assert plant.miners_act == pytest.approx(initial_miners)
    plant.step(0.01, prio_kw=SITE.priority_full_kw, avail_kw=[SITE.rated_kw, SITE.rated_kw], t=2.5)
    assert plant.miners_act == pytest.approx(initial_miners - 200.0)


def test_site_params_properties_and_custom_inertia():
    """Lower inertia produces a deeper frequency nadir on the same trip."""
    default_res = simulate(event="trip", arch="twospeed", bess_kw=400.0)
    low_h = SiteParams(H=0.6)
    low_h_res = simulate(event="trip", arch="twospeed", bess_kw=400.0, site=low_h)
    assert low_h_res.nadir < default_res.nadir
    assert low_h.miner_full_kw == pytest.approx(low_h.miners * low_h.miner_kw)
    assert low_h.priority_full_kw == pytest.approx(low_h.gpu_kw + low_h.aux_kw)
