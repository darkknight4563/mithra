"""Mithra island-bus plant model (synthetic model, indicative parameters).

Single source of truth for the islanded gas-genset bus carrying a priority AI
(GPU) tier plus an interruptible Bitcoin miner fleet. Ported verbatim from
``model.mjs`` (aggregate swing equation, isochronous PI governors with
anti-windup and turbo memory, grid-forming BESS droop, 81U under-frequency
relay on the miner feeder, and miner release latency / restart ramp).

All default parameters are indicative synthetic values until calibrated from
real site recordings. Fast protection (81U relay, genset trips, BESS droop) is
hardware; Mithra's supervisory loop acts on the slower 1 s+ timescale only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Optional


def _js_round(value: float) -> int:
    """Match JS Math.round for non-negative floats (half away from zero)."""
    return int(math.floor(value + 0.5))


@dataclass(frozen=True)
class SiteParams:
    """Physical and protection parameters of an islanded gas-genset site.

    Defaults match ``SITE`` in ``model.mjs`` (synthetic reference site:
    2 x 1.5 MW lean-burn gas recips at 60 Hz, 480 kW GPUs + 200 kW priority
    aux, 230 x 5.676 kW hydro ASICs = 1.31 MW interruptible).
    """

    f0: float = 60.0  # Hz nominal bus frequency
    gensets: int = 2  # lean-burn gas recips (G3516 / J420 class)
    rated_kw: float = 1500.0  # per genset electrical rating (kW)
    H: float = 1.0  # s, inertia constant per genset on rated_kw
    Te: float = 0.6  # s, engine power lag (turbo/fuel) when loading
    Te_down: float = 0.3  # s, engine power lag when unloading
    ramp_up: float = 0.25  # pu/s, max rate of new engine power increase
    Kp: float = 20.0  # pu power per pu speed error (5% droop equivalent)
    Ki: float = 4.0  # 1/s, isochronous integral gain (with anti-windup)
    gpu_kw: float = 480.0  # priority GPU tier full draw (kW)
    aux_kw: float = 200.0  # priority cooling, controls, comms (kW)
    miner_kw: float = 5.676  # per hydro ASIC (kW)
    miners: int = 230  # interruptible ASIC count
    bess_kwh: float = 1000.0  # BESS energy capacity (kWh)
    # Hardware protection settings (indicative; owned by protection engineer)
    uf_fast: float = 54.0  # Hz, instantaneous under-frequency trip
    uf_slow: float = 57.0  # Hz, time-delayed under-frequency trip pickup
    uf_slow_s: float = 2.0  # s, time below uf_slow before bus trip
    of_trip: float = 66.0  # Hz, over-frequency trip
    relay_pickup: float = 59.3  # Hz, 81U stage-1 pickup on miner feeder
    relay_clear: float = 0.2  # s, 81U relay + breaker clearing time
    # Auxiliary physical constants from model.mjs
    boost_tau_s: float = 3.0  # s, turbo boost memory decay constant
    bess_droop_hz: float = 0.5  # Hz, full BESS droop band
    bess_tau_s: float = 0.03  # s, inverter response lag
    bess_eff: float = 0.95  # one-way BESS efficiency
    miner_restart_ramp_kw_s: float = 100.0  # kW/s, ASIC power-up ramp

    @property
    def miner_full_kw(self) -> float:
        """Total installed interruptible miner fleet capacity (kW)."""
        return self.miners * self.miner_kw

    @property
    def priority_full_kw(self) -> float:
        """Full priority AI + auxiliary load (kW)."""
        return self.gpu_kw + self.aux_kw


@dataclass(frozen=True)
class ArchConfig:
    """Built-in control architecture preset matching ``ARCH`` in model.mjs."""

    label: str
    loop: float  # supervisory loop interval (s)
    relay: bool  # 81U stage-1 relay enabled on miner feeder
    policy: str  # "today" (legacy) or "target"


@dataclass(frozen=True)
class EventConfig:
    """Disturbance scenario preset matching ``EVENTS`` in model.mjs."""

    label: str
    dur: float  # total simulation duration (s)
    dt: float  # integration timestep (s)
    t0: float  # disturbance onset time (s)


SITE = SiteParams()

ARCH: dict[str, ArchConfig] = {
    "today": ArchConfig(
        label="Mithra today: 10 s loop, one miner per loop",
        loop=10.0,
        relay=False,
        policy="today",
    ),
    "fast": ArchConfig(
        label="Supervisory only: 1 s loop, shed to target",
        loop=1.0,
        relay=False,
        policy="target",
    ),
    "twospeed": ArchConfig(
        label="Two-speed: 81U relay on miner feeder + 1 s Mithra restore",
        loop=1.0,
        relay=True,
        policy="target",
    ),
}

EVENTS: dict[str, EventConfig] = {
    "trip": EventConfig(
        label="Genset trip (1 of 2 units lost)",
        dur=60.0,
        dt=0.002,
        t0=2.0,
    ),
    "gpu": EventConfig(
        label="AI training load swings (30 % ↔ 100 %, 4 s period)",
        dur=30.0,
        dt=0.002,
        t0=2.0,
    ),
    "gas": EventConfig(
        label="Fuel-gas sag (3.0 → 1.8 MW available over 60 s)",
        dur=360.0,
        dt=0.01,
        t0=10.0,
    ),
}


@dataclass(frozen=True)
class PlantRow:
    """Single sampled row from a simulation trace."""

    t: float
    f: float
    gen: float
    bess: float
    miners: float
    prio: float
    demand_prio: float


@dataclass
class SimResult:
    """Full output of a disturbance simulation (synthetic unless calibrated)."""

    t_event: float
    event: str
    arch: str
    bess_kw: float
    latency: float
    collapsed: Optional[float]
    survived: bool
    nadir: float
    peak: float
    max_rocof: float
    bess_kwh_out: float
    bess_soc_end: float
    nadir_late: float
    peak_late: float
    miner_kwh_lost_vs_full: float
    prio_unserved_kwh: float
    rows: list[PlantRow] = field(default_factory=list)
    log: list[tuple[float, str]] = field(default_factory=list)


class IslandPlant:
    """Stateful physical model of an islanded gas-genset bus.

    Drives the fast physical layer (swing equation, isochronous PI governors
    with anti-windup and turbo memory, grid-forming BESS droop, 81U relay on
    the miner feeder, and miner command-latency queue + restart ramp).

    Used both by `simulate()` (with built-in supervisory policies) and by
    closed-loop controller / Modbus tests where Mithra's real `Controller`
    reads state and issues miner commands on its own 1 s cadence.
    """

    def __init__(
        self,
        site: SiteParams = SITE,
        *,
        bess_kw: float = 0.0,
        relay_enabled: bool = True,
        initial_gpu_kw: Optional[float] = None,
        initial_miners_kw: Optional[float] = None,
        initial_soc_fraction: float = 0.5,
    ) -> None:
        """Initialise the island bus in steady state at nominal frequency."""
        self.site = site
        self.bess_kw = float(bess_kw)
        self.relay_enabled = relay_enabled

        if initial_miners_kw is None:
            target0 = max(
                0.0,
                min(
                    site.miner_full_kw,
                    0.85 * site.gensets * site.rated_kw - site.priority_full_kw,
                ),
            )
            initial_miners_kw = math.floor(target0 / site.miner_kw) * site.miner_kw

        gpu0 = site.gpu_kw if initial_gpu_kw is None else float(initial_gpu_kw)
        self.miners_cmd: float = float(initial_miners_kw)
        self.miners_act: float = float(initial_miners_kw)
        self.up_target: float = float(initial_miners_kw)
        self.prio_kw: float = gpu0 + site.aux_kw

        self.online: list[bool] = [True] * site.gensets
        self.avail_kw: list[float] = [site.rated_kw] * site.gensets
        load0 = self.prio_kw + self.miners_act
        self.Pm: list[float] = [load0 / site.gensets] * site.gensets
        self.I: list[float] = [p / site.rated_kw for p in self.Pm]
        self.boost: list[float] = list(self.Pm)
        self.limited: list[bool] = [False] * site.gensets

        self.t: float = 0.0
        self.f: float = site.f0
        self.Pb: float = 0.0
        self.soc: float = initial_soc_fraction * site.bess_kwh
        self.relay_timer: Optional[float] = None
        self.relay_open: bool = False
        self.queue: list[tuple[float, float]] = []  # (execute_at_t, level_kw)

        self.low_timer: float = 0.0
        self.collapsed: Optional[float] = None
        self.nadir: float = site.f0
        self.peak: float = site.f0
        self.nadir_late: float = site.f0
        self.peak_late: float = site.f0
        self.prio_unserved_kwh: float = 0.0
        self.miner_kwh_lost: float = 0.0
        self.bess_kwh_out: float = 0.0
        self.max_rocof: float = 0.0
        self._last_f: float = site.f0
        self.log: list[tuple[float, str]] = []

    @property
    def survived(self) -> bool:
        """True if no under/over-frequency bus collapse has occurred."""
        return self.collapsed is None

    @property
    def total_gen_kw(self) -> float:
        """Total electrical output of online gensets (0 after bus collapse)."""
        if self.collapsed is not None:
            return 0.0
        return sum(p for o, p in zip(self.online, self.Pm) if o)

    @property
    def units_online(self) -> int:
        """Count of gensets currently closed onto the bus."""
        if self.collapsed is not None:
            return 0
        return sum(1 for o in self.online if o)

    @property
    def total_available_kw(self) -> float:
        """Sum of fuel-limited available kW across online gensets."""
        if self.collapsed is not None:
            return 0.0
        return sum(a for o, a in zip(self.online, self.avail_kw) if o)

    @property
    def bess_soc_pct(self) -> float:
        """Current BESS state of charge as a percentage [0, 100]."""
        if self.site.bess_kwh <= 0:
            return 0.0
        return max(0.0, min(100.0, 100.0 * self.soc / self.site.bess_kwh))

    def trip_genset(self, index: int, *, t: Optional[float] = None) -> None:
        """Open genset breaker ``index``, dropping its output to 0 immediately."""
        now = self.t if t is None else t
        if 0 <= index < self.site.gensets and self.online[index]:
            self.online[index] = False
            self.Pm[index] = 0.0
            self.log.append((now, f"Genset {index + 1} trips"))

    def command_miners(
        self,
        level_kw: float,
        *,
        delay_s: float = 0.0,
        t: Optional[float] = None,
    ) -> None:
        """Queue a supervisory miner power setpoint to take effect after ``delay_s``."""
        now = self.t if t is None else t
        clamped = max(0.0, min(self.site.miner_full_kw, float(level_kw)))
        self.miners_cmd = clamped
        self.queue.append((now + max(0.0, delay_s), clamped))

    def reclose_miner_feeder(
        self,
        *,
        t: Optional[float] = None,
        message: str = "Mithra: miners held asleep, feeder reclosed",
    ) -> None:
        """Close the 81U miner feeder breaker once bus frequency is healthy."""
        now = self.t if t is None else t
        if self.relay_open:
            self.relay_open = False
            self.log.append((now, message))

    def step_relay(self, dt: float, *, t: Optional[float] = None) -> bool:
        """Run the fast 81U under-frequency relay on the miner feeder.

        Returns True on the tick the relay opens the miner feeder breaker.
        """
        now = self.t if t is None else t
        if self.collapsed is not None or not self.relay_enabled or self.relay_open:
            return False
        if self.f < self.site.relay_pickup:
            self.relay_timer = 0.0 if self.relay_timer is None else self.relay_timer + dt
        else:
            self.relay_timer = None
        if self.relay_timer is not None and self.relay_timer >= self.site.relay_clear:
            self.relay_open = True
            self.miners_act = 0.0
            self.miners_cmd = 0.0
            self.up_target = 0.0
            self.queue.clear()
            self.log.append((now, "Miner feeder breaker opens (81U)"))
            return True
        return False

    def step_physics(
        self,
        dt: float,
        *,
        prio_kw: float,
        avail_kw: list[float],
        t: Optional[float] = None,
        t_event: float = 0.0,
    ) -> None:
        """Advance miner actuation, governors, BESS droop, swing equation, and trips."""
        now = self.t if t is None else t
        self.t = now
        self.prio_kw = float(prio_kw)
        self.avail_kw = list(avail_kw)
        s = self.site

        if self.collapsed is not None:
            self.prio_unserved_kwh += prio_kw * dt / 3600.0
            return

        # Apply miner commands whose latency has elapsed.
        while self.queue and self.queue[0][0] <= now:
            _, level = self.queue.pop(0)
            self.up_target = level
            if level < self.miners_act:
                self.miners_act = level  # curtail releases power once command lands

        if self.relay_open:
            self.miners_act = 0.0
        elif self.miners_act < self.up_target:
            self.miners_act = min(
                self.up_target, self.miners_act + s.miner_restart_ramp_kw_s * dt
            )

        # Governors and engines (isochronous PI with anti-windup and turbo memory).
        err = (s.f0 - self.f) / s.f0
        for i in range(s.gensets):
            if not self.online[i]:
                continue
            avail_i = avail_kw[i]
            cap = avail_i / s.rated_kw
            if not (self.limited[i] and err > 0.0):
                self.I[i] = min(max(self.I[i] + s.Ki * err * dt, 0.0), cap)
            u = min(max(s.Kp * err + self.I[i], 0.0), cap) * s.rated_kw
            tau = s.Te if u > self.Pm[i] else s.Te_down
            delta = (u - self.Pm[i]) / tau * dt
            # Turbo memory: regaining recently held power is fast; only new load ramps.
            self.boost[i] = max(
                self.Pm[i],
                self.boost[i] - (self.boost[i] - self.Pm[i]) * dt / s.boost_tau_s,
            )
            delta_free = delta
            if self.Pm[i] + delta > self.boost[i]:
                delta = min(
                    delta,
                    max(self.boost[i] - self.Pm[i], 0.0) + s.ramp_up * s.rated_kw * dt,
                )
            self.limited[i] = delta < delta_free - 1e-9 or self.Pm[i] + delta >= avail_i
            self.Pm[i] = min(self.Pm[i] + delta, avail_i)

        # Grid-forming BESS: fast frequency droop, full output at +/- bess_droop_hz.
        if self.bess_kw > 0.0:
            tgt = self.bess_kw * max(-1.0, min(1.0, (s.f0 - self.f) / s.bess_droop_hz))
            if tgt > 0.0 and self.soc <= 0.0:
                tgt = 0.0
            if tgt < 0.0 and self.soc >= s.bess_kwh:
                tgt = 0.0
            self.Pb += (tgt - self.Pb) * min(1.0, dt / s.bess_tau_s)
            eff_mult = 1.0 / s.bess_eff if self.Pb > 0.0 else s.bess_eff
            self.soc -= self.Pb * dt / 3600.0 * eff_mult
            if self.Pb > 0.0:
                self.bess_kwh_out += self.Pb * dt / 3600.0

        # Aggregate swing equation.
        load = prio_kw + self.miners_act
        h_sum = sum(2.0 * s.H * s.rated_kw for o in self.online if o)
        gen = sum(self.Pm[i] for i in range(s.gensets) if self.online[i])
        self.f += s.f0 * (gen + self.Pb - load) / h_sum * dt

        rocof = abs(self.f - self._last_f) / dt
        self._last_f = self.f
        if now > 0.01:
            self.max_rocof = max(self.max_rocof, rocof)
        self.nadir = min(self.nadir, self.f)
        self.peak = max(self.peak, self.f)
        if now > t_event + 8.0:
            self.nadir_late = min(self.nadir_late, self.f)
            self.peak_late = max(self.peak_late, self.f)

        self.low_timer = self.low_timer + dt if self.f < s.uf_slow else 0.0
        if self.f < s.uf_fast or self.low_timer > s.uf_slow_s or self.f > s.of_trip:
            self.collapsed = now
            msg = (
                "Over-frequency trip: bus lost"
                if self.f > s.of_trip
                else "Under-frequency trip: bus lost, AI load dropped"
            )
            self.log.append((now, msg))

        self.miner_kwh_lost += (s.miner_full_kw - self.miners_act) * dt / 3600.0

    def step(
        self,
        dt: float,
        *,
        prio_kw: float,
        avail_kw: list[float],
        t: Optional[float] = None,
        t_event: float = 0.0,
    ) -> None:
        """Run fast 81U relay check followed by one physics step."""
        now = self.t if t is None else t
        self.t = now
        if self.collapsed is None:
            self.step_relay(dt, t=now)
        self.step_physics(dt, prio_kw=prio_kw, avail_kw=avail_kw, t=now, t_event=t_event)

    def sample_row(self, t: float, demand_prio: float) -> PlantRow:
        """Snapshot the current bus state as a PlantRow."""
        alive = self.collapsed is None
        return PlantRow(
            t=round(t, 3),
            f=self.f if alive else 0.0,
            gen=self.total_gen_kw if alive else 0.0,
            bess=self.Pb if alive else 0.0,
            miners=self.miners_act if alive else 0.0,
            prio=demand_prio if alive else 0.0,
            demand_prio=demand_prio,
        )


def event_gpu_kw(event: str, t: float, t_event: float, site: SiteParams) -> float:
    """Return GPU tier demand (kW) at time ``t`` for a standard event."""
    if event != "gpu":
        return site.gpu_kw
    if t < t_event:
        return 0.3 * site.gpu_kw
    return site.gpu_kw if int(math.floor((t - t_event) / 2.0)) % 2 == 0 else 0.3 * site.gpu_kw


def event_avail_kw(event: str, t: float, t_event: float, site: SiteParams) -> list[float]:
    """Return per-genset available kW at time ``t`` for a standard event."""
    if event != "gas":
        return [site.rated_kw] * site.gensets
    lo = 0.6 * site.rated_kw  # 1.8 MW site total on 2 x 1.5 MW reference site
    if t < t_event:
        avail = site.rated_kw
    elif t < 70.0:
        avail = site.rated_kw - (site.rated_kw - lo) * (t - 10.0) / 60.0
    elif t < 250.0:
        avail = lo
    elif t < 310.0:
        avail = lo + (site.rated_kw - lo) * (t - 250.0) / 60.0
    else:
        avail = site.rated_kw
    return [avail] * site.gensets


def simulate(
    *,
    event: str = "trip",
    arch: str = "today",
    bess_kw: float = 0.0,
    latency: float = 3.0,
    site: SiteParams = SITE,
    gpu_fn: Optional[Callable[[float], float]] = None,
    avail_fn: Optional[Callable[[float], list[float]]] = None,
    dt_override: Optional[float] = None,
    dur_override: Optional[float] = None,
    sample_dt: float = 0.05,
) -> SimResult:
    """Run a disturbance simulation matching ``model.mjs`` verbatim.

    Parameters
    ----------
    event:
        One of ``"trip"``, ``"gpu"``, ``"gas"``.
    arch:
        One of ``"today"``, ``"fast"``, ``"twospeed"``.
    bess_kw:
        Grid-forming BESS power rating in kW (0 = no battery).
    latency:
        Supervisory miner curtailment command-to-release latency (s).
    site:
        Physical site parameters (`SiteParams`, defaults to synthetic reference).
    gpu_fn, avail_fn:
        Optional custom profiles for GPU demand (kW) and per-genset available kW.
    dt_override, dur_override:
        Optional integration timestep / duration overrides.
    sample_dt:
        Trace sampling interval (s, default 0.05 s = 20 Hz to match model.mjs).
    """
    if event not in EVENTS:
        raise ValueError(f"Unknown event {event!r}; choose from {sorted(EVENTS)}")
    if arch not in ARCH:
        raise ValueError(f"Unknown arch {arch!r}; choose from {sorted(ARCH)}")

    ev = EVENTS[event]
    a_cfg = ARCH[arch]
    dt = ev.dt if dt_override is None else float(dt_override)
    dur = ev.dur if dur_override is None else float(dur_override)
    t_event = ev.t0
    f0 = site.f0
    miner_full = site.miner_full_kw

    get_gpu = (
        gpu_fn if gpu_fn is not None else (lambda t: event_gpu_kw(event, t, t_event, site))
    )
    get_avail = (
        avail_fn
        if avail_fn is not None
        else (lambda t: event_avail_kw(event, t, t_event, site))
    )

    plant = IslandPlant(
        site,
        bess_kw=bess_kw,
        relay_enabled=a_cfg.relay,
        initial_gpu_kw=get_gpu(0.0),
    )

    healthy = 0.0
    next_tick = t_event + a_cfg.loop / 2.0
    rows: list[PlantRow] = []
    sample_every = max(1, _js_round(sample_dt / dt))
    steps = _js_round(dur / dt)

    for k in range(steps + 1):
        t = k * dt
        plant.t = t
        if event == "trip" and t >= t_event and site.gensets > 1 and plant.online[1]:
            plant.trip_genset(1, t=t)
        prio = get_gpu(t) + site.aux_kw
        avail = get_avail(t)

        if plant.collapsed is None:
            # Fast layer: 81U relay on miner feeder.
            plant.step_relay(dt, t=t)

            # Slow layer: built-in supervisory loop matching model.mjs.
            if t >= next_tick:
                changed = False
                online_cap = sum(avail[i] for i in range(site.gensets) if plant.online[i])
                if a_cfg.policy == "today":
                    if plant.f < f0 - 2.5:
                        plant.command_miners(0.0, delay_s=latency, t=t)
                        changed = True
                        plant.log.append((t, "Mithra: under-frequency trip, all miners off"))
                    elif plant.f < f0 - 1.0 and plant.miners_cmd > 0.0:
                        plant.command_miners(
                            max(0.0, plant.miners_cmd - site.miner_kw),
                            delay_s=latency,
                            t=t,
                        )
                        changed = True
                else:
                    target = max(
                        0.0, min(miner_full, 0.85 * online_cap - site.priority_full_kw)
                    )
                    if plant.relay_open:
                        healthy = healthy + a_cfg.loop if abs(plant.f - f0) < 0.3 else 0.0
                        if healthy >= 5.0:
                            plant.reclose_miner_feeder(t=t)
                    elif plant.miners_cmd > target + site.miner_kw:
                        snapped = math.floor(target / site.miner_kw) * site.miner_kw
                        plant.command_miners(snapped, delay_s=latency, t=t)
                        changed = True
                    elif (
                        plant.miners_cmd < target - site.miner_kw
                        and abs(plant.f - f0) < 0.3
                    ):
                        plant.command_miners(
                            min(target, plant.miners_cmd + 50.0),
                            delay_s=latency,
                            t=t,
                        )
                        changed = True
                stagger = 2.0 if (changed and a_cfg.policy == "today") else 0.0
                next_tick = t + a_cfg.loop + stagger

        plant.step_physics(dt, prio_kw=prio, avail_kw=avail, t=t, t_event=t_event)

        if k % sample_every == 0:
            rows.append(plant.sample_row(t, prio))

    return SimResult(
        t_event=t_event,
        event=event,
        arch=arch,
        bess_kw=bess_kw,
        latency=latency,
        collapsed=plant.collapsed,
        survived=plant.survived,
        nadir=plant.nadir if plant.survived else min(plant.nadir, site.uf_fast),
        peak=plant.peak,
        max_rocof=plant.max_rocof,
        bess_kwh_out=plant.bess_kwh_out,
        bess_soc_end=max(0.0, plant.soc),
        nadir_late=plant.nadir_late,
        peak_late=plant.peak_late,
        miner_kwh_lost_vs_full=plant.miner_kwh_lost,
        prio_unserved_kwh=plant.prio_unserved_kwh,
        rows=rows,
        log=plant.log,
    )
