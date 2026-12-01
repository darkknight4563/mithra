"""Security tests: role-based API tokens, audit log, outbound telemetry, startup validation."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import Settings, settings as live_settings
from app.hooks.precap import PrecapHookError, run_k8s_init_hook
from app.main import app
from app.services.controller import Controller
from app.services.gpu import SimulatedGpuTier
from app.services.miners import MinerService
from app.services.security import (
    AuditLog,
    audit_log,
    token_fingerprint,
    validate_startup_config,
)
from app.services.telemetry import OutboundTelemetryPublisher

from .conftest import FakeClock
from .test_target_policy import T0, SitePlc


# ---- API token auth & role separation ----------------------------------------


def test_role_based_api_tokens_and_audit_trail(monkeypatch, tmp_path):
    """Read-only tokens cannot invoke control routes; control actions and denials are audited."""
    ro_secret = "ro-secret-token-123"
    ctl_secret = "ctl-secret-token-456"
    jsonl_path = tmp_path / "audit.jsonl"

    monkeypatch.setattr(live_settings, "api_auth_enabled", True)
    monkeypatch.setattr(live_settings, "api_readonly_tokens", ro_secret)
    monkeypatch.setattr(live_settings, "api_control_tokens", ctl_secret)
    monkeypatch.setattr(live_settings, "audit_log_path", str(jsonl_path))
    audit_log.clear()
    audit_log.configure_path(jsonl_path)

    try:
        with TestClient(app) as client:
            # Liveness probe stays public.
            assert client.get("/health").status_code == 200

            # No token -> 401 on read & control endpoints.
            assert client.get("/api/controller/state").status_code == 401
            assert client.post("/api/miners/9/power", json={"state": "ON"}).status_code == 401

            # Read-only token -> 200 on GET, 403 on control mutations.
            ro_hdr = {"Authorization": f"Bearer {ro_secret}"}
            assert client.get("/api/controller/state", headers=ro_hdr).status_code == 200
            assert client.get("/api/miners", headers=ro_hdr).status_code == 200
            assert client.get("/api/relay", headers=ro_hdr).status_code == 200
            assert (
                client.put(
                    "/api/controller/config",
                    json={"bufferFactor": 0.85},
                    headers=ro_hdr,
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/miners/9/power", json={"state": "ON"}, headers=ro_hdr
                ).status_code
                == 403
            )

            # Control token -> 200 on read and control (both Bearer and X-API-Token).
            ctl_hdr = {"X-API-Token": ctl_secret}
            assert (
                client.put(
                    "/api/controller/config",
                    json={"bufferFactor": 0.85},
                    headers=ctl_hdr,
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/miners/9/power", json={"state": "OFF"}, headers=ctl_hdr
                ).status_code
                == 200
            )

            # Audit endpoint exposes denials + executed actions, never raw secrets.
            audit_resp = client.get("/api/audit", headers=ro_hdr)
            assert audit_resp.status_code == 200
            entries = audit_resp.json()["items"]
            actions = {e["action"] for e in entries}
            outcomes = {e["outcome"] for e in entries}
            assert "CONFIG_UPDATE" in actions
            assert "MINER_POWER" in actions
            assert "DENIED" in outcomes
            raw_dump = json.dumps(entries)
            assert ro_secret not in raw_dump
            assert ctl_secret not in raw_dump
            assert token_fingerprint(ctl_secret) in raw_dump

        # Append-only JSONL file captured the same entries without raw secrets.
        lines = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines()]
        assert len(lines) >= 4
        assert ctl_secret not in jsonl_path.read_text(encoding="utf-8")
    finally:
        audit_log.configure_path("")
        audit_log.clear()


def test_websocket_token_enforcement(monkeypatch):
    """WebSocket rejects unauthenticated connections when auth is active and accepts tokens."""
    ro_secret = "ws-ro-token"
    ctl_secret = "ws-ctl-token"
    monkeypatch.setattr(live_settings, "api_auth_enabled", True)
    monkeypatch.setattr(live_settings, "api_readonly_tokens", ro_secret)
    monkeypatch.setattr(live_settings, "api_control_tokens", ctl_secret)

    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()

        with client.websocket_connect(f"/ws?token={ro_secret}") as ws:
            msg = ws.receive_json()
            assert "type" in msg


def test_k8s_hook_sends_bearer_token_and_respects_role(monkeypatch):
    """K8s pre-cap hook authenticates with control token and is rejected on read-only token."""
    from app.services.controller import controller as live_controller

    ro_secret = "hook-ro"
    ctl_secret = "hook-ctl"
    sim_gpu = SimulatedGpuTier(gpus=8, demand_w=500.0, min_limit_w=200.0, default_limit_w=700.0)
    monkeypatch.setattr(live_settings, "api_auth_enabled", True)
    monkeypatch.setattr(live_settings, "api_readonly_tokens", ro_secret)
    monkeypatch.setattr(live_settings, "api_control_tokens", ctl_secret)
    monkeypatch.setattr(live_controller, "control_policy", "target")
    monkeypatch.setattr(live_controller, "gpu", sim_gpu)
    monkeypatch.setattr(live_controller, "_precap_w", None)
    monkeypatch.setattr(live_controller.state, "gpu_precap_w", None)

    with TestClient(app) as client:

        def transport(method, url, payload, _timeout, headers=None):
            path = "/" + url.split("://", 1)[1].split("/", 1)[1]
            if method == "POST":
                r = client.post(path, json=payload or {}, headers=headers or {})
            else:
                r = client.get(path, headers=headers or {})
            return r.status_code, r.json()

        with pytest.raises(PrecapHookError):
            run_k8s_init_hook(
                {
                    "MITHRA_CONTROLLER_URL": "http://testserver",
                    "MITHRA_API_TOKEN": ro_secret,
                    "MITHRA_PRECAP_W": "250",
                },
                transport=transport,
            )

        res = run_k8s_init_hook(
            {
                "MITHRA_CONTROLLER_URL": "http://testserver",
                "MITHRA_API_TOKEN": ctl_secret,
                "MITHRA_PRECAP_W": "250",
            },
            transport=transport,
        )
        assert res.applied is True
        assert res.cap_w == pytest.approx(250.0)


# ---- Autonomous controller audit logging -------------------------------------


def test_controller_audits_autonomous_shed_and_failsafe():
    """Autonomous controller actions (shed, failsafe) are written to the attached AuditLog."""
    clock = FakeClock()

    def now():
        return T0 + timedelta(seconds=clock())

    local_audit = AuditLog()
    plc = SitePlc(now)
    plc.fuel_limited_kw = 60.0  # forces shed
    ctrl = Controller(
        plc=plc,
        miners=MinerService(boot_seconds=0),
        buffer_factor=0.85,
        hysteresis=0.05,
        loop_interval=1,
        nominal_hz=60.0,
        control_policy="target",
        genset_rated_kw=60.0,
        gensets_installed=2,
        reserved_priority_kw=20.0,
        restore_ramp_kw=10.0,
        audit=local_audit,
        now=now,
    )
    assert ctrl.tick() == "REMOVE"
    plc.kw = 0.0
    assert ctrl.tick() == "FAILSAFE"

    actions = [e.action for e in local_audit.recent()]
    assert "LOOP_REMOVE" in actions
    assert "FAILSAFE" in actions


# ---- Outbound-only telemetry publisher ---------------------------------------


def test_outbound_telemetry_enforces_https_and_pushes_readonly_snapshot():
    """OutboundTelemetryPublisher rejects remote HTTP, pushes HTTPS JSON, tolerates errors."""
    clock = FakeClock()
    plc = SitePlc(lambda: T0 + timedelta(seconds=clock()))
    ctrl = Controller(
        plc=plc,
        miners=MinerService(boot_seconds=0),
        buffer_factor=0.85,
        hysteresis=0.05,
        loop_interval=1,
        nominal_hz=60.0,
    )
    ctrl.tick()

    with pytest.raises(ValueError):
        OutboundTelemetryPublisher(ctrl, "http://telemetry.example.com/ingest")

    sent: list[tuple[str, dict, dict]] = []

    def ok_sender(url: str, body: bytes, headers: dict[str, str], _timeout: float) -> int:
        sent.append((url, json.loads(body.decode("utf-8")), headers))
        return 202

    pub = OutboundTelemetryPublisher(
        ctrl,
        "https://telemetry.example.com/ingest",
        token="push-tok",
        sender=ok_sender,
    )
    assert pub.push_once() is True
    assert pub.sent_count == 1
    assert pub.error_count == 0
    assert sent[0][1]["direction"] == "outbound-only"
    assert sent[0][2]["Authorization"] == "Bearer push-tok"

    # Network error increments error_count without raising into control loop.
    bad_pub = OutboundTelemetryPublisher(
        ctrl,
        "https://telemetry.example.com/ingest",
        sender=lambda *_a: 503,
    )
    assert bad_pub.push_once() is False
    assert bad_pub.error_count == 1
    assert bad_pub.last_error is not None


# ---- Startup configuration validation ----------------------------------------


def test_startup_config_validation_rules():
    """Startup validation enforces LIVE auth, token separation, bounds, and HTTPS telemetry."""
    assert validate_startup_config(Settings()) == []

    # MODE=LIVE without control token fails closed.
    with pytest.raises(ValueError, match="API_CONTROL_TOKENS"):
        validate_startup_config(Settings(mode="LIVE"))

    # Explicit override allowed with warning; valid LIVE + token passes cleanly.
    warns = validate_startup_config(Settings(mode="LIVE", allow_insecure_live=True))
    assert any("ALLOW_INSECURE_LIVE" in w for w in warns)
    assert validate_startup_config(Settings(mode="LIVE", api_control_tokens="live-ctl")) == []

    # Token cannot be in both roles.
    with pytest.raises(ValueError, match="both READONLY and CONTROL"):
        validate_startup_config(
            Settings(api_readonly_tokens="dup", api_control_tokens="dup")
        )

    # Frequency margin ordering & buffer bounds.
    with pytest.raises(ValueError, match="Frequency margins"):
        validate_startup_config(Settings(hz_add_margin=1.5, hz_shed_margin=1.0))
    with pytest.raises(ValueError, match="BUFFER_FACTOR"):
        validate_startup_config(Settings(buffer_factor=1.5))

    # Unknown presets & missing backend settings.
    with pytest.raises(ValueError, match="Unknown GENSET_MAP"):
        validate_startup_config(Settings(genset_map="bogus"))
    with pytest.raises(ValueError, match="GPU_DCGM_EXPORTER_URLS"):
        validate_startup_config(Settings(gpu_backend="DCGM"))

    # Remote plain HTTP telemetry rejected; HTTPS accepted.
    with pytest.raises(ValueError, match="https://"):
        validate_startup_config(Settings(telemetry_url="http://remote.example.com/push"))
    assert validate_startup_config(Settings(telemetry_url="https://remote.example.com/push")) == []
