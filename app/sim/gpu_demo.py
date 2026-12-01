"""Training-job GPU pre-cap & stepped-release demo against ``app/sim/plant.py``.

Demonstrates the full Task 6 workflow (synthetic model, indicative parameters):
  1. Site operates near its headroom ceiling with interruptible miners online
     and the GPU tier idle (30% draw, 144 kW).
  2. A training job launches via the Slurm/Kubernetes pre-cap hook, which calls
     ``Controller.precap_gpus(250 W)`` BEFORE workload power ramps to 480 kW.
  3. While a simulated headroom pinch (e.g. partial fuel derate + active miners)
     leaves insufficient room for the next GPU step, the training job is **held
     at its cap** while Mithra sheds interruptible miners first.
  4. As headroom opens, Mithra releases the GPU cap in bounded steps
     (<= ``gpu_release_step_kw`` = 50 kW per tick) until the tier reaches full
     unthrottled power (700 W/GPU = 480 kW) while bus Hz stays > 59.3 Hz.

Run directly: ``python -m app.sim.gpu_demo``
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.services.controller import Controller
from app.sim.harness import (
    PlantBessAdapter,
    PlantGpuAdapter,
    PlantMinerFleet,
    PlantPlcAdapter,
    PlantRelayAdapter,
    SimClock,
)
from app.sim.plant import SITE, IslandPlant, SiteParams
from app.study.ingest import SYNTHETIC_LABEL


@dataclass(frozen=True)
class DemoTick:
    """One 1-second snapshot from the GPU pre-cap stepped-release demo."""

    t: float
    headroom_kw: float
    miners_kw: float
    gpu_cap_w: float
    gpu_draw_kw: float
    bus_hz: float
    precap_active: bool
    note: str = ""


@dataclass
class GpuPrecapDemoResult:
    """Structured output of ``run_gpu_precap_demo``."""

    provenance: str
    survived: bool
    nadir_hz: float
    peak_hz: float
    relay_tripped: bool
    initial_cap_w: float
    held_ticks_at_cap: int
    release_steps_kw: list[float] = field(default_factory=list)
    final_cap_w: float = 0.0
    final_draw_kw: float = 0.0
    precap_released: bool = False
    miners_shed_kw: float = 0.0
    timeline: list[DemoTick] = field(default_factory=list)


def run_gpu_precap_demo(
    *,
    site: SiteParams = SITE,
    bess_kw: float = 500.0,
    cap_w: float = 250.0,
    release_step_kw: float = 50.0,
    dur_s: float = 45.0,
    physics_dt: float = 0.002,
) -> GpuPrecapDemoResult:
    """Run the stepped-release GPU pre-cap demo on ``app/sim/plant.py``.

    Timeline:
      * t = 0..2 s   : steady idle GPU (144 kW), high miner load (~1305 kW)
      * t = 2.0 s    : scheduler pre-cap hook applies ``cap_w`` (250 W/GPU = 171.5 kW)
                       and training workload demands full 480 kW (held at 171.5 kW).
                       Simultaneously, simulated headroom dips temporarily
                       (2200 kW capacity -> 1870 kW headroom) for 6 s so miners must
                       shed first while GPUs stay held at cap.
      * t = 8.0 s+   : headroom recovers to 3000 kW; Mithra releases GPU cap in
                       bounded ``<= release_step_kw`` steps back to 700 W/GPU.
    """
    clock = SimClock()
    fleet = PlantMinerFleet(
        site.miner_full_kw,
        blocks=92,
        initial_on_kw=site.miner_full_kw,
        clock=clock,
    )
    initial_miners_kw = fleet.committed_kw
    plant = IslandPlant(
        site,
        bess_kw=bess_kw,
        relay_enabled=True,
        initial_gpu_kw=0.3 * site.gpu_kw,
        initial_miners_kw=initial_miners_kw,
    )
    plc = PlantPlcAdapter(plant, clock, report_capacity=True)
    bess = PlantBessAdapter(plant, clock)
    relay = PlantRelayAdapter(plant, clock)
    gpu = PlantGpuAdapter(
        clock,
        gpus=686,
        min_limit_w=200.0,
        default_limit_w=700.0,
        initial_demand_kw=0.3 * site.gpu_kw,
    )
    controller = Controller(
        plc=plc,
        miners=fleet,  # type: ignore[arg-type]
        buffer_factor=0.85,
        hysteresis=0.02,
        loop_interval=1,
        nominal_hz=site.f0,
        control_policy="target",
        bess=bess,
        genset_rated_kw=site.rated_kw,
        gensets_installed=site.gensets,
        reserved_priority_kw=site.priority_full_kw,
        restore_ramp_kw=50.0,
        bess_discharge_threshold_kw=25.0,
        gpu=gpu,
        aux_priority_kw=site.aux_kw,
        gpu_release_step_kw=release_step_kw,
        relay=relay,
        now=clock.now,
    )

    steps = int(round(dur_s / physics_dt))
    next_tick = 1.0
    precapped = False
    applied_cap_w = cap_w
    held_ticks = 0
    min_miners_kw = initial_miners_kw
    timeline: list[DemoTick] = []

    for k in range(steps + 1):
        t = k * physics_dt
        clock.set_t(t)
        plant.t = t

        # Simulated headroom signal: temporary capacity pinch from t=2..8 s.
        if 2.0 <= t < 8.0:
            avail = [0.60 * site.rated_kw] * site.gensets  # 1800 kW -> 1530 kW headroom
        else:
            avail = [site.rated_kw] * site.gensets

        gpu.demand_kw = 0.3 * site.gpu_kw if t < 2.0 else site.gpu_kw
        prio = gpu.actual_kw + site.aux_kw

        if plant.collapsed is None:
            plant.step_relay(physics_dt, t=t)

            if t >= next_tick:
                note = ""
                if not precapped and t >= 2.0:
                    applied_cap_w = controller.precap_gpus(cap_w)
                    precapped = True
                    note = f"pre-cap hook -> {applied_cap_w:.0f} W/GPU"

                prev_cap = gpu.limit_w
                controller.tick()
                cmd_kw = fleet.committed_kw
                min_miners_kw = min(min_miners_kw, cmd_kw)
                if abs(cmd_kw - plant.miners_cmd) > 1e-3:
                    plant.command_miners(cmd_kw, delay_s=1.0, t=t)

                if precapped and controller.state.gpu_precap_w is not None:
                    if abs(gpu.limit_w - prev_cap) < 1e-6:
                        held_ticks += 1
                        if not note:
                            note = "held at cap (headroom tight / settling)"
                    else:
                        step_kw = (gpu.limit_w - prev_cap) * gpu.gpus / 1000.0
                        note = f"released +{step_kw:.1f} kW -> {gpu.limit_w:.0f} W/GPU"
                elif (
                    precapped
                    and prev_cap < gpu.default_limit_w
                    and gpu.limit_w >= gpu.default_limit_w
                ):
                    step_kw = (gpu.limit_w - prev_cap) * gpu.gpus / 1000.0
                    note = f"released +{step_kw:.1f} kW -> default {gpu.limit_w:.0f} W/GPU"

                headroom = 0.85 * sum(avail)
                timeline.append(
                    DemoTick(
                        t=round(t, 1),
                        headroom_kw=round(headroom, 1),
                        miners_kw=round(plant.miners_act, 1),
                        gpu_cap_w=round(gpu.limit_w, 1),
                        gpu_draw_kw=round(gpu.actual_kw, 1),
                        bus_hz=round(plant.f, 3),
                        precap_active=controller.state.gpu_precap_w is not None,
                        note=note,
                    )
                )
                next_tick += 1.0

        plant.step_physics(physics_dt, prio_kw=prio, avail_kw=avail, t=t, t_event=2.0)

    release_steps: list[float] = []
    for idx in range(1, len(gpu.limit_history)):
        prev_w = gpu.limit_history[idx - 1][1]
        cur_w = gpu.limit_history[idx][1]
        if cur_w > prev_w:
            release_steps.append(round((cur_w - prev_w) * gpu.gpus / 1000.0, 2))

    return GpuPrecapDemoResult(
        provenance=SYNTHETIC_LABEL,
        survived=plant.survived,
        nadir_hz=round(plant.nadir, 3),
        peak_hz=round(plant.peak, 3),
        relay_tripped=plant.relay_open,
        initial_cap_w=round(applied_cap_w, 1),
        held_ticks_at_cap=held_ticks,
        release_steps_kw=release_steps,
        final_cap_w=round(gpu.limit_w, 1),
        final_draw_kw=round(gpu.actual_kw, 1),
        precap_released=(controller.state.gpu_precap_w is None),
        miners_shed_kw=round(initial_miners_kw - min_miners_kw, 1),
        timeline=timeline,
    )


def main() -> int:  # pragma: no cover - CLI formatter
    """Run the stepped-release demo and print a concise timeline table."""
    res = run_gpu_precap_demo()
    print(f"Mithra GPU Pre-Cap & Stepped-Release Demo ({res.provenance})")
    print("Supervisory load shaping only — never a protection function.\n")
    print(
        f"{'t(s)':>5} | {'Headroom':>8} | {'Miners':>7} | {'Cap/GPU':>7} | "
        f"{'GPU kW':>6} | {'Bus Hz':>6} | Event"
    )
    print("-" * 82)
    for row in res.timeline:
        if row.note or row.t in (1.0, 2.0, 8.0, res.timeline[-1].t):
            print(
                f"{row.t:5.1f} | {row.headroom_kw:8.1f} | {row.miners_kw:7.1f} | "
                f"{row.gpu_cap_w:6.0f}W | {row.gpu_draw_kw:6.1f} | {row.bus_hz:6.3f} | {row.note}"
            )
    print(
        f"\nResult: survived={res.survived}, nadir={res.nadir_hz:.3f} Hz, "
        f"held_ticks={res.held_ticks_at_cap}, miners_shed={res.miners_shed_kw:.1f} kW, "
        f"steps_kw={res.release_steps_kw}, released={res.precap_released}"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
