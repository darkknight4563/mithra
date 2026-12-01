"""Tests for Kubernetes/Slurm pre-cap hooks and the stepped-release GPU demo (Task 6)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.hooks.precap import (
    PrecapHookError,
    run_k8s_init_hook,
    run_slurm_prolog,
    wait_for_cap_release,
)
from app.main import app
from app.services.controller import controller
from app.services.gpu import SimulatedGpuTier
from app.sim.gpu_demo import run_gpu_precap_demo
from app.study.ingest import SYNTHETIC_LABEL


def _client_transport(client: TestClient):
    """Adapt FastAPI TestClient to the JsonTransport signature used by app.hooks.precap."""

    def transport(method: str, url: str, payload, _timeout_s: float) -> tuple[int, dict]:
        path = "/" + url.split("://", 1)[1].split("/", 1)[1]
        if method == "POST":
            resp = client.post(path, json=payload or {})
        else:
            resp = client.get(path)
        return resp.status_code, resp.json()

    return transport


def test_slurm_prolog_skips_cpu_job_and_caps_gpu_job():
    """Slurm prolog skips CPU-only jobs and calls POST /api/gpu/precap on GPU jobs."""
    calls: list[tuple[str, str, dict | None]] = []

    def fake_transport(method, url, payload, _timeout):
        calls.append((method, url, payload))
        return 200, {"capW": payload.get("capW", 200.0)}

    cpu_res = run_slurm_prolog(
        {"SLURM_JOB_ID": "101", "MITHRA_CONTROLLER_URL": "http://mithra:8000"},
        transport=fake_transport,
    )
    assert cpu_res.applied is False
    assert cpu_res.skipped_reason == "no GPUs allocated to Slurm job"
    assert calls == []

    gpu_res = run_slurm_prolog(
        {
            "SLURM_JOB_ID": "102",
            "SLURM_JOB_GPUS": "0,1,2,3",
            "MITHRA_CONTROLLER_URL": "http://mithra:8000",
            "MITHRA_PRECAP_W": "250",
        },
        transport=fake_transport,
    )
    assert gpu_res.applied is True
    assert gpu_res.cap_w == pytest.approx(250.0)
    assert calls == [("POST", "http://mithra:8000/api/gpu/precap", {"capW": 250.0})]


def test_slurm_prolog_fail_closed_vs_fail_open():
    """Slurm prolog fails closed by default and allows explicit MITHRA_FAIL_OPEN=true."""

    def refused(_method, _url, _payload, _timeout):
        return 409, {"detail": "GPU reading is stale"}

    env = {
        "SLURM_JOB_ID": "103",
        "SLURM_GPUS_ON_NODE": "8",
        "MITHRA_CONTROLLER_URL": "http://mithra:8000",
    }
    with pytest.raises(PrecapHookError):
        run_slurm_prolog(env, transport=refused)

    open_res = run_slurm_prolog({**env, "MITHRA_FAIL_OPEN": "true"}, transport=refused)
    assert open_res.applied is False
    assert open_res.skipped_reason is not None and "fail-open" in open_res.skipped_reason


def test_k8s_init_hook_and_wait_for_release_against_fastapi(monkeypatch):
    """Kubernetes init hook talks to real FastAPI POST /api/gpu/precap and GET /api/gpu."""
    sim_gpu = SimulatedGpuTier(gpus=8, demand_w=600.0, min_limit_w=200.0, default_limit_w=700.0)
    monkeypatch.setattr(controller, "control_policy", "target")
    monkeypatch.setattr(controller, "gpu", sim_gpu)
    monkeypatch.setattr(controller, "_precap_w", None)
    monkeypatch.setattr(controller.state, "gpu_precap_w", None)

    with TestClient(app) as client:
        transport = _client_transport(client)
        res = run_k8s_init_hook(
            {
                "K8S_NAMESPACE": "ai-tier",
                "K8S_POD_NAME": "trainer-0",
                "MITHRA_CONTROLLER_URL": "http://testserver",
                "MITHRA_PRECAP_W": "250",
            },
            transport=transport,
        )
        assert res.applied is True
        assert res.cap_w == pytest.approx(250.0)
        assert res.job_ref == "k8s:ai-tier/trainer-0"
        assert sim_gpu.limit_w == pytest.approx(250.0)

        # Simulate stepped release progression observed by wait_for_cap_release.
        caps = iter([250.0, 400.0, 550.0, None])

        def step_on_sleep(_dt: float) -> None:
            nxt = next(caps)
            controller._precap_w = nxt
            controller.state.gpu_precap_w = nxt

        # Prime first poll value
        first_val = next(caps)
        controller._precap_w = first_val
        controller.state.gpu_precap_w = first_val

        observed = wait_for_cap_release(
            "http://testserver",
            poll_interval_s=0.1,
            timeout_s=5.0,
            transport=transport,
            sleep=step_on_sleep,
        )
        assert observed == [250.0, 400.0, 550.0, None]


def test_gpu_precap_stepped_release_demo():
    """Demo holds training job at cap under tight headroom, sheds miners, releases in steps."""
    res = run_gpu_precap_demo(
        bess_kw=500.0,
        cap_w=250.0,
        release_step_kw=50.0,
        dur_s=45.0,
    )
    assert res.provenance == SYNTHETIC_LABEL
    assert res.survived is True
    assert res.relay_tripped is False
    assert res.nadir_hz > 59.3, res.nadir_hz
    assert res.initial_cap_w == pytest.approx(250.0)
    # Job must be held at cap while headroom is tight, with miners shed first.
    assert res.held_ticks_at_cap >= 1
    assert res.miners_shed_kw > 0.0
    # Cap must release in multiple bounded steps <= 50 kW until full power reached.
    assert res.precap_released is True
    assert len(res.release_steps_kw) >= 4
    assert all(step <= 50.5 for step in res.release_steps_kw), res.release_steps_kw
    assert res.final_cap_w == pytest.approx(700.0)
    assert res.final_draw_kw == pytest.approx(480.0, abs=1.0)
