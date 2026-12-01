"""Real Modbus TCP closed-loop acceptance tests (Task 4).

Mithra's real ``ModbusGenset`` and ``SunSpecBess`` drivers communicate over
real Modbus TCP loopback (``127.0.0.1``) with ``EmulatedModbusSite`` fed live
by ``app/sim/plant.py`` (synthetic model, indicative parameters).

Proves all three acceptance tests from ``docs/AI-TIER-REFERENCE.md`` pass over
the wire (genset trip, AI step with swings + pre-cap, and fuel-gas sag), for
both DSE GenComm and ComAp InteliGen genset maps plus SunSpec BESS.
"""

from __future__ import annotations

from contextlib import ExitStack

import pytest

from app.services.bess import SunSpecBess
from app.services.genset import ModbusGenset
from app.services.relay import ModbusRelay
from app.sim.harness import (
    TimestampedBessProxy,
    TimestampedPlcProxy,
    TimestampedRelayProxy,
    run_closed_loop,
)
from app.sim.modbus_server import (
    SUNSPEC_BASE,
    UNIT_COMAP,
    UNIT_DSE,
    UNIT_RELAY,
    UNIT_SUNSPEC,
    EmulatedModbusSite,
    comap_register_map,
    dse_register_map,
    relay_register_map,
)
from app.sim.plant import SITE, IslandPlant


def _run_over_modbus(
    *,
    event: str,
    genset_protocol: str = "dse",
    bess_kw: float = 500.0,
    relay_enabled: bool = True,
    bess_discharge_threshold_kw: float = 25.0,
    use_gpu_driver: bool = False,
    gpu_fn=None,
    on_tick_before=None,
    dur: float = 60.0,
):
    """Execute ``run_closed_loop`` with real ModbusGenset + SunSpecBess over TCP."""
    with ExitStack() as stack:
        clients_to_close: list[object] = []
        server_holder: list[EmulatedModbusSite] = []

        def make_plc(plant: IslandPlant, clock):
            srv = stack.enter_context(EmulatedModbusSite(plant, host="127.0.0.1", port=0))
            server_holder.append(srv)
            if genset_protocol == "dse":
                reg_map = dse_register_map(plant.site.gensets)
                unit_id = UNIT_DSE
            else:
                reg_map = comap_register_map(plant.site.gensets)
                unit_id = UNIT_COMAP
            driver = ModbusGenset(srv.host, srv.port, unit_id, reg_map)
            clients_to_close.append(driver._client)
            return TimestampedPlcProxy(driver, clock)

        def make_bess(plant: IslandPlant, clock):
            if bess_kw <= 0:
                return None
            srv = server_holder[0]
            driver = SunSpecBess(srv.host, srv.port, UNIT_SUNSPEC, base=SUNSPEC_BASE)
            clients_to_close.append(driver._client)
            return TimestampedBessProxy(driver, clock)

        def make_relay(plant: IslandPlant, clock):
            if not relay_enabled:
                return None
            srv = server_holder[0]
            driver = ModbusRelay(srv.host, srv.port, UNIT_RELAY, relay_register_map())
            clients_to_close.append(driver._client)
            return TimestampedRelayProxy(driver, clock)

        try:
            return run_closed_loop(
                event=event,
                policy="target",
                bess_kw=bess_kw,
                relay_enabled=relay_enabled,
                bess_discharge_threshold_kw=bess_discharge_threshold_kw,
                use_gpu_driver=use_gpu_driver,
                gpu_fn=gpu_fn,
                on_tick_before=on_tick_before,
                physics_dt=0.002,
                loop_interval=1,
                dur=dur,
                plc_factory=make_plc,
                bess_factory=make_bess,
                relay_factory=make_relay,
            )
        finally:
            for client in clients_to_close:
                try:
                    client.close()  # type: ignore[attr-defined]
                except Exception:
                    pass


def test_modbus_register_decoding_dse_comap_and_sunspec():
    """Real Modbus TCP reads decode DSE GenComm, ComAp, SunSpec BESS, and FAULT alarm."""
    plant = IslandPlant(SITE, bess_kw=500.0, relay_enabled=True)
    plant.Pb = 123.4  # + discharge
    plant.soc = 0.625 * SITE.bess_kwh  # 62.5 %

    with EmulatedModbusSite(plant, host="127.0.0.1", port=0) as srv:
        dse = ModbusGenset(srv.host, srv.port, UNIT_DSE, dse_register_map(2))
        comap = ModbusGenset(srv.host, srv.port, UNIT_COMAP, comap_register_map(2))
        bess = SunSpecBess(srv.host, srv.port, UNIT_SUNSPEC, base=SUNSPEC_BASE)
        relay = ModbusRelay(srv.host, srv.port, UNIT_RELAY, relay_register_map())
        try:
            r_dse = dse.read_power()
            r_comap = comap.read_power()
            r_bess = bess.read()
            r_relay = relay.read()

            assert r_dse.status == "OK"
            assert r_dse.generator_kw == pytest.approx(plant.total_gen_kw, abs=0.2)
            assert r_dse.frequency_hz == pytest.approx(60.0, abs=0.1)
            assert r_dse.units_online == 2
            assert r_dse.fuel_limited_kw == pytest.approx(3000.0, abs=1.0)

            assert r_comap.status == "OK"
            assert r_comap.generator_kw == pytest.approx(plant.total_gen_kw, abs=1.0)
            assert r_comap.frequency_hz == pytest.approx(60.0, abs=0.1)
            assert r_comap.units_online == 2
            assert r_comap.fuel_limited_kw == pytest.approx(3000.0, abs=1.0)

            assert r_bess.power_kw == pytest.approx(123.4, abs=0.2)
            assert r_bess.soc_pct == pytest.approx(62.5, abs=0.2)
            assert bess.models is not None and {1, 701, 713} <= set(bess.models)

            assert r_relay.pickup_81u is False
            assert r_relay.trip_81u is False
            assert r_relay.breaker_52m_closed is True

            # 81U pickup + trip + open 52-M reflected over Unit 4.
            plant.f = 58.9
            plant.relay_open = True
            r_tripped = relay.read()
            assert r_tripped.pickup_81u is True
            assert r_tripped.trip_81u is True
            assert r_tripped.breaker_52m_closed is False
            plant.f = 60.0
            plant.relay_open = False

            # Negative BESS power (charging) sign preserved over SunSpec 701.
            plant.Pb = -85.2
            assert bess.read().power_kw == pytest.approx(-85.2, abs=0.2)

            # Bus collapse sets the shutdown alarm word -> FAULT on both presets.
            plant.collapsed = 5.0
            assert dse.read_power().status == "FAULT"
            assert comap.read_power().status == "FAULT"
        finally:
            dse._client.close()
            comap._client.close()
            bess._client.close()
            relay._client.close()


def test_modbus_acceptance_1_genset_trip_dse_and_sunspec():
    """Genset trip acceptance test passes over real Modbus TCP (DSE + SunSpec)."""
    res = _run_over_modbus(
        event="trip",
        genset_protocol="dse",
        bess_kw=500.0,
        relay_enabled=True,
        bess_discharge_threshold_kw=25.0,
        dur=60.0,
    )
    assert res.survived is True
    assert res.nadir >= 57.0, res.nadir
    assert res.peak < 66.0, res.peak
    assert res.relay_opened is True
    assert res.relay_reclose_t is not None
    assert res.recovery_s is not None and res.recovery_s <= 5.0, res.recovery_s
    assert res.miners_final_kw > 150.0


def test_modbus_acceptance_2_ai_swings_and_precap_over_wire():
    """AI training swings + cold job start pre-cap pass over real Modbus TCP."""
    swings = _run_over_modbus(
        event="gpu",
        genset_protocol="dse",
        bess_kw=500.0,
        relay_enabled=True,
        dur=30.0,
    )
    assert swings.survived is True
    assert swings.relay_opened is False
    assert swings.nadir >= 59.7, swings.nadir
    assert swings.peak <= 60.3, swings.peak

    precapped = {"done": False}

    def gpu_cold_start(t: float) -> float:
        return 0.3 * SITE.gpu_kw if t < 3.0 else SITE.gpu_kw

    def apply_precap(t: float, controller, _plant) -> None:
        if not precapped["done"] and t >= 2.0:
            controller.precap_gpus(250.0)
            precapped["done"] = True

    precap = _run_over_modbus(
        event="gpu",
        genset_protocol="comap",
        bess_kw=500.0,
        relay_enabled=True,
        use_gpu_driver=True,
        gpu_fn=gpu_cold_start,
        on_tick_before=apply_precap,
        dur=80.0,
    )
    assert precap.survived is True
    assert precap.relay_opened is False
    assert precap.nadir > 59.3, precap.nadir
    assert precap.gpu_precap_released is True
    assert all(step <= 50.5 for step in precap.gpu_limit_steps_kw)


@pytest.mark.parametrize("protocol", ["dse", "comap"])
def test_modbus_acceptance_3_fuel_sag_over_wire(protocol):
    """Fuel-gas sag acceptance test passes over real Modbus TCP (DSE & ComAp + SunSpec)."""
    res = _run_over_modbus(
        event="gas",
        genset_protocol=protocol,
        bess_kw=500.0,
        relay_enabled=True,
        bess_discharge_threshold_kw=5.0,
        dur=120.0,
    )
    assert res.survived is True
    assert res.nadir >= 59.7, res.nadir
    assert res.peak <= 60.3, res.peak
    assert res.max_target_lag_ticks <= 2
    assert res.max_bess_discharge_streak_s <= 6.0, res.max_bess_discharge_streak_s
