"""Mock-based and integration tests for the 81U relay & 52-M breaker driver (Task 5)."""

from __future__ import annotations

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, create_autospec

import pytest
from fastapi.testclient import TestClient
from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ConnectionException

from app.config import Settings
from app.main import app
from app.models import RelayReading
from app.services.controller import Controller
from app.services.miners import MinerService
from app.services.relay import (
    RELAY_MAPS,
    ModbusRelay,
    RelayInterface,
    RelayRegisterMap,
    SimulatedRelay,
    get_relay,
    resolve_relay_map,
)

from .conftest import FakeClock
from .test_target_policy import T0, SitePlc


def _resp(registers: list[int], *, error: bool = False):
    r = MagicMock()
    r.isError.return_value = error
    r.registers = registers
    return r


class StubRelay(RelayInterface):
    """Test relay with controllable timestamps and flags."""

    def __init__(self, now, *, pickup_81u=False, trip_81u=False, breaker_52m_closed=True):
        """Start healthy with 52-M closed."""
        self.now = now
        self.pickup_81u = pickup_81u
        self.trip_81u = trip_81u
        self.breaker_52m_closed = breaker_52m_closed
        self.age_s = 0.0

    def read(self) -> RelayReading:
        """Return configured state stamped ``age_s`` in the past."""
        return RelayReading(
            timestamp=self.now() - timedelta(seconds=self.age_s),
            pickup_81u=self.pickup_81u,
            trip_81u=self.trip_81u,
            breaker_52m_closed=self.breaker_52m_closed,
        )


class StickyMinerService(MinerService):
    """Simulates a miner that fails to sleep when commanded OFF."""

    def __init__(self, *, sticky_id: int) -> None:
        """Start with normal fleet; ``sticky_id`` ignores OFF commands while sticky."""
        super().__init__(boot_seconds=0)
        self.sticky_id = sticky_id
        self.sticky = True

    def set_power(self, miner_id: int, power):
        """Ignore OFF on ``sticky_id`` while ``self.sticky`` is True."""
        if self.sticky and miner_id == self.sticky_id and power == "OFF":
            return self._miners[miner_id]
        return super().set_power(miner_id, power)


def _controller_with_relay(*, miners=None, reclose_healthy_seconds=5.0):
    clock = FakeClock()

    def now():
        return T0 + timedelta(seconds=clock())

    plc = SitePlc(now)
    relay = StubRelay(now)
    ctrl = Controller(
        plc=plc,
        miners=miners or MinerService(boot_seconds=0),
        buffer_factor=0.85,
        hysteresis=0.05,
        loop_interval=1,
        nominal_hz=60.0,
        control_policy="target",
        genset_rated_kw=60.0,
        gensets_installed=2,
        reserved_priority_kw=20.0,
        restore_ramp_kw=10.0,
        relay=relay,
        reclose_healthy_seconds=reclose_healthy_seconds,
        now=now,
    )
    return ctrl, plc, relay, clock


# ---- Driver unit tests -------------------------------------------------------


def test_simulated_relay_defaults_and_mutations():
    """SimulatedRelay returns healthy 52-M closed by default and reflects updates."""
    relay = SimulatedRelay()
    r0 = relay.read()
    assert r0.pickup_81u is False
    assert r0.trip_81u is False
    assert r0.breaker_52m_closed is True

    relay.pickup_81u = True
    relay.trip_81u = True
    relay.breaker_52m_closed = False
    r1 = relay.read()
    assert r1.pickup_81u is True
    assert r1.trip_81u is True
    assert r1.breaker_52m_closed is False


def test_modbus_relay_decodes_single_and_split_registers():
    """ModbusRelay decodes single status word and split breaker register via device_id=."""
    client = create_autospec(ModbusTcpClient, instance=True)
    # Single register: pickup (bit 0) + closed (bit 2) = 0x0005
    client.read_holding_registers.return_value = _resp([0x0005])
    driver = ModbusRelay("127.0.0.1", 502, unit_id=4, client=client)
    reading = driver.read()
    assert reading.pickup_81u is True
    assert reading.trip_81u is False
    assert reading.breaker_52m_closed is True
    client.read_holding_registers.assert_called_once_with(0, count=1, device_id=4)

    # Split register map: status at reg 10 (trip bit 0x02), breaker at reg 20 (open 0x00)
    client.reset_mock()
    client.read_holding_registers.side_effect = [_resp([0x0002]), _resp([0x0000])]
    split_map = RelayRegisterMap(
        name="custom_split",
        status_register=10,
        breaker_register=20,
        pickup_81u_mask=0x0001,
        trip_81u_mask=0x0002,
        breaker_closed_mask=0x0001,
        verified=True,
    )
    split_driver = ModbusRelay("127.0.0.1", 502, unit_id=4, register_map=split_map, client=client)
    split_reading = split_driver.read()
    assert split_reading.pickup_81u is False
    assert split_reading.trip_81u is True
    assert split_reading.breaker_52m_closed is False


def test_modbus_relay_stale_failover_and_unverified_warning(caplog):
    """ModbusRelay returns epoch sentinel before first read, last-good on error, and warns."""
    client = MagicMock()
    client.read_holding_registers.side_effect = ConnectionException("refused")

    with caplog.at_level(logging.WARNING):
        driver = ModbusRelay(
            "127.0.0.1",
            502,
            unit_id=4,
            register_map=RELAY_MAPS["sel_751"],
            client=client,
        )
    assert any("NOT hardware-verified" in rec.message for rec in caplog.records)

    first = driver.read()
    assert first.timestamp.year == 1970
    assert first.breaker_52m_closed is False

    # Good read followed by failure returns the original (aging) good reading.
    client.read_holding_registers.side_effect = None
    client.read_holding_registers.return_value = _resp([0x0004])
    good = driver.read()
    assert good.breaker_52m_closed is True

    client.read_holding_registers.return_value = _resp([], error=True)
    after_err = driver.read()
    assert after_err.timestamp == good.timestamp


def test_resolve_relay_map_and_factory():
    """resolve_relay_map applies overrides; get_relay defaults to NONE."""
    cfg = Settings()
    assert cfg.relay_backend == "NONE"
    assert get_relay(cfg) is None

    sim_cfg = SimpleNamespace(relay_backend="SIMULATED")
    assert isinstance(get_relay(sim_cfg), SimulatedRelay)

    mod_cfg = SimpleNamespace(
        relay_map="abb_ref615",
        relay_status_register=50,
        relay_breaker_register=51,
        relay_pickup_mask=0x0010,
        relay_trip_mask=0x0020,
        relay_breaker_closed_mask=0x0001,
    )
    resolved = resolve_relay_map(mod_cfg)
    assert resolved.status_register == 50
    assert resolved.breaker_register == 51
    assert resolved.trip_81u_mask == 0x0020

    with pytest.raises(ValueError):
        resolve_relay_map(SimpleNamespace(relay_map="nonexistent"))


# ---- Controller reclose-blocking interlock tests -----------------------------


def test_controller_holds_miners_asleep_and_gates_reclose_for_5s():
    """After 81U opens 52-M, controller sheds all miners and gates reclose for 5 s healthy Hz."""
    ctrl, plc, relay, clock = _controller_with_relay(reclose_healthy_seconds=5.0)
    ctrl.tick()
    assert ctrl.state.breaker_52m_closed is True
    assert ctrl.state.reclose_permitted is True

    # 81U trips and opens 52-M while Hz is still low.
    plc.hz = 58.9
    relay.pickup_81u = True
    relay.trip_81u = True
    relay.breaker_52m_closed = False
    decision = ctrl.tick()
    assert decision == "REMOVE"
    assert ctrl.miners_confirmed_asleep() is True
    assert ctrl.state.reclose_permitted is False
    assert ctrl.reclose_status() == (False, "81U trip active")

    # Frequency recovers, 81U clears, 52-M still open: reclose blocked until 5 s elapsed.
    plc.hz = 60.0
    relay.pickup_81u = False
    relay.trip_81u = False
    for step in range(5):
        clock.advance(1.0)
        ctrl.tick()
        assert ctrl.miners_confirmed_asleep() is True  # never restores while 52-M open
        assert ctrl.state.reclose_permitted is False
        assert ctrl.reclose_status() == (False, "waiting for healthy bus frequency")

    # After 5.0 s of healthy Hz with miners confirmed asleep -> reclose permitted.
    clock.advance(1.0)
    ctrl.tick()
    assert ctrl.state.reclose_permitted is True
    assert ctrl.reclose_status() == (True, None)

    # Once 52-M closes, controller begins bounded miner restoration.
    relay.breaker_52m_closed = True
    clock.advance(1.0)
    assert ctrl.tick() == "ADD"
    assert ctrl.miners_confirmed_asleep() is False


def test_reclose_blocked_until_sticky_miner_confirmed_asleep():
    """If any miner remains ON after OFF command, reclose stays blocked indefinitely."""
    sticky_fleet = StickyMinerService(sticky_id=1)
    ctrl, plc, relay, clock = _controller_with_relay(
        miners=sticky_fleet, reclose_healthy_seconds=2.0
    )
    relay.breaker_52m_closed = False
    plc.hz = 60.0

    for _ in range(5):
        clock.advance(1.0)
        ctrl.tick()
        assert ctrl.miners_confirmed_asleep() is False
        assert ctrl.state.reclose_permitted is False
        assert ctrl.reclose_status() == (False, "miners not confirmed asleep")

    # Once miner 1 actually goes OFF, the healthy timer starts and permits reclose.
    sticky_fleet.sticky = False
    clock.advance(1.0)
    ctrl.tick()
    assert ctrl.miners_confirmed_asleep() is True
    assert ctrl.state.reclose_permitted is False  # timer just started

    clock.advance(2.0)
    ctrl.tick()
    assert ctrl.state.reclose_permitted is True


def test_stale_relay_reading_blocks_reclose_and_sheds():
    """A stale relay reading triggers conservative shed and blocks reclose."""
    ctrl, _plc, relay, clock = _controller_with_relay()
    relay.age_s = 60.0
    clock.advance(1.0)
    assert ctrl.tick() == "REMOVE"
    assert ctrl.state.data_stale is True
    assert ctrl.state.reclose_permitted is False
    assert ctrl.reclose_status() == (False, "stale data")


# ---- API endpoint test -------------------------------------------------------


def test_api_relay_endpoint_contract():
    """GET /api/relay exposes read-only relay status and supervisory reclose permissive."""
    with TestClient(app) as client:
        resp = client.get("/api/relay")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {
        "backend",
        "reading",
        "stale",
        "minersConfirmedAsleep",
        "reclosePermitted",
        "recloseBlockedReason",
    }
    assert body["backend"] == "NONE"
    assert body["reading"] is None
