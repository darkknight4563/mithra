"""Tests for watchdog safe state, restart supervisor, health/ready, and log buffer (Task 10)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.main import app, watchdog as live_watchdog
from app.services.controller import Controller
from app.services.gpu import SimulatedGpuTier
from app.services.miners import MinerService
from app.services.security import AuditLog
from app.services.storage import TimeSeriesStore
from app.services.watchdog import ControllerSupervisor, ControllerWatchdog

from .conftest import FakeClock
from .test_target_policy import T0, SitePlc


def _make_controller(clock: FakeClock, *, max_logs: int = 2000):
    def now():
        return T0 + timedelta(seconds=clock())

    plc = SitePlc(now)
    plc.kw = 120.0
    plc.fuel_limited_kw = 120.0
    gpu = SimulatedGpuTier(gpus=8, demand_w=500.0, min_limit_w=200.0, default_limit_w=700.0)
    gpu.set_power_limit_w = MagicMock(wraps=gpu.set_power_limit_w)
    ctrl = Controller(
        plc=plc,
        miners=MinerService(boot_seconds=0),
        buffer_factor=0.85,
        hysteresis=0.05,
        loop_interval=1,
        max_logs=max_logs,
        nominal_hz=60.0,
        control_policy="target",
        genset_rated_kw=60.0,
        gensets_installed=2,
        reserved_priority_kw=20.0,
        restore_ramp_kw=10.0,
        gpu=gpu,
        now=now,
    )
    return ctrl, plc, gpu


def test_watchdog_safe_state_holds_miners_and_never_touches_gpus(tmp_path):
    """Watchdog timeout holds miners (no ADD), blocks reclose, and never caps/sheds GPUs."""
    clock = FakeClock()
    ctrl, _plc, gpu = _make_controller(clock)
    audit = AuditLog()
    store = TimeSeriesStore(":memory:")
    hb_path = tmp_path / "watchdog.json"

    wd = ControllerWatchdog(
        ctrl,
        timeout_s=10.0,
        heartbeat_path=hb_path,
        audit=audit,
        store=store,
        clock=clock,
    )
    ctrl.watchdog = wd

    # Initial beat keeps watchdog healthy and writes heartbeat file.
    wd.beat()
    assert wd.check().healthy is True
    hb_data = json.loads(hb_path.read_text(encoding="utf-8"))
    assert hb_data["beatCount"] == 1
    assert hb_data["safeStateActive"] is False

    # Stall past timeout -> enters safe state.
    clock.advance(12.0)
    st = wd.check()
    assert st.healthy is False
    assert st.safe_state_active is True
    assert st.miners_held is True
    assert st.gpu_untouched is True
    assert ctrl.hold_miners is True
    assert ctrl.reclose_status() == (False, "watchdog safe state")
    assert any(a.code == "WATCHDOG_SAFE_STATE" for a in store.list_alerts(active_only=True))
    assert any(e.action == "WATCHDOG_SAFE_STATE" for e in audit.recent())

    # While held, even with surplus capacity, controller does NOT add miners or touch GPUs.
    ctrl.watchdog = None  # keep safe state latched during tick check
    before_on = sum(1 for m in ctrl.miners.list_miners() if m.status == "ON")
    assert ctrl.tick() == "NONE"
    after_on = sum(1 for m in ctrl.miners.list_miners() if m.status == "ON")
    assert after_on == before_on
    gpu.set_power_limit_w.assert_not_called()

    # Heartbeat resumes -> auto-recovery clears safe state and resolves alert.
    ctrl.watchdog = wd
    wd.beat()
    assert wd.status().healthy is True
    assert ctrl.hold_miners is False
    assert store.list_alerts(active_only=True) == []


def test_supervisor_restarts_with_exponential_backoff_and_exhaustion():
    """ControllerSupervisor enters safe state on crash, backs off, and stops at max_restarts."""
    clock = FakeClock()
    ctrl, _plc, gpu = _make_controller(clock)
    wd = ControllerWatchdog(ctrl, timeout_s=10.0, clock=clock)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    # Case 1: fails twice, then exits cleanly on attempt 3.
    attempts = {"n": 0}

    async def flaky_run() -> None:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise RuntimeError(f"boom #{attempts['n']}")

    ctrl.run = flaky_run  # type: ignore[method-assign]
    sup = ControllerSupervisor(
        ctrl, wd, max_restarts=3, backoff_initial_s=1.0, backoff_max_s=10.0, sleep=fake_sleep
    )
    asyncio.run(sup.run())
    assert attempts["n"] == 3
    assert sleeps == [1.0, 2.0]
    assert wd.restart_count == 2
    assert sup.exhausted is False
    gpu.set_power_limit_w.assert_not_called()

    # Case 2: persistent failure exhausts restart budget and stays in safe state.
    sleeps.clear()

    async def always_fail() -> None:
        raise RuntimeError("persistent fault")

    ctrl.run = always_fail  # type: ignore[method-assign]
    sup2 = ControllerSupervisor(
        ctrl, wd, max_restarts=2, backoff_initial_s=0.5, backoff_max_s=4.0, sleep=fake_sleep
    )
    asyncio.run(sup2.run())
    assert sup2.exhausted is True
    assert sleeps == [0.5, 1.0]
    assert wd.safe_state_active is True
    assert ctrl.hold_miners is True
    gpu.set_power_limit_w.assert_not_called()


def test_watchdog_api_and_readiness_probe():
    """/api/watchdog reports status; /health/ready returns 503 during safe state, /health 200."""
    with TestClient(app) as client:
        live_watchdog.clear_safe_state("test reset")
        live_watchdog.beat()
        assert client.get("/health/ready").status_code == 200
        wd_body = client.get("/api/watchdog").json()
        assert wd_body["healthy"] is True
        assert wd_body["gpuUntouched"] is True

        live_watchdog.enter_safe_state("simulated stall")
        try:
            assert client.get("/health").status_code == 200
            ready = client.get("/health/ready")
            assert ready.status_code == 503
            assert ready.json()["status"] == "degraded"
            wd_bad = client.get("/api/watchdog").json()
            assert wd_bad["safeStateActive"] is True
            assert wd_bad["minersHeld"] is True
        finally:
            live_watchdog.clear_safe_state("test cleanup")
            live_watchdog.beat()


def test_log_buffer_does_not_truncate_demo_and_tracks_dropped():
    """Default log buffer holds 2000 entries without truncation; overflow increments dropped."""
    clock = FakeClock()
    ctrl, _plc, _gpu = _make_controller(clock)
    for i in range(500):
        ctrl.log("INFO", f"demo entry {i}")
    assert len(ctrl.recent_logs()) == 500
    assert ctrl.logs_dropped == 0

    small, _, _ = _make_controller(clock, max_logs=10)
    for i in range(15):
        small.log("INFO", f"msg {i}")
    assert len(small.recent_logs()) == 10
    assert small.logs_dropped == 5

    with TestClient(app) as client:
        body = client.get("/api/logs?limit=5").json()
        assert "total" in body and "dropped" in body
        assert body["total"] >= len(body["items"])
