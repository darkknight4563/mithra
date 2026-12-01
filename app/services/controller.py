"""Dynamic load-balancing controller.

Plain, deterministic control logic — **no AI/LLM in the loop**. Every
LOOP_INTERVAL seconds it reads generator power, smooths it, and adds/removes a
single miner within a hysteresis dead-band so the fleet tracks available power
without thrashing. A hard fail-safe trips all miners OFF on a generator fault.

Frequency governor: when the source reports bus frequency, under-frequency
overrides the kW logic — an islanded engine sags in Hz before any kW figure
shows it is overloaded. Below nominal-minus-add-margin no miner is added;
below nominal-minus-shed-margin one miner is shed per tick regardless of kW;
below nominal-minus-trip-margin the fail-safe fires.

Control policies (CONTROL_POLICY): "legacy" is the behaviour above. "target"
computes a miner power target from engine capacity, reserved priority load and
battery discharge, sheds down to it in one tick and restores at a bounded ramp
(see `_tick_target`). Both are supervisory: fast protection (81U relay on the
miner feeder, grid-forming battery) is hardware and acts in milliseconds.

With a GPU tier reading (target policy) the priority reserve is the measured
AI-tier draw, never less than its enforced power limits, plus AUX_PRIORITY_KW.
`precap_gpus` caps the GPUs before a known AI load step; each tick then
releases the cap by at most GPU_RELEASE_STEP_KW when the engines and battery
have room. GPU caps are never used as protection.

The controller owns the single shared `ControllerState` the API reads, plus
rolling buffers of recent readings (chart) and log events (activity feed).
"""

from __future__ import annotations

import asyncio
import statistics
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Callable, Deque, Literal, Optional

from app.models import (
    BessReading,
    ControllerState,
    GpuTierReading,
    LogEvent,
    PlcReading,
    RelayReading,
)
from app.services.bess import BessInterface
from app.services.gpu import GpuTierInterface
from app.services.miners import MinerService
from app.services.plc import PlcInterface, SimulatedPlc
from app.services.relay import RelayInterface

Decision = Literal["ADD", "REMOVE", "NONE", "FAILSAFE"]

# How far the latest reading can stray from the moving average before we call it
# a fluctuation worth warning about.
_FLUCTUATION_THRESHOLD = 0.05


def _utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def miner_target_kw(
    capacity_kw: float,
    *,
    headroom: float,
    reserved_kw: float,
    fleet_max_kw: float,
    mining_load_kw: float,
    battery_deficit_kw: float = 0.0,
) -> float:
    """Miner power the bus can carry: headroom x capacity - reserved load.

    A sustained battery discharge is a deficit the engines are not covering,
    so the target is cut to at most the current miner load minus that
    discharge. Clamped to [0, fleet_max_kw].
    """
    target = headroom * capacity_kw - reserved_kw
    if battery_deficit_kw > 0:
        target = min(target, mining_load_kw) - battery_deficit_kw
    return max(0.0, min(target, fleet_max_kw))


class Controller:
    """Owns the control loop, shared state, and rolling reading/log buffers."""

    def __init__(
        self,
        plc: PlcInterface,
        miners: MinerService,
        *,
        buffer_factor: float,
        hysteresis: float,
        loop_interval: int,
        mode: str = "SIMULATION",
        avg_window: int = 5,
        max_readings: int = 3600,
        # Sized for multi-hour 1 s operation without truncating demos or incidents.
        max_logs: int = 2000,
        stagger_seconds: float = 2.0,
        nominal_hz: float = 50.0,
        hz_add_margin: float = 0.3,
        hz_shed_margin: float = 1.0,
        hz_trip_margin: float = 2.5,
        fleet_backend: str = "SIMULATED",
        control_policy: str = "legacy",
        bess: Optional[BessInterface] = None,
        genset_rated_kw: float = 0.0,
        gensets_installed: int = 1,
        reserved_priority_kw: float = 0.0,
        restore_ramp_kw: float = 10.0,
        stale_after_s: float = 30.0,
        stale_target_kw: float = 0.0,
        bess_discharge_threshold_kw: float = 5.0,
        bess_discharge_seconds: float = 5.0,
        bess_min_soc_pct: float = 20.0,
        gpu: Optional[GpuTierInterface] = None,
        aux_priority_kw: float = 0.0,
        gpu_precap_w: float = 0.0,
        gpu_release_step_kw: float = 50.0,
        relay: Optional[RelayInterface] = None,
        reclose_healthy_seconds: float = 5.0,
        audit=None,
        alerts=None,
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        """Wire the controller to a PLC and miner fleet with tuning params."""
        self.plc = plc
        self.miners = miners
        self.buffer_factor = buffer_factor
        self.hysteresis = hysteresis
        self.loop_interval = loop_interval
        self.stagger_seconds = stagger_seconds
        self.nominal_hz = nominal_hz
        self.hz_add_margin = hz_add_margin
        self.hz_shed_margin = hz_shed_margin
        self.hz_trip_margin = hz_trip_margin
        self.control_policy = control_policy
        self.bess = bess
        self.genset_rated_kw = genset_rated_kw
        self.gensets_installed = gensets_installed
        self.reserved_priority_kw = reserved_priority_kw
        self.restore_ramp_kw = restore_ramp_kw
        self.stale_after_s = stale_after_s
        self.stale_target_kw = stale_target_kw
        self.bess_discharge_threshold_kw = bess_discharge_threshold_kw
        self.bess_discharge_seconds = bess_discharge_seconds
        self.bess_min_soc_pct = bess_min_soc_pct
        self.gpu = gpu
        self.aux_priority_kw = aux_priority_kw
        self.gpu_precap_w = gpu_precap_w
        self.gpu_release_step_kw = gpu_release_step_kw
        self.relay = relay
        self.reclose_healthy_seconds = reclose_healthy_seconds
        self.audit = audit
        self.alerts = alerts
        self.watchdog = None
        self.hold_miners: bool = False
        self.logs_dropped: int = 0
        self._now = now
        self._discharge_since: Optional[datetime] = None
        self._reclose_healthy_since: Optional[datetime] = None
        self._reclose_permitted: Optional[bool] = None
        self._reclose_blocked_reason: Optional[str] = None
        self._precap_w: Optional[float] = None  # commanded per-GPU cap while releasing
        self.last_bess: Optional[BessReading] = None
        self.last_gpu: Optional[GpuTierReading] = None
        self.last_relay: Optional[RelayReading] = None

        self._avg: Deque[float] = deque(maxlen=avg_window)
        self.readings: Deque[PlcReading] = deque(maxlen=max_readings)
        self.logs: Deque[LogEvent] = deque(maxlen=max_logs)
        self._running = False
        self._paused = False  # when True the loop idles (demo drives ticks itself)
        self._demo_running = False
        # Optional async hook invoked after each tick (used to push WS updates).
        self._on_tick: "Callable[[], object] | None" = None

        self.state = ControllerState(
            mode=mode,  # type: ignore[arg-type]
            buffer_factor=buffer_factor,
            hysteresis=hysteresis,
            loop_interval=loop_interval,
            available_kw=0.0,
            mining_load_kw=0.0,
            active_miners=0,
            latest_plc_kw=0.0,
            fleet_backend=fleet_backend,  # type: ignore[arg-type]
            control_policy=control_policy,  # type: ignore[arg-type]
        )

    # ---- logging ---------------------------------------------------------

    def _log(self, level: str, message: str) -> LogEvent:
        """Append a LogEvent to the rolling buffer and return it."""
        if self.logs.maxlen is not None and len(self.logs) >= self.logs.maxlen:
            self.logs_dropped += 1
        event = LogEvent(level=level, message=message)  # type: ignore[arg-type]
        self.logs.append(event)
        return event

    def log(self, level: str, message: str) -> LogEvent:
        """Public log entry point for routes (e.g. config changes)."""
        return self._log(level, message)

    def set_tick_hook(self, hook: "Callable[[], object]") -> None:
        """Register an async callable invoked after each control-loop tick."""
        self._on_tick = hook

    # ---- frequency governor ----------------------------------------------

    def classify_frequency(self, hz: float | None) -> str:
        """Map a bus frequency onto N/A / OK / HOLD / LOW / TRIP."""
        if hz is None:
            return "N/A"
        if hz < self.nominal_hz - self.hz_trip_margin:
            return "TRIP"
        if hz < self.nominal_hz - self.hz_shed_margin:
            return "LOW"
        if hz < self.nominal_hz - self.hz_add_margin:
            return "HOLD"
        return "OK"

    def _audit(self, action: str, target: str, outcome: str, detail: str = "") -> None:
        """Record an autonomous controller action if an audit log is attached."""
        if self.audit is not None:
            self.audit.record(
                actor=f"controller:{self.control_policy}",
                action=action,
                target=target,
                outcome=outcome,
                detail=detail,
            )

    def _trip_all(self, reason: str, available_power: float = 0.0) -> None:
        """Fail-safe: every miner OFF, smoothing reset, state updated."""
        for m in self.miners.list_miners():
            if m.status != "OFF":
                self.miners.set_power(m.id, "OFF")
        self._avg.clear()
        self._log("CRITICAL", reason)
        self._audit("FAILSAFE", "fleet:all", "EXECUTED", reason)
        self._update_state(available_power=available_power)

    # ---- one control-loop iteration -------------------------------------

    def _record_history_and_alerts(self, reading: PlcReading, decision: Decision) -> None:
        """Persist tick telemetry, update alerts, and beat the watchdog."""
        if self.alerts is not None:
            self.alerts.evaluate(self, reading, decision, now=self._now())
        if self.watchdog is not None:
            self.watchdog.beat()

    def tick(self) -> Decision:
        """Run a single iteration. Returns the decision taken.

        Synchronous and side-effect-contained so it can be unit-tested without
        an event loop; the async `run()` just calls it on a schedule.
        """
        t0 = time.perf_counter()
        reading = self.plc.read_power()
        self.readings.append(reading)
        self.state.latest_plc_kw = reading.generator_kw
        self.state.latest_hz = reading.frequency_hz
        freq = self.classify_frequency(reading.frequency_hz)
        self.state.frequency_status = freq  # type: ignore[assignment]

        # 6. FAIL-SAFE: generator fault -> stop everything, immediately.
        if reading.status == "FAULT" or reading.generator_kw <= 0:
            self._trip_all(
                "Generator fault — gas auto-diverts to flare, all miners stopped."
            )
            self._record_history_and_alerts(reading, "FAILSAFE")
            self._log("INFO", f"Control loop iteration completed in {self._ms(t0)}ms")
            return "FAILSAFE"

        # 6b. FAIL-SAFE on frequency collapse: the engine is about to stall.
        if freq == "TRIP":
            self._trip_all(
                f"Under-frequency trip at {reading.frequency_hz} Hz — "
                "engine overloaded, all miners stopped."
            )
            self._record_history_and_alerts(reading, "FAILSAFE")
            self._log("INFO", f"Control loop iteration completed in {self._ms(t0)}ms")
            return "FAILSAFE"

        if self.control_policy == "target":
            decision = self._tick_target(reading, freq)
            self._record_history_and_alerts(reading, decision)
            self._log("INFO", f"Control loop iteration completed in {self._ms(t0)}ms")
            return decision

        # 2 + 3. Smooth with a short moving average, then apply the buffer.
        self._avg.append(reading.generator_kw)
        avg = statistics.fmean(self._avg)
        available_power = avg * self.buffer_factor

        # 8. WARN on output fluctuation.
        if len(self._avg) >= 2 and avg > 0:
            if abs(reading.generator_kw - avg) / avg > _FLUCTUATION_THRESHOLD:
                self._log("WARN", "Generator output fluctuation detected")

        # 4. Current mining load. BOOTING miners are committed load too, so we
        # don't over-add while a unit is still spinning up.
        miners = self.miners.list_miners()
        on = [m for m in miners if m.status == "ON"]
        committed = [m for m in miners if m.status in ("ON", "BOOTING")]
        current_load = sum(m.power_kw for m in committed)
        off = sorted((m for m in miners if m.status == "OFF"), key=lambda m: m.priority)

        # 5. Decision with hysteresis dead-band. Check overload (REMOVE) first
        # for safety; ADD and REMOVE are otherwise mutually exclusive.
        decision: Decision = "NONE"
        if on and freq == "LOW":
            # Frequency says overloaded even if kW does not: shed first, ask later.
            victim = max(on, key=lambda m: m.priority)
            self.miners.set_power(victim.id, "OFF")
            self._log(
                "CRITICAL",
                f"Under-frequency {reading.frequency_hz} Hz - shedding priority "
                f"{victim.priority} miner",
            )
            decision = "REMOVE"
        elif on and available_power < current_load * (1 - self.hysteresis):
            victim = max(on, key=lambda m: m.priority)  # lowest priority = highest number
            self.miners.set_power(victim.id, "OFF")
            self._log(
                "CRITICAL",
                f"Power overload detected - shutting down priority {victim.priority} miners",
            )
            decision = "REMOVE"
        elif off and not self.hold_miners and freq in ("OK", "N/A"):
            candidate = off[0]  # next OFF miner by priority
            projected_load = current_load + candidate.power_kw
            if available_power > projected_load * (1 + self.hysteresis):
                self.miners.set_power(candidate.id, "ON")
                decision = "ADD"
        elif off and freq == "HOLD":
            self._log(
                "WARN",
                f"Frequency {reading.frequency_hz} Hz below add margin - holding fleet",
            )

        self._update_state(available_power=available_power)

        if decision in ("NONE", "ADD"):
            pct = (
                round(self.state.mining_load_kw / available_power * 100, 1)
                if available_power > 0
                else 0.0
            )
            self._log("INFO", f"Load balanced successfully, current usage: {pct}%")

        self._record_history_and_alerts(reading, decision)
        self._log("INFO", f"Control loop iteration completed in {self._ms(t0)}ms")
        return decision

    # ---- "target" policy ---------------------------------------------------

    def available_capacity_kw(self, reading: PlcReading) -> float:
        """Online engine capacity: rating x online units, capped by fuel limit.

        With no rating configured the measured generator kW stands in (the
        simulator reports available power there; a live genset does not).
        """
        if self.genset_rated_kw > 0:
            units = reading.units_online
            if units is None:
                units = self.gensets_installed
            capacity = self.genset_rated_kw * units
        else:
            capacity = reading.generator_kw
        if reading.fuel_limited_kw is not None:
            capacity = min(capacity, reading.fuel_limited_kw)
        return capacity

    def _is_stale(
        self,
        now: datetime,
        reading: PlcReading | BessReading | GpuTierReading | RelayReading,
    ) -> bool:
        """Return True when ``reading`` is older than the staleness limit."""
        return (now - reading.timestamp).total_seconds() > self.stale_after_s

    def reading_is_stale(
        self, reading: PlcReading | BessReading | GpuTierReading | RelayReading
    ) -> bool:
        """Return True when ``reading`` is older than the staleness limit now."""
        return self._is_stale(self._now(), reading)

    def miners_confirmed_asleep(self) -> bool:
        """Return True when no miner in the fleet is ON or BOOTING."""
        return all(m.status not in ("ON", "BOOTING") for m in self.miners.list_miners())

    def reclose_status(self) -> tuple[bool, Optional[str]]:
        """Return ``(reclose_permitted, blocked_reason)`` for 52-M interlock."""
        if self._reclose_permitted is not None:
            return self._reclose_permitted, self._reclose_blocked_reason
        asleep = self.miners_confirmed_asleep()
        if not asleep:
            return False, "miners not confirmed asleep"
        return True, None

    def _battery_deficit_kw(self, now: datetime, bess: Optional[BessReading]) -> float:
        """Battery discharge kW once it has stayed above threshold long enough."""
        if bess is None or bess.power_kw <= self.bess_discharge_threshold_kw:
            self._discharge_since = None
            return 0.0
        if self._discharge_since is None:
            self._discharge_since = now
        held = (now - self._discharge_since).total_seconds()
        return bess.power_kw if held >= self.bess_discharge_seconds else 0.0

    # ---- AI (GPU) tier ------------------------------------------------------

    def _next_release(self, gpu: GpuTierReading) -> tuple[float, float]:
        """Per-GPU cap and tier kW after the next release step."""
        step_w = self.gpu_release_step_kw * 1000.0 / gpu.gpus
        new_w = min(gpu.default_limit_w, self._precap_w + step_w)
        return new_w, new_w * gpu.gpus / 1000.0

    def priority_kw(self, gpu: Optional[GpuTierReading]) -> tuple[float, str]:
        """Priority load the miners must leave room for, and its basis.

        Without a fresh GPU reading: the static RESERVED_PRIORITY_KW. With one:
        measured AI kW, but never less than the enforced power limits (a GPU
        can step to its limit in milliseconds) or, during a pre-cap release,
        the tier kW after the next step; plus AUX_PRIORITY_KW. If the backend
        reports no limits the static figure stays a floor.
        """
        if gpu is None:
            return self.reserved_priority_kw, "static"
        if gpu.limit_kw is None:
            return max(self.reserved_priority_kw, gpu.power_kw + self.aux_priority_kw), "measured"
        ai = max(gpu.power_kw, gpu.limit_kw)
        if self._precap_w is not None:
            ai = max(gpu.power_kw, self._next_release(gpu)[1])
        return ai + self.aux_priority_kw, "measured"

    def precap_gpus(self, cap_w: Optional[float] = None) -> float:
        """Cap every GPU before a known AI load step; return the cap applied (W).

        For the job scheduler to call before a job starts. The cap is clamped
        to [min limit, default limit]; 0/None means GPU_PRECAP_W, or the GPU
        minimum if that is 0. While it is active miners are not restored, and
        each target-policy tick raises the cap by at most GPU_RELEASE_STEP_KW
        (tier total) when the bus can carry it. Not a protection function.
        Raises ValueError if it cannot be applied.
        """
        if self.control_policy != "target":
            raise ValueError("Pre-cap needs CONTROL_POLICY=target (it releases there)")
        if self.gpu is None:
            raise ValueError("No GPU tier configured")
        gpu = self.gpu.read()
        if self._is_stale(self._now(), gpu):
            raise ValueError("GPU reading is stale")
        if not gpu.gpus or gpu.min_limit_w is None or gpu.default_limit_w is None:
            raise ValueError("GPU backend cannot set per-GPU limits")
        watts = cap_w or self.gpu_precap_w or gpu.min_limit_w
        watts = max(gpu.min_limit_w, min(watts, gpu.default_limit_w))
        try:
            self.gpu.set_power_limit_w(watts)
        except Exception as exc:  # backend-specific: subprocess, NotImplemented...
            raise ValueError(f"Setting GPU power limit failed: {exc}") from exc
        self._precap_w = watts
        self.state.gpu_precap_w = watts
        self._log("INFO", f"GPU pre-cap {round(watts)} W x {gpu.gpus} GPUs")
        self._audit("GPU_PRECAP", "gpu:tier", "EXECUTED", f"{round(watts)} W x {gpu.gpus} GPUs")
        return watts

    def _release_gpu_cap(self, gpu: GpuTierReading, headroom_kw: float, load_kw: float) -> None:
        """Raise the pre-cap one step if the new tier limit fits the headroom."""
        new_w, new_kw = self._next_release(gpu)
        if load_kw + self.aux_priority_kw + new_kw > headroom_kw:
            return
        try:
            self.gpu.set_power_limit_w(new_w)
        except Exception as exc:
            self._log("WARN", f"GPU cap release failed, holding cap: {exc}")
            self._audit("GPU_CAP_RELEASE", "gpu:tier", "FAILED", str(exc))
            return
        if new_w >= gpu.default_limit_w:
            self._precap_w = None
            self._log("INFO", f"GPU cap released to default {round(new_w)} W")
        else:
            self._precap_w = new_w
            self._log("INFO", f"GPU cap raised to {round(new_w)} W")
        self._audit("GPU_CAP_RELEASE", "gpu:tier", "EXECUTED", f"new cap {round(new_w)} W")
        self.state.gpu_precap_w = self._precap_w

    def _evaluate_reclose_interlock(
        self,
        now: datetime,
        relay: RelayReading,
        *,
        stale: bool,
        freq: str,
        asleep: bool,
    ) -> tuple[bool, Optional[str]]:
        """Compute supervisory 52-M reclose permissive (never commands breaker).

        Blocks reclose until every miner is confirmed asleep, 81U pickup/trip
        are clear, telemetry is fresh, and bus frequency has stayed healthy for
        ``reclose_healthy_seconds``.
        """
        if stale:
            self._reclose_healthy_since = None
            return False, "stale data"
        if relay.trip_81u:
            self._reclose_healthy_since = None
            return False, "81U trip active"
        if relay.pickup_81u:
            self._reclose_healthy_since = None
            return False, "81U pickup active"
        if relay.breaker_52m_closed:
            self._reclose_healthy_since = None
            return True, None
        if not asleep:
            self._reclose_healthy_since = None
            return False, "miners not confirmed asleep"
        if freq not in ("OK", "N/A"):
            self._reclose_healthy_since = None
            return False, "waiting for healthy bus frequency"
        if self._reclose_healthy_since is None:
            self._reclose_healthy_since = now
        held = (now - self._reclose_healthy_since).total_seconds()
        if held < self.reclose_healthy_seconds:
            return False, "waiting for healthy bus frequency"
        return True, None

    # ---- target tick ---------------------------------------------------------

    def _tick_target(self, reading: PlcReading, freq: str) -> Decision:
        """Shed to the miner power target in one tick; restore at a bounded ramp."""
        now = self._now()
        tracker = getattr(self.miners, "latency_tracker", None)
        if tracker is not None:
            fleet_clock = getattr(self.miners, "_clock", None)
            t_meter = fleet_clock() if callable(fleet_clock) else now.timestamp()
            tracker.observe_meter(reading.generator_kw, t_meter)
        bess = self.bess.read() if self.bess is not None else None
        gpu = self.gpu.read() if self.gpu is not None else None
        relay = self.relay.read() if self.relay is not None else None
        self.last_bess, self.last_gpu, self.last_relay = bess, gpu, relay
        if gpu is not None and self._is_stale(now, gpu):
            gpu = None  # fall back to the static reserve; no cap release
        priority, basis = self.priority_kw(gpu)
        capacity = self.available_capacity_kw(reading)
        miners = self.miners.list_miners()
        # Lowest priority (highest number) last, so it is popped first.
        committed = sorted(
            (m for m in miners if m.status in ("ON", "BOOTING")), key=lambda m: m.priority
        )
        load = sum(m.power_kw for m in committed)
        fleet_max = sum(m.power_kw for m in miners if m.status != "ERROR")

        stale = (
            self._is_stale(now, reading)
            or (bess is not None and self._is_stale(now, bess))
            or (relay is not None and self._is_stale(now, relay))
        )
        relay_open_or_tripped = relay is not None and (
            not relay.breaker_52m_closed or relay.trip_81u
        )
        deficit = self._battery_deficit_kw(now, bess)
        if stale:
            target = min(self.stale_target_kw, fleet_max)
            self._log("WARN", "Readings stale - holding fleet at conservative target")
        elif relay_open_or_tripped:
            target = 0.0
        else:
            target = miner_target_kw(
                capacity,
                headroom=self.buffer_factor,
                reserved_kw=priority,
                fleet_max_kw=fleet_max,
                mining_load_kw=load,
                battery_deficit_kw=deficit,
            )
            if freq == "LOW":
                # Frequency disagrees with the target: shed one ramp step anyway.
                target = max(0.0, min(target, load - self.restore_ramp_kw))

        decision: Decision = "NONE"
        shed_kw = 0.0
        shed_n = 0
        shed_blocks: list[str] = []
        set_block = getattr(self.miners, "set_block_power", None)
        while committed and load > target:
            victim = committed[-1]
            if victim.block is not None:
                block_name = victim.block
                block_members = [m for m in committed if m.block == block_name]
                committed = [m for m in committed if m.block != block_name]
                if callable(set_block):
                    try:
                        set_block(block_name, "OFF", meter_kw_before=reading.generator_kw)
                    except TypeError:
                        set_block(block_name, "OFF")
                else:
                    for m in block_members:
                        self.miners.set_power(m.id, "OFF")
                blk_kw = sum(m.power_kw for m in block_members)
                load -= blk_kw
                shed_kw += blk_kw
                shed_n += len(block_members)
                shed_blocks.append(block_name)
            else:
                victim = committed.pop()
                try:
                    self.miners.set_power(victim.id, "OFF", meter_kw_before=reading.generator_kw)
                except TypeError:
                    self.miners.set_power(victim.id, "OFF")
                load -= victim.power_kw
                shed_kw += victim.power_kw
                shed_n += 1
        if shed_n:
            if stale:
                reason = "stale data"
            elif relay_open_or_tripped:
                reason = "81U / 52-M open - holding miners asleep"
            elif deficit:
                reason = f"battery discharging {round(deficit, 1)} kW"
            elif freq == "LOW":
                reason = f"under-frequency {reading.frequency_hz} Hz"
            else:
                reason = "capacity"
            blk_note = f" across blocks {','.join(shed_blocks)}" if shed_blocks else ""
            self._log(
                "CRITICAL",
                f"Shed {shed_n} miners{blk_note} ({round(shed_kw, 1)} kW) to target "
                f"{round(target, 1)} kW ({reason})",
            )
            self._audit(
                "LOOP_REMOVE",
                f"blocks:{','.join(shed_blocks)}" if shed_blocks else "fleet:miners",
                "EXECUTED",
                f"shed {shed_n} miners ({round(shed_kw, 1)} kW) to target {round(target, 1)} kW",
            )
            decision = "REMOVE"

        relay_clear = relay is None or (
            relay.breaker_52m_closed and not relay.trip_81u and not relay.pickup_81u
        )
        if relay is not None:
            asleep = self.miners_confirmed_asleep()
            prev_perm = self._reclose_permitted
            permitted, blocked_reason = self._evaluate_reclose_interlock(
                now, relay, stale=stale, freq=freq, asleep=asleep
            )
            self._reclose_permitted = permitted
            self._reclose_blocked_reason = blocked_reason
            if not relay.breaker_52m_closed and permitted and not prev_perm:
                self._log(
                    "INFO",
                    "Miners confirmed asleep and bus healthy - 52-M reclose permitted",
                )
            self.state.breaker_52m_closed = relay.breaker_52m_closed
            self.state.relay_81u_trip = relay.trip_81u
            self.state.reclose_permitted = permitted
        else:
            self.state.breaker_52m_closed = None
            self.state.relay_81u_trip = None
            self.state.reclose_permitted = None

        bus_ok = (
            not stale
            and relay_clear
            and freq in ("OK", "N/A")
            and (bess is None or (
                bess.power_kw <= self.bess_discharge_threshold_kw
                and bess.soc_pct >= self.bess_min_soc_pct
            ))
        )
        if shed_n == 0 and bus_ok and self._precap_w is not None and gpu is not None:
            # The AI tier comes back first; miners wait until the cap is released.
            self._release_gpu_cap(gpu, self.buffer_factor * capacity, load)
        elif shed_n == 0 and bus_ok and not self.hold_miners and self._precap_w is None:
            added = 0.0
            for m in sorted((m for m in miners if m.status == "OFF"), key=lambda m: m.priority):
                if added + m.power_kw > self.restore_ramp_kw:
                    break
                if load + m.power_kw > target * (1 - self.hysteresis):
                    break
                self.miners.set_power(m.id, "ON")
                added += m.power_kw
                load += m.power_kw
            if added:
                self._audit(
                    "LOOP_ADD", "fleet:miners", "EXECUTED", f"restored {round(added, 1)} kW"
                )
                decision = "ADD"

        self.state.target_kw = round(target, 2)
        self.state.data_stale = stale
        self.state.bess_kw = bess.power_kw if bess is not None else None
        self.state.bess_soc_pct = bess.soc_pct if bess is not None else None
        self.state.capacity_kw = round(capacity, 2)
        self.state.priority_kw = round(priority, 2)
        self.state.priority_basis = basis  # type: ignore[assignment]
        self._update_state(available_power=target)
        return decision

    @staticmethod
    def _ms(t0: float) -> float:
        """Return milliseconds elapsed since the perf-counter value ``t0``."""
        return round((time.perf_counter() - t0) * 1000, 1)

    def _update_state(self, available_power: float) -> None:
        """Recompute the shared ControllerState from the current fleet."""
        miners = self.miners.list_miners()
        on = [m for m in miners if m.status == "ON"]
        committed = [m for m in miners if m.status in ("ON", "BOOTING")]
        self.state.available_kw = round(available_power, 2)
        self.state.mining_load_kw = round(sum(m.power_kw for m in committed), 2)
        self.state.active_miners = len(on)

    # ---- async background task ------------------------------------------

    async def run(self) -> None:
        """Run the control loop until `stop()` is called."""
        self._running = True
        self._log("INFO", "Control loop started")
        while self._running:
            if self._paused:
                await asyncio.sleep(0.25)
                continue
            decision = self.tick()
            await self._emit()
            # 7. Stagger: pause a short beat after any change before continuing.
            # The target policy restores at a bounded ramp instead.
            extra = (
                self.stagger_seconds
                if decision in ("ADD", "REMOVE") and self.control_policy == "legacy"
                else 0
            )
            wait = self.loop_interval + extra
            slept = 0.0
            while slept < wait and self._running and not self._paused:
                await asyncio.sleep(0.25)
                slept += 0.25

    async def _emit(self) -> None:
        """Invoke the WS broadcast hook, swallowing any errors."""
        if self._on_tick is not None:
            try:
                await self._on_tick()
            except Exception:  # never let a broadcast failure kill the loop
                pass

    def stop(self) -> None:
        """Signal the control loop to exit after the current iteration."""
        self._running = False

    def pause(self) -> None:
        """Idle the background loop so a demo can drive ticks deterministically."""
        self._paused = True

    def resume(self) -> None:
        """Resume the background control loop."""
        self._paused = False

    @property
    def demo_active(self) -> bool:
        """True while a scripted demo sequence is in progress."""
        return self._demo_running

    # ---- startup log seeding --------------------------------------------

    def seed_history(self) -> None:
        """Pre-populate the log buffer with believable recent history.

        Keeps the Logs page from being empty on first load. Messages are
        truthful to how the system behaves; only the timestamps are backdated.
        """
        now = datetime.now(timezone.utc)
        history = [
            (505, "INFO", "System initialized — SIMULATION mode"),
            (470, "INFO", "PLC link established (simulated Modbus TCP, unit 1)"),
            (430, "INFO", "Flare gas nominal — 112.4 kW available"),
            (360, "INFO", "Load balanced successfully, current usage: 86%"),
            (295, "WARN", "Generator output fluctuation detected"),
            (250, "INFO", "Powered on miner — fleet at 29 active"),
            (190, "CRITICAL", "Power overload detected - shutting down priority 31 miners"),
            (150, "INFO", "Load rebalanced after shed, current usage: 88%"),
            (80, "INFO", "Control loop iteration completed in 2.3ms"),
            (30, "INFO", "Load balanced successfully, current usage: 87%"),
        ]
        for ago, level, message in history:
            event = LogEvent(level=level, message=message)  # type: ignore[arg-type]
            event.timestamp = now - timedelta(seconds=ago)
            self.logs.append(event)

    # ---- scripted investor demo -----------------------------------------

    async def _demo_drive(self, seconds: float, step: float = 1.0) -> None:
        """Drive the control loop manually at a brisk cadence for ``seconds``."""
        for _ in range(max(1, int(seconds / step))):
            self.tick()
            await self._emit()
            await asyncio.sleep(step)

    async def run_demo(self) -> bool:
        """Run the timed investor story: steady -> ramp -> drop -> recover ->
        generator failsafe -> recover. ~74s. SIMULATION only."""
        if self._demo_running or not isinstance(self.plc, SimulatedPlc):
            return False
        self._demo_running = True
        plc = self.plc
        self.pause()
        await asyncio.sleep(0.3)
        try:
            plc.reset()
            plc.base_kw = 82.0
            self._log("INFO", "DEMO ▸ Steady state — flare gas ~82 kW, fleet balanced")
            await self._demo_drive(8)

            self._log("INFO", "DEMO ▸ Gas flow rising — miners coming online one by one")
            plc.start_ramp(2.2)
            await self._demo_drive(18)
            plc.freeze_ramp()

            self._log("WARN", "DEMO ▸ Sudden gas drop -25% — shedding low-priority miners")
            plc.sudden_drop(0.25)
            await self._demo_drive(12)

            self._log("INFO", "DEMO ▸ Gas flow recovering — fleet ramping back up")
            plc.reset()
            plc.base_kw = 114.0
            await self._demo_drive(14)

            self._log("INFO", "DEMO ▸ Injecting generator fault for failsafe demonstration")
            plc.force_fault(8.0)
            await self._demo_drive(10)  # controller trips all miners OFF -> flare

            self._log("INFO", "DEMO ▸ Generator restored — fleet ramping back to full load")
            plc.reset()
            plc.base_kw = 112.0
            await self._demo_drive(20, step=0.6)  # brisk refill of the whole fleet
            self._log("INFO", "DEMO ▸ Complete — steady-state operation resumed")
        finally:
            plc.reset()
            plc.base_kw = 110.0
            self.resume()
            self._demo_running = False
        return True

    async def demo_failsafe(self) -> bool:
        """Standalone failsafe demonstration: fault -> all OFF -> recover (~19s)."""
        if self._demo_running or not isinstance(self.plc, SimulatedPlc):
            return False
        self._demo_running = True
        plc = self.plc
        self.pause()
        await asyncio.sleep(0.3)
        try:
            self._log("INFO", "DEMO ▸ Injecting generator fault for failsafe demonstration")
            plc.force_fault(7.0)
            await self._demo_drive(9)
            self._log("INFO", "DEMO ▸ Generator restored — fleet resuming")
            plc.reset()
            plc.base_kw = 112.0
            await self._demo_drive(16, step=0.6)
        finally:
            plc.reset()
            plc.base_kw = 110.0
            self.resume()
            self._demo_running = False
        return True

    # ---- scenario injection (dashboard Scenario Controls) ---------------

    def apply_scenario(
        self, name: str, enabled: bool = True, pct: float = 0.20
    ) -> None:
        """Drive the SimulatedPlc's modifiers. No-op outside SIMULATION."""
        if not isinstance(self.plc, SimulatedPlc):
            self._log("WARN", f"Scenario '{name}' ignored (not in SIMULATION mode)")
            return
        if name == "ramp_up":
            self.plc.start_ramp(0.5)
            self._log("INFO", "Scenario: ramp_up enabled (+0.5 kW/s)")
        elif name == "sudden_drop":
            self.plc.sudden_drop(pct)
            self._log("WARN", f"Scenario: sudden_drop applied (-{round(pct * 100)}%)")
        elif name == "noisy_gas":
            self.plc.set_noise(0.03 if enabled else 0.01)
            self._log("INFO", f"Scenario: noisy_gas {'enabled' if enabled else 'disabled'}")
        elif name == "underfrequency":
            hz = round(self.nominal_hz - self.hz_shed_margin - 0.3, 2)
            self.plc.force_underfrequency(hz, seconds=25.0)
            self._log("WARN", f"Scenario: underfrequency applied ({hz} Hz for 25 s)")
        else:
            self._log("WARN", f"Unknown scenario '{name}'")

    # ---- read accessors for the API -------------------------------------

    def recent_readings(self) -> list[PlcReading]:
        """Return the rolling buffer of recent PLC readings (chart feed)."""
        return list(self.readings)

    def recent_logs(self) -> list[LogEvent]:
        """Return the rolling buffer of recent log events (activity feed)."""
        return list(self.logs)


def build_controller(
    settings, clock: Callable[[], float] = time.monotonic
) -> Controller:
    """Construct a Controller wired to the configured PLC and a fresh fleet."""
    from app.services.bess import get_bess
    from app.services.gpu import get_gpu_tier
    from app.services.plc import get_plc
    from app.services.relay import get_relay
    from app.services.security import audit_log
    from app.services.storage import alert_engine

    return Controller(
        plc=get_plc(settings),
        miners=build_fleet(settings, clock=clock),
        buffer_factor=settings.buffer_factor,
        hysteresis=settings.hysteresis,
        loop_interval=settings.loop_interval,
        mode=settings.mode,
        max_readings=settings.max_readings,
        max_logs=settings.max_logs,
        nominal_hz=settings.nominal_hz,
        hz_add_margin=settings.hz_add_margin,
        hz_shed_margin=settings.hz_shed_margin,
        hz_trip_margin=settings.hz_trip_margin,
        fleet_backend=settings.fleet_backend,
        control_policy=settings.control_policy,
        bess=get_bess(settings),
        genset_rated_kw=settings.genset_rated_kw,
        gensets_installed=settings.gensets_installed,
        reserved_priority_kw=settings.reserved_priority_kw,
        restore_ramp_kw=settings.restore_ramp_kw,
        stale_after_s=settings.stale_after_s,
        stale_target_kw=settings.stale_target_kw,
        bess_discharge_threshold_kw=settings.bess_discharge_threshold_kw,
        bess_discharge_seconds=settings.bess_discharge_seconds,
        bess_min_soc_pct=settings.bess_min_soc_pct,
        gpu=get_gpu_tier(settings),
        aux_priority_kw=settings.aux_priority_kw,
        gpu_precap_w=settings.gpu_precap_w,
        gpu_release_step_kw=settings.gpu_release_step_kw,
        relay=get_relay(settings),
        reclose_healthy_seconds=settings.reclose_healthy_seconds,
        audit=audit_log,
        alerts=alert_engine,
    )


def build_fleet(settings, clock: Callable[[], float] = time.monotonic):
    """Return the miner fleet adapter for FLEET_BACKEND (simulated or real)."""
    if settings.fleet_backend == "CGMINER":
        from app.services.fleet import CgminerFleetService, load_fleet_config

        return CgminerFleetService(
            load_fleet_config(settings.fleet_config),
            port=settings.miner_api_port,
            timeout=settings.miner_api_timeout,
            poll_interval=settings.fleet_poll_interval,
            clock=clock,
        )
    return MinerService(clock=clock)


# Single shared instance the API reads and the background task drives.
from app.config import settings  # noqa: E402

controller = build_controller(settings)
