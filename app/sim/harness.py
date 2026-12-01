"""Closed-loop simulation harness pairing ``Controller`` (1 s) with ``IslandPlant`` (2 ms).

Single reusable harness for both Task 3 (in-process closed-loop CI acceptance
tests) and Task 4 (real Modbus TCP over the wire against an emulated server).

All default site parameters are synthetic model, indicative parameters.
``legacy`` remains the application default; this harness passes an explicit
``control_policy`` when constructing test controllers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Literal, Optional

from app.models import BessReading, GpuTierReading, Miner, PlcReading, RelayReading
from app.services.bess import BessInterface
from app.services.controller import Controller
from app.services.gpu import GpuTierInterface
from app.services.plc import PlcInterface
from app.services.relay import RelayInterface
from app.sim.plant import (
    EVENTS,
    SITE,
    IslandPlant,
    SiteParams,
    event_avail_kw,
    event_gpu_kw,
)


class SimClock:
    """Deterministic simulated clock for closed-loop controller runs."""

    def __init__(self, start: Optional[datetime] = None) -> None:
        """Start at a fixed UTC timestamp."""
        self._start = start or datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
        self.t: float = 0.0

    def set_t(self, seconds: float) -> None:
        """Set elapsed simulation time in seconds."""
        self.t = float(seconds)

    def now(self) -> datetime:
        """Return the current simulated UTC datetime."""
        return self._start + timedelta(seconds=self.t)


class PlantPlcAdapter(PlcInterface):
    """Reads bus kW, Hz, online gensets, and fuel-limited kW from ``IslandPlant``."""

    def __init__(
        self,
        plant: IslandPlant,
        clock: SimClock,
        *,
        report_capacity: bool = True,
    ) -> None:
        """Bind to an ``IslandPlant`` and simulated clock."""
        self.plant = plant
        self.clock = clock
        self.report_capacity = report_capacity

    def read_power(self) -> PlcReading:
        """Snapshot the plant's genset bus telemetry."""
        if not self.plant.survived:
            return PlcReading(
                timestamp=self.clock.now(),
                generator_kw=0.0,
                status="FAULT",
                frequency_hz=0.0,
                units_online=0,
                fuel_limited_kw=0.0 if self.report_capacity else None,
            )
        return PlcReading(
            timestamp=self.clock.now(),
            generator_kw=round(self.plant.total_gen_kw, 2),
            status="OK",
            frequency_hz=round(self.plant.f, 3),
            units_online=self.plant.units_online if self.report_capacity else None,
            fuel_limited_kw=(
                round(self.plant.total_available_kw, 2) if self.report_capacity else None
            ),
        )


class PlantBessAdapter(BessInterface):
    """Reads BESS AC power (+ discharge) and SOC from ``IslandPlant``."""

    def __init__(self, plant: IslandPlant, clock: SimClock) -> None:
        """Bind to an ``IslandPlant`` and simulated clock."""
        self.plant = plant
        self.clock = clock

    def read(self) -> BessReading:
        """Snapshot the plant's grid-forming battery telemetry."""
        return BessReading(
            timestamp=self.clock.now(),
            power_kw=round(self.plant.Pb, 2),
            soc_pct=round(self.plant.bess_soc_pct, 1),
        )


class PlantGpuAdapter(GpuTierInterface):
    """Simulates a GPU tier whose draw is clamped by controller power limits."""

    def __init__(
        self,
        clock: SimClock,
        *,
        gpus: int = 686,
        min_limit_w: float = 200.0,
        default_limit_w: float = 700.0,
        initial_demand_kw: float = 480.0,
    ) -> None:
        """Initialise the GPU tier at its default per-GPU power limit."""
        self.clock = clock
        self.gpus = gpus
        self.min_limit_w = min_limit_w
        self.default_limit_w = default_limit_w
        self.limit_w = default_limit_w
        self.demand_kw = initial_demand_kw
        self.limit_history: list[tuple[float, float]] = [(0.0, default_limit_w)]

    @property
    def actual_kw(self) -> float:
        """Electrical draw after enforcing the current per-GPU power limit."""
        return min(self.demand_kw, self.gpus * self.limit_w / 1000.0)

    def read(self) -> GpuTierReading:
        """Return measured draw and enforced limits."""
        return GpuTierReading(
            timestamp=self.clock.now(),
            power_kw=round(self.actual_kw, 3),
            limit_kw=round(self.gpus * self.limit_w / 1000.0, 3),
            gpus=self.gpus,
            min_limit_w=self.min_limit_w,
            default_limit_w=self.default_limit_w,
        )

    def set_power_limit_w(self, watts: float) -> None:
        """Enforce a new per-GPU limit and record it for acceptance assertions."""
        self.limit_w = float(watts)
        self.limit_history.append((self.clock.t, self.limit_w))


class PlantMinerFleet:
    """MinerService-compatible fleet of PDU blocks wired to ``IslandPlant``.

    Uses <= 99 blocks to respect ``Miner.id`` / ``Miner.priority`` validation
    while matching the full 1.305 MW interruptible fleet capacity of ``SITE``.
    """

    def __init__(
        self,
        total_kw: float,
        *,
        blocks: int = 92,
        initial_on_kw: float = 0.0,
        clock: Optional[SimClock] = None,
    ) -> None:
        """Create ``blocks`` equal-sized miner blocks."""
        self.clock = clock or SimClock()
        self.block_kw = round(total_kw / blocks, 4)
        self._miners: dict[int, Miner] = {}
        on_count = int(round(initial_on_kw / self.block_kw)) if self.block_kw > 0 else 0
        for idx in range(1, blocks + 1):
            status: Literal["ON", "OFF"] = "ON" if idx <= on_count else "OFF"
            self._miners[idx] = Miner(
                id=idx,
                ip=f"10.0.1.{idx}",
                priority=idx,
                status=status,
                power_kw=self.block_kw,
                hashrate_mhs=100.0 if status == "ON" else None,
                last_seen=self.clock.now(),
            )

    @property
    def committed_kw(self) -> float:
        """Total kW of miners currently commanded ON or BOOTING."""
        return sum(m.power_kw for m in self._miners.values() if m.status in ("ON", "BOOTING"))

    def force_all_off(self) -> None:
        """Mark all miners OFF (e.g. after 81U opens miner feeder 52-M)."""
        now = self.clock.now()
        for m in self._miners.values():
            m.status = "OFF"
            m.hashrate_mhs = None
            m.last_seen = now

    def list_miners(self) -> list[Miner]:
        """Return all miner blocks sorted by id."""
        return [self._miners[mid] for mid in sorted(self._miners)]

    def set_power(self, miner_id: int, power: Literal["ON", "OFF"]) -> Miner:
        """Turn one miner block ON or OFF immediately in the fleet model."""
        m = self._miners[miner_id]
        m.status = power
        m.hashrate_mhs = 100.0 if power == "ON" else None
        m.last_seen = self.clock.now()
        return m


class TimestampedPlcProxy(PlcInterface):
    """Wraps any ``PlcInterface`` (e.g. ``ModbusGenset``) with ``SimClock`` time."""

    def __init__(self, inner: PlcInterface, clock: SimClock) -> None:
        """Store the wrapped PLC driver and simulated clock."""
        self.inner = inner
        self.clock = clock

    def read_power(self) -> PlcReading:
        """Read from ``inner`` and stamp the fresh reading with simulated time."""
        reading = self.inner.read_power()
        return reading.model_copy(update={"timestamp": self.clock.now()})


class TimestampedBessProxy(BessInterface):
    """Wraps any ``BessInterface`` (e.g. ``SunSpecBess``) with ``SimClock`` time."""

    def __init__(self, inner: BessInterface, clock: SimClock) -> None:
        """Store the wrapped BESS driver and simulated clock."""
        self.inner = inner
        self.clock = clock

    def read(self) -> BessReading:
        """Read from ``inner`` and stamp fresh readings with simulated time."""
        reading = self.inner.read()
        # Preserve epoch sentinel from a failed/uninitialized SunSpec read.
        if reading.timestamp.year <= 1970:
            return reading
        return reading.model_copy(update={"timestamp": self.clock.now()})


class PlantRelayAdapter(RelayInterface):
    """Reads 81U pickup/trip and 52-M breaker status from ``IslandPlant``."""

    def __init__(self, plant: IslandPlant, clock: SimClock) -> None:
        """Bind to an ``IslandPlant`` and simulated clock."""
        self.plant = plant
        self.clock = clock

    def read(self) -> RelayReading:
        """Snapshot the plant's 81U relay and 52-M breaker state."""
        pickup = self.plant.survived and self.plant.f < self.plant.site.relay_pickup
        return RelayReading(
            timestamp=self.clock.now(),
            pickup_81u=pickup,
            trip_81u=self.plant.relay_open and pickup,
            breaker_52m_closed=not self.plant.relay_open,
        )


class TimestampedRelayProxy(RelayInterface):
    """Wraps any ``RelayInterface`` (e.g. ``ModbusRelay``) with ``SimClock`` time."""

    def __init__(self, inner: RelayInterface, clock: SimClock) -> None:
        """Store the wrapped relay driver and simulated clock."""
        self.inner = inner
        self.clock = clock

    def read(self) -> RelayReading:
        """Read from ``inner`` and stamp fresh readings with simulated time."""
        reading = self.inner.read()
        if reading.timestamp.year <= 1970:
            return reading
        return reading.model_copy(update={"timestamp": self.clock.now()})


@dataclass
class ClosedLoopResult:
    """Telemetry and acceptance diagnostics from a closed-loop run."""

    event: str
    policy: str
    survived: bool
    collapsed: Optional[float]
    nadir: float
    peak: float
    relay_opened: bool
    relay_open_t: Optional[float]
    relay_reclose_t: Optional[float]
    recovery_s: Optional[float]  # seconds after t_event until Hz stays inside +/-0.3 Hz
    max_bess_discharge_streak_s: float
    max_target_lag_ticks: int
    miners_final_kw: float
    gpu_limit_steps_kw: list[float] = field(default_factory=list)
    gpu_precap_released: bool = True
    ticks: int = 0
    plant_log: list[tuple[float, str]] = field(default_factory=list)


def run_closed_loop(
    *,
    event: str,
    policy: Literal["legacy", "target"] = "target",
    site: SiteParams = SITE,
    bess_kw: float = 500.0,
    relay_enabled: bool = True,
    latency: float = 3.0,
    physics_dt: float = 0.002,
    loop_interval: int = 1,
    dur: Optional[float] = None,
    buffer_factor: float = 0.85,
    restore_ramp_kw: float = 50.0,
    hysteresis: float = 0.02,
    bess_discharge_threshold_kw: float = 5.0,
    bess_discharge_seconds: float = 5.0,
    report_capacity: bool = True,
    use_gpu_driver: bool = False,
    gpu_fn: Optional[Callable[[float], float]] = None,
    avail_fn: Optional[Callable[[float], list[float]]] = None,
    on_tick_before: Optional[Callable[[float, Controller, IslandPlant], None]] = None,
    plc_factory: Optional[Callable[[IslandPlant, SimClock], PlcInterface]] = None,
    bess_factory: Optional[Callable[[IslandPlant, SimClock], Optional[BessInterface]]] = None,
    relay_factory: Optional[Callable[[IslandPlant, SimClock], Optional[RelayInterface]]] = None,
    on_physics_step: Optional[Callable[[IslandPlant], None]] = None,
) -> ClosedLoopResult:
    """Run ``Controller`` at ``loop_interval`` s against ``IslandPlant`` at ``physics_dt`` s."""
    ev = EVENTS[event]
    t_event = ev.t0
    total_dur = ev.dur if dur is None else float(dur)
    get_gpu = gpu_fn if gpu_fn is not None else (lambda t: event_gpu_kw(event, t, t_event, site))
    get_avail = (
        avail_fn
        if avail_fn is not None
        else (lambda t: event_avail_kw(event, t, t_event, site))
    )

    clock = SimClock()
    target0 = max(
        0.0,
        min(
            site.miner_full_kw,
            0.85 * site.gensets * site.rated_kw - site.priority_full_kw,
        ),
    )
    fleet = PlantMinerFleet(
        site.miner_full_kw,
        blocks=92,
        initial_on_kw=target0,
        clock=clock,
    )
    plant = IslandPlant(
        site,
        bess_kw=bess_kw,
        relay_enabled=relay_enabled,
        initial_gpu_kw=get_gpu(0.0),
        initial_miners_kw=fleet.committed_kw,
    )

    plc = (
        plc_factory(plant, clock)
        if plc_factory is not None
        else PlantPlcAdapter(plant, clock, report_capacity=report_capacity)
    )
    if bess_factory is not None:
        bess = bess_factory(plant, clock)
    elif bess_kw > 0:
        bess = PlantBessAdapter(plant, clock)
    else:
        bess = None

    gpu_adapter: Optional[PlantGpuAdapter] = None
    if use_gpu_driver:
        gpu_adapter = PlantGpuAdapter(clock, initial_demand_kw=get_gpu(0.0))

    if relay_factory is not None:
        relay = relay_factory(plant, clock)
    elif relay_enabled and policy == "target":
        relay = PlantRelayAdapter(plant, clock)
    else:
        relay = None

    controller = Controller(
        plc=plc,
        miners=fleet,  # type: ignore[arg-type]
        buffer_factor=buffer_factor,
        hysteresis=hysteresis,
        loop_interval=loop_interval,
        nominal_hz=site.f0,
        control_policy=policy,
        bess=bess,
        genset_rated_kw=site.rated_kw,
        gensets_installed=site.gensets,
        reserved_priority_kw=site.priority_full_kw,
        restore_ramp_kw=restore_ramp_kw,
        bess_discharge_threshold_kw=bess_discharge_threshold_kw,
        bess_discharge_seconds=bess_discharge_seconds,
        gpu=gpu_adapter,
        aux_priority_kw=site.aux_kw,
        gpu_release_step_kw=50.0,
        relay=relay,
        reclose_healthy_seconds=5.0,
        now=clock.now,
    )

    steps = int(round(total_dur / physics_dt))
    next_tick = t_event + loop_interval / 2.0
    healthy_s = 0.0
    relay_opened = False
    relay_open_t: Optional[float] = None
    relay_reclose_t: Optional[float] = None
    ticks = 0

    bess_streak_s = 0.0
    max_bess_streak_s = 0.0
    over_target_ticks = 0
    max_over_target_ticks = 0

    # Track when frequency first settles back inside +/- 0.3 Hz for >= 1.0 s after t_event.
    last_out_of_band_t: Optional[float] = None
    seen_excursion = False
    settled_recovery_s: Optional[float] = None
    in_band_since_t: Optional[float] = None

    for k in range(steps + 1):
        t = k * physics_dt
        clock.set_t(t)
        plant.t = t

        if event == "trip" and t >= t_event and site.gensets > 1 and plant.online[1]:
            plant.trip_genset(1, t=t)

        gpu_demand = get_gpu(t)
        if gpu_adapter is not None:
            gpu_adapter.demand_kw = gpu_demand
            gpu_draw = gpu_adapter.actual_kw
        else:
            gpu_draw = gpu_demand
        prio = gpu_draw + site.aux_kw
        avail = get_avail(t)

        if plant.collapsed is None:
            if plant.step_relay(physics_dt, t=t):
                relay_opened = True
                relay_open_t = t
                if relay is None:
                    fleet.force_all_off()

            if on_physics_step is not None:
                on_physics_step(plant)

            if t >= next_tick:
                ticks += 1
                if on_tick_before is not None:
                    on_tick_before(t, controller, plant)

                if relay is not None:
                    # Real Controller reads 81U/52-M, commands miners OFF, and
                    # blocks reclose_permitted until miners are asleep + 5 s Hz.
                    controller.tick()
                    if plant.relay_open:
                        if controller.state.reclose_permitted:
                            plant.reclose_miner_feeder(t=t)
                            relay_reclose_t = t
                    else:
                        cmd_kw = fleet.committed_kw
                        if abs(cmd_kw - plant.miners_cmd) > 1e-3:
                            plant.command_miners(cmd_kw, delay_s=latency, t=t)
                elif plant.relay_open:
                    # Legacy fallback when no relay driver is attached.
                    fleet.force_all_off()
                    healthy_s = healthy_s + loop_interval if abs(plant.f - site.f0) < 0.3 else 0.0
                    if healthy_s >= 5.0:
                        plant.reclose_miner_feeder(t=t)
                        relay_reclose_t = t
                        healthy_s = 0.0
                else:
                    controller.tick()
                    cmd_kw = fleet.committed_kw
                    if abs(cmd_kw - plant.miners_cmd) > 1e-3:
                        plant.command_miners(cmd_kw, delay_s=latency, t=t)

                # Track how many ticks fleet committed_kw exceeds controller target.
                if not plant.relay_open and controller.state.target_kw is not None:
                    if fleet.committed_kw > controller.state.target_kw + fleet.block_kw:
                        over_target_ticks += 1
                        max_over_target_ticks = max(max_over_target_ticks, over_target_ticks)
                    else:
                        over_target_ticks = 0

                next_tick += loop_interval

        plant.step_physics(physics_dt, prio_kw=prio, avail_kw=avail, t=t, t_event=t_event)

        if plant.collapsed is None and t >= t_event:
            if abs(plant.f - site.f0) > 0.3:
                seen_excursion = True
                last_out_of_band_t = t
                in_band_since_t = None
            elif seen_excursion and settled_recovery_s is None:
                if in_band_since_t is None:
                    in_band_since_t = t
                elif t - in_band_since_t >= 1.0:
                    settled_recovery_s = max(0.0, in_band_since_t - t_event)
            if plant.Pb > bess_discharge_threshold_kw:
                bess_streak_s += physics_dt
                max_bess_streak_s = max(max_bess_streak_s, bess_streak_s)
            else:
                bess_streak_s = 0.0

    recovery_s: Optional[float] = None
    if plant.survived:
        if not seen_excursion:
            recovery_s = 0.0
        elif settled_recovery_s is not None:
            recovery_s = settled_recovery_s
        elif last_out_of_band_t is not None:
            recovery_s = max(0.0, last_out_of_band_t - t_event)

    gpu_steps_kw: list[float] = []
    if gpu_adapter is not None and len(gpu_adapter.limit_history) > 1:
        for idx in range(1, len(gpu_adapter.limit_history)):
            prev_w = gpu_adapter.limit_history[idx - 1][1]
            cur_w = gpu_adapter.limit_history[idx][1]
            if cur_w > prev_w:
                gpu_steps_kw.append((cur_w - prev_w) * gpu_adapter.gpus / 1000.0)

    return ClosedLoopResult(
        event=event,
        policy=policy,
        survived=plant.survived,
        collapsed=plant.collapsed,
        nadir=plant.nadir if plant.survived else min(plant.nadir, site.uf_fast),
        peak=plant.peak,
        relay_opened=relay_opened,
        relay_open_t=relay_open_t,
        relay_reclose_t=relay_reclose_t,
        recovery_s=recovery_s,
        max_bess_discharge_streak_s=round(max_bess_streak_s, 3),
        max_target_lag_ticks=max_over_target_ticks,
        miners_final_kw=round(plant.miners_act, 2),
        gpu_limit_steps_kw=gpu_steps_kw,
        gpu_precap_released=(controller.state.gpu_precap_w is None),
        ticks=ticks,
        plant_log=list(plant.log),
    )
