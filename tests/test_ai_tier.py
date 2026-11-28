"""AI-tier integration: priority load from measurement, GPU pre-cap ramp, API."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.models import GpuTierReading
from app.services.controller import Controller
from app.services.gpu import GpuTierInterface
from app.services.miners import MinerService

from .conftest import FakeClock
from .test_target_policy import T0, SitePlc, StubBess


class StubGpu(GpuTierInterface):
    """GPU tier stub: 8 GPUs, settable draw, limit range 200-700 W."""

    def __init__(self, now, power_kw=2.4, limit_w=700.0, gpus=8, report_limit=True):
        """Store the fields; ``now`` stamps each reading."""
        self.now = now
        self.power_kw = power_kw
        self.limit_w = limit_w
        self.gpus = gpus
        self.report_limit = report_limit
        self.age_s = 0.0
        self.set_calls: list[float] = []
        self.fail_set = False

    def read(self) -> GpuTierReading:
        """Return the configured reading stamped ``age_s`` in the past."""
        return GpuTierReading(
            timestamp=self.now() - timedelta(seconds=self.age_s),
            power_kw=self.power_kw,
            limit_kw=self.gpus * self.limit_w / 1000.0 if self.report_limit else None,
            gpus=self.gpus,
            min_limit_w=200.0,
            default_limit_w=700.0,
        )

    def set_power_limit_w(self, watts: float) -> None:
        """Record and apply the limit (or fail)."""
        if self.fail_set:
            raise RuntimeError("nvidia-smi: insufficient permissions")
        self.set_calls.append(watts)
        self.limit_w = watts


def _site(with_gpu=True, bess_kw=None, **kw):
    """Target policy, 2 x 60 kW at 60 Hz, 20 kW static reserve, 2 kW aux.

    Fleet: miners 1-24 ON (72.3 kW), 25-32 OFF, 33 ERROR.
    """
    clock = FakeClock()

    def now():
        return T0 + timedelta(seconds=clock())

    plc = SitePlc(now)
    gpu = StubGpu(now) if with_gpu else None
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
        gpu=gpu,
        genset_rated_kw=60.0,
        gensets_installed=2,
        reserved_priority_kw=20.0,
        aux_priority_kw=2.0,
        restore_ramp_kw=10.0,
        gpu_release_step_kw=0.8,  # 100 W per GPU per tick
        now=now,
    )
    params.update(kw)
    return Controller(**params), plc, gpu, clock


def _on(ctrl):
    return sorted(m.id for m in ctrl.miners.list_miners() if m.status in ("ON", "BOOTING"))


# ---- priority load from measurement -------------------------------------------


def test_priority_from_measured_gpu_tier_replaces_static_reserve():
    """Fresh GPU reading: reserve = max(measured, limits) + aux, not the static 20 kW."""
    ctrl, _, gpu, _ = _site()
    ctrl.tick()
    assert ctrl.state.priority_basis == "measured"
    assert ctrl.state.priority_kw == pytest.approx(5.6 + 2.0)  # limits 8 x 700 W
    assert ctrl.state.target_kw == pytest.approx(0.85 * 120 - 7.6)

    static, _, _, _ = _site(with_gpu=False)
    static.tick()
    assert static.state.priority_basis == "static"
    assert static.state.target_kw == pytest.approx(0.85 * 120 - 20.0)


def test_measured_draw_above_limit_counts():
    """GPU power limits are averages; a measured overshoot is reserved too."""
    ctrl, _, gpu, _ = _site()
    gpu.power_kw = 6.5
    assert ctrl.priority_kw(gpu.read()) == (pytest.approx(8.5), "measured")


def test_measured_draw_never_drops_reserve_below_limits():
    """An idle tier (low draw) still reserves its full power limits."""
    ctrl, _, gpu, _ = _site()
    gpu.power_kw = 0.5
    assert ctrl.priority_kw(gpu.read())[0] == pytest.approx(5.6 + 2.0)


def test_no_limit_reported_keeps_static_floor():
    """A backend without limits (Redfish stub) cannot lower the static reserve."""
    ctrl, _, gpu, _ = _site()
    gpu.report_limit = False
    assert ctrl.priority_kw(gpu.read())[0] == 20.0
    gpu.power_kw = 25.0
    assert ctrl.priority_kw(gpu.read())[0] == pytest.approx(27.0)


def test_stale_gpu_reading_falls_back_to_static():
    """An old GPU reading is ignored: static reserve, no data_stale shed."""
    ctrl, _, gpu, _ = _site()
    gpu.age_s = 60.0
    ctrl.tick()
    assert ctrl.state.priority_basis == "static"
    assert ctrl.state.priority_kw == 20.0
    assert ctrl.state.data_stale is False


# ---- pre-cap ramp -------------------------------------------------------------


def test_precap_refused_without_target_policy_or_gpu():
    """Pre-cap only releases under the target policy, so it needs it."""
    ctrl, _, _, _ = _site(control_policy="legacy")
    with pytest.raises(ValueError, match="target"):
        ctrl.precap_gpus()
    ctrl, _, _, _ = _site(with_gpu=False)
    with pytest.raises(ValueError, match="No GPU"):
        ctrl.precap_gpus()


def test_precap_is_clamped_to_the_gpu_range():
    """Requested caps are clamped to [min limit, default limit]."""
    ctrl, _, gpu, _ = _site()
    assert ctrl.precap_gpus() == 200.0  # GPU_PRECAP_W 0 -> GPU minimum
    assert ctrl.precap_gpus(100.0) == 200.0
    assert ctrl.precap_gpus(1000.0) == 700.0
    assert ctrl.precap_gpus(350.0) == 350.0
    assert gpu.set_calls == [200.0, 200.0, 700.0, 350.0]


def test_precap_set_failure_is_refused():
    """If the cap cannot be applied the controller does not pretend it was."""
    ctrl, _, gpu, _ = _site()
    gpu.fail_set = True
    with pytest.raises(ValueError, match="insufficient permissions"):
        ctrl.precap_gpus()
    assert ctrl.state.gpu_precap_w is None


def test_precap_releases_in_bounded_steps_then_clears():
    """Each tick raises the cap by at most the release step; miners wait."""
    ctrl, _, gpu, _ = _site()
    ctrl.precap_gpus()
    miners_before = _on(ctrl)
    caps = []
    while ctrl.state.gpu_precap_w is not None and len(caps) < 10:
        ctrl.tick()
        caps.append(gpu.limit_w)
        assert set(_on(ctrl)) <= set(miners_before)  # no miner restored meanwhile
    assert caps == [300.0, 400.0, 500.0, 600.0, 700.0]
    steps = [b - a for a, b in zip([200.0] + caps, caps)]
    assert max(steps) * gpu.gpus / 1000.0 <= 0.8 + 1e-9
    assert ctrl.state.gpu_precap_w is None
    assert any("released to default" in e.message for e in ctrl.recent_logs())
    assert ctrl.tick() in ("ADD", "NONE")  # normal restores resume


def test_release_waits_for_miner_shed_when_headroom_is_short():
    """Short headroom: miners are shed first, the cap is raised the tick after."""
    ctrl, plc, gpu, _ = _site()
    plc.fuel_limited_kw = 90.0  # headroom 76.5 kW; reserve 2 + 2.4 (next step) kW
    ctrl.precap_gpus()
    assert ctrl.tick() == "REMOVE"
    assert gpu.limit_w == 200.0  # not in the same tick as the shed
    ctrl.tick()
    assert gpu.limit_w == 300.0
    headroom = 0.85 * 90.0
    assert ctrl.state.mining_load_kw + 2.0 + 8 * 300 / 1000 <= headroom


@pytest.mark.parametrize("hz,bess_kw", [(59.5, None), (60.0, 20.0)])
def test_release_blocked_by_frequency_or_battery(hz, bess_kw):
    """No release while Hz is below the add margin or the battery discharges."""
    ctrl, plc, gpu, _ = _site(bess_kw=bess_kw)
    plc.hz = hz
    ctrl.precap_gpus()
    ctrl.tick()
    ctrl.tick()
    assert gpu.limit_w == 200.0


def test_release_blocked_while_gpu_reading_stale():
    """No cap release without a fresh GPU reading."""
    ctrl, _, gpu, _ = _site()
    ctrl.precap_gpus()
    gpu.age_s = 60.0
    ctrl.tick()
    assert gpu.limit_w == 200.0


def test_release_failure_holds_cap():
    """A failed release logs and keeps the commanded cap."""
    ctrl, _, gpu, _ = _site()
    ctrl.precap_gpus()
    gpu.fail_set = True
    ctrl.tick()
    assert ctrl.state.gpu_precap_w == 200.0
    assert any("release failed" in e.message for e in ctrl.recent_logs())


def test_failsafe_never_caps_gpus():
    """A generator fault trips miners only: GPU caps are not protection."""
    ctrl, plc, gpu, _ = _site()
    plc.kw = 0.0
    assert ctrl.tick() == "FAILSAFE"
    assert gpu.set_calls == []
    plc.kw = 80.0
    plc.hz = 57.0  # under-frequency trip
    assert ctrl.tick() == "FAILSAFE"
    assert gpu.set_calls == []


# ---- API ------------------------------------------------------------------------


def test_site_endpoints_default_shape():
    """Defaults: no battery, no GPU driver, static reserve; pre-cap refused."""
    from app.main import app

    with TestClient(app) as client:
        bess = client.get("/api/bess").json()
        gpu = client.get("/api/gpu").json()
        cap = client.get("/api/capacity").json()
        precap = client.post("/api/gpu/precap", json={})
    assert bess == {"backend": "NONE", "reading": None, "stale": False}
    assert gpu == {"backend": "NONE", "reading": None, "stale": False, "precapW": None}
    assert cap["priorityBasis"] == "static"
    assert {"capacityKw", "priorityKw", "unitsOnline", "fuelLimitedKw", "targetKw"} <= set(cap)
    assert precap.status_code == 409


def test_gpu_endpoint_reports_a_configured_tier(monkeypatch):
    """With a GPU driver the endpoint returns its camelCase reading."""
    from app.main import app
    from app.services.controller import controller
    from app.services.gpu import SimulatedGpuTier

    monkeypatch.setattr(controller, "gpu", SimulatedGpuTier())
    monkeypatch.setattr(controller, "last_gpu", None)
    with TestClient(app) as client:
        body = client.get("/api/gpu").json()
        cap = client.get("/api/capacity").json()
    assert body["reading"]["powerKw"] == pytest.approx(2.4)
    assert body["reading"]["limitKw"] == pytest.approx(5.6)
    assert cap["priorityBasis"] == "measured"
