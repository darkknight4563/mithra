"""Tests for Whatsminer API, per-block shedding, and per-firmware release latency (Task 7)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.controller import Controller
from app.services.fleet import (
    CgminerFleetService,
    LatencyTracker,
    MinerHost,
    load_fleet_config,
)
from app.services.miners import MinerService

from .conftest import FakeClock
from .test_target_policy import T0, SitePlc


def _reply(obj: dict) -> bytes:
    return json.dumps(obj).encode("utf-8") + b"\x00"


class FakeMixedNet:
    """Simulates Braiins OS, LuxOS, and Whatsminer (BTMiner) hosts over port 4028."""

    def __init__(self) -> None:
        self.hashrate: dict[str, float] = {}
        self.power_w: dict[str, float] = {}
        self.reachable: set[str] = set()
        self.refuse: set[str] = set()
        self.sent: list[tuple[str, dict]] = []

    def __call__(self, ip: str, port: int, payload: bytes, timeout: float) -> bytes:
        if ip not in self.reachable:
            raise OSError("connection refused")
        req = json.loads(payload)
        self.sent.append((ip, req))

        # Whatsminer protocol uses "cmd".
        if "cmd" in req:
            cmd = req["cmd"]
            if cmd == "summary":
                return _reply(
                    {
                        "STATUS": "S",
                        "Msg": {
                            "HS RT": self.hashrate.get(ip, 0.0) * 1000.0,
                            "Power": self.power_w.get(ip, 0.0),
                        },
                    }
                )
            if cmd == "get_token":
                if ip in self.refuse:
                    return _reply({"STATUS": "E", "Msg": "token refused"})
                return _reply(
                    {
                        "STATUS": "S",
                        "Msg": {"time": "1700000000", "salt": "s1", "newsalt": "s2"},
                    }
                )
            if cmd in ("power_off", "power_on"):
                if ip in self.refuse or not req.get("token"):
                    return _reply({"STATUS": "E", "Msg": "unauthorized"})
                return _reply({"STATUS": "S", "Msg": "ok"})
            return _reply({"STATUS": "E", "Msg": f"unknown cmd {cmd}"})

        # CGMiner protocol uses "command".
        cmd = req["command"]
        if cmd == "summary":
            return _reply(
                {
                    "STATUS": [{"STATUS": "S"}],
                    "SUMMARY": [{"GHS 5s": self.hashrate.get(ip, 0.0)}],
                }
            )
        if cmd == "logon":
            return _reply({"STATUS": [{"STATUS": "S"}], "SESSION": [{"SessionID": "sess9"}]})
        if cmd in ("pause", "resume", "curtail"):
            if ip in self.refuse:
                return _reply({"STATUS": [{"STATUS": "E", "Msg": "denied"}]})
            return _reply({"STATUS": [{"STATUS": "S"}]})
        return _reply({"STATUS": [{"STATUS": "E", "Msg": "invalid"}]})


# ---- Whatsminer API tests ----------------------------------------------------


def test_whatsminer_summary_token_power_off_and_power_on():
    """Whatsminer reads HS RT + live Power W and uses get_token + power_off/power_on."""
    net = FakeMixedNet()
    net.reachable = {"10.0.0.4"}
    net.hashrate["10.0.0.4"] = 360.0  # GH/s
    net.power_w["10.0.0.4"] = 3420.0  # W -> 3.42 kW

    cipher_calls: list[dict] = []

    def custom_cipher(body: dict, password: str, tok_info: dict) -> dict:
        cipher_calls.append({"cmd": body["cmd"], "pw": password, "time": tok_info["time"]})
        return body

    clock = FakeClock()
    hosts = [
        MinerHost(
            id=4,
            ip="10.0.0.4",
            priority=4,
            nominal_kw=3.4,
            firmware="whatsminer",
            block="block-B",
            password="secret",
        )
    ]
    svc = CgminerFleetService(
        hosts, transport=net, whatsminer_cipher=custom_cipher, clock=clock, poll_interval=5.0
    )

    m = svc.get(4)
    assert m.status == "ON"
    assert m.power_kw == pytest.approx(3.42)
    assert m.hashrate_mhs == pytest.approx(360000.0)
    assert m.firmware == "whatsminer"
    assert m.block == "block-B"

    # Shed via power_off with respbefore="true"
    off = svc.set_power(4, "OFF")
    assert off.status == "OFF"
    cmds = [req["cmd"] for _, req in net.sent if "cmd" in req]
    assert "get_token" in cmds
    assert "power_off" in cmds
    off_req = [req for _, req in net.sent if req.get("cmd") == "power_off"][0]
    assert off_req["respbefore"] == "true"
    assert len(off_req["token"]) == 16
    assert cipher_calls[-1] == {"cmd": "power_off", "pw": "secret", "time": "1700000000"}

    # Resume via power_on -> BOOTING -> ON when hashrate returns
    on = svc.set_power(4, "ON")
    assert on.status == "BOOTING"
    assert any(req.get("cmd") == "power_on" for _, req in net.sent)
    clock.advance(6.0)
    assert svc.get(4).status == "ON"


def test_whatsminer_token_failure_marks_error():
    """Failed get_token marks Whatsminer ERROR instead of pretending OFF."""
    net = FakeMixedNet()
    net.reachable = {"10.0.0.4"}
    net.refuse = {"10.0.0.4"}
    hosts = [MinerHost(id=4, ip="10.0.0.4", priority=1, nominal_kw=3.4, firmware="whatsminer")]
    svc = CgminerFleetService(hosts, transport=net, clock=FakeClock())
    assert svc.set_power(4, "OFF").status == "ERROR"


def test_load_fleet_config_parses_block_and_whatsminer(tmp_path):
    """fleet.json loader preserves block, firmware='whatsminer', and password."""
    cfg = tmp_path / "fleet.json"
    cfg.write_text(
        json.dumps(
            {
                "miners": [
                    {
                        "id": 1,
                        "ip": "10.0.0.10",
                        "nominal_kw": 3.4,
                        "firmware": "whatsminer",
                        "block": "container-2",
                        "password": "pw",
                    }
                ]
            }
        )
    )
    hosts = load_fleet_config(cfg)
    assert hosts[0].firmware == "whatsminer"
    assert hosts[0].block == "container-2"
    assert hosts[0].password == "pw"


# ---- Per-block shedding + per-firmware release latency tests -----------------


def test_concurrent_block_shedding_and_api_latency_tracking():
    """set_block_power sheds a whole block and logs API release latency per firmware."""
    net = FakeMixedNet()
    net.reachable = {"10.0.0.1", "10.0.0.2", "10.0.0.3"}
    for ip in net.reachable:
        net.hashrate[ip] = 100.0
        net.power_w[ip] = 3200.0

    clock = FakeClock()
    hosts = [
        MinerHost(
            id=1, ip="10.0.0.1", priority=1, nominal_kw=3.2, firmware="bos", block="blk-A"
        ),
        MinerHost(
            id=2, ip="10.0.0.2", priority=2, nominal_kw=3.2, firmware="luxos", block="blk-B"
        ),
        MinerHost(
            id=3, ip="10.0.0.3", priority=3, nominal_kw=3.4, firmware="whatsminer", block="blk-B"
        ),
    ]
    svc = CgminerFleetService(hosts, transport=net, clock=clock, poll_interval=1.0)
    assert all(m.status == "ON" for m in svc.list_miners())

    # Shed blk-B concurrently at t=10.0
    clock.advance(10.0)
    updated = svc.set_block_power("blk-B", "OFF")
    assert {m.id for m in updated} == {2, 3}
    assert svc.get(1).status == "ON"  # blk-A untouched
    assert svc.get(2).status == "OFF"
    assert svc.get(3).status == "OFF"

    # Simulate LuxOS dropping at +1.5 s and Whatsminer dropping at +3.0 s
    clock.advance(1.5)
    net.hashrate["10.0.0.2"] = 0.0
    svc.refresh(force=True)

    clock.advance(1.5)
    net.hashrate["10.0.0.3"] = 0.0
    net.power_w["10.0.0.3"] = 50.0  # control board idle draw (< 0.3 kW)
    svc.refresh(force=True)

    stats = svc.latency_tracker.summary_by_firmware()
    assert stats["luxos"].median_s == pytest.approx(1.5, abs=0.01)
    assert stats["whatsminer"].median_s == pytest.approx(3.0, abs=0.01)

    with pytest.raises(KeyError):
        svc.set_block_power("nonexistent-block", "OFF")


def test_controller_atomic_block_shed_and_meter_latency_logging():
    """Controller sheds an entire named block atomically and logs meter release latency."""
    clock = FakeClock()

    def now():
        return T0 + timedelta(seconds=clock())

    # Assign miners 1..12 -> block-A, 13..24 -> block-B (both start ON in MinerService)
    block_map = {mid: ("block-A" if mid <= 12 else "block-B") for mid in range(1, 34)}
    fleet = MinerService(boot_seconds=0, clock=clock, blocks=block_map)
    plc = SitePlc(now)
    plc.kw = 100.0
    plc.fuel_limited_kw = 100.0  # headroom = 85 kW, minus 20 kW reserve = 65 kW target

    ctrl = Controller(
        plc=plc,
        miners=fleet,
        buffer_factor=0.85,
        hysteresis=0.05,
        loop_interval=1,
        nominal_hz=60.0,
        control_policy="target",
        genset_rated_kw=60.0,
        gensets_installed=2,
        reserved_priority_kw=20.0,
        restore_ramp_kw=10.0,
        now=now,
    )

    # Initial load of miners 1..24 is ~72.3 kW > 65 kW target -> entire block-B (13..24) sheds!
    assert ctrl.tick() == "REMOVE"
    miners_by_id = {m.id: m for m in fleet.list_miners()}
    assert all(miners_by_id[i].status == "ON" for i in range(1, 13))  # block-A kept ON
    assert all(miners_by_id[i].status == "OFF" for i in range(13, 25))  # entire block-B shed

    # Simulate bus meter dropping 2.4 s later when ASIC power actually releases.
    clock.advance(2.4)
    plc.kw = 60.0  # dropped 40 kW (> 50% of block-B ~37 kW)
    ctrl.tick()

    stats = fleet.latency_tracker.summary_by_firmware()
    assert "simulated" in stats
    assert stats["simulated"].count == 12
    assert stats["simulated"].median_s == pytest.approx(2.4, abs=0.01)
    assert all(ev.source == "meter" for ev in fleet.latency_tracker.recent_events())


def test_latency_tracker_percentiles_per_firmware():
    """LatencyTracker computes min, median, p95, max, and last per firmware."""
    tracker = LatencyTracker()
    for idx, dt in enumerate((1.0, 2.0, 2.5, 4.0), start=1):
        tracker.record_command(idx, firmware="bos", kw=3.2, t=0.0, meter_kw_before=100.0)
        tracker.observe_meter(95.0, t=dt)
    tracker.record_command(99, firmware="whatsminer", kw=3.4, t=10.0, meter_kw_before=100.0)
    tracker.observe_meter(95.0, t=13.5)

    summary = tracker.summary_by_firmware()
    assert summary["bos"].count == 4
    assert summary["bos"].min_s == pytest.approx(1.0)
    assert summary["bos"].median_s == pytest.approx(2.25)
    assert summary["bos"].max_s == pytest.approx(4.0)
    assert summary["bos"].last_s == pytest.approx(4.0)
    assert summary["whatsminer"].median_s == pytest.approx(3.5)


# ---- API endpoint tests ------------------------------------------------------


def test_miners_latency_and_block_power_api(monkeypatch):
    """GET /api/miners/latency and POST /api/miners/blocks/{block}/power work over HTTP."""
    from app.services.controller import controller as live_controller

    block_map = {1: "rack-1", 2: "rack-1", 3: "rack-2"}
    fleet = MinerService(boot_seconds=0, blocks=block_map)
    fleet.latency_tracker.record_command(1, firmware="bos", kw=3.2, t=0.0, block="rack-1")
    fleet.latency_tracker.observe_miner_asleep(1, t=1.8)
    monkeypatch.setattr(live_controller, "miners", fleet)

    with TestClient(app) as client:
        lat_resp = client.get("/api/miners/latency")
        assert lat_resp.status_code == 200
        body = lat_resp.json()
        assert body["byFirmware"]["bos"]["medianS"] == pytest.approx(1.8)
        assert body["events"][0]["firmware"] == "bos"
        assert body["events"][0]["block"] == "rack-1"

        blk_resp = client.post("/api/miners/blocks/rack-1/power", json={"state": "OFF"})
        assert blk_resp.status_code == 200
        blk_body = blk_resp.json()
        assert blk_body["block"] == "rack-1"
        assert {m["id"] for m in blk_body["miners"]} == {1, 2}
        assert all(m["status"] == "OFF" for m in blk_body["miners"])

        missing = client.post("/api/miners/blocks/missing/power", json={"state": "OFF"})
        assert missing.status_code == 404
