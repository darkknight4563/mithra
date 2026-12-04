"""Closed-loop Tide replay proof against Mithra's single plant model (plant.py).

Replays three islanded-gas scenarios through ``app/sim/plant.py``:
  1. **Bursty batch arrivals** (no BESS): unregulated GPU step arrivals vs
     ``TideGovernor`` ramp-limited admission & chunked-prefill shaping.
  2. **Fuel-gas sag** (3.0 -> 1.8 MW over 60 s, no BESS): ``TideGovernor`` +
     Mithra 1 s miner shedding + merit-order dispatch (tokens vs hash).
  3. **Genset trip** (1 of 2 units lost, 500 kW BESS + 81U relay): hardware
     catches the sub-second fault while ``TideGovernor`` pauses new batch
     admission during 52-M open and resumes cleanly after recovery.

All figures are from Mithra's synthetic island-bus model with indicative
parameters until calibrated on real site recordings.
"""

from __future__ import annotations

import html
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.sim.plant import SITE, IslandPlant, SiteParams
from app.tide.dispatcher import DispatchConfig, MeritOrderDispatcher
from app.tide.governor import HeadroomSignal, TideGovernor
from app.tide.store import TideStore
from app.tide.workers import SimulatedInferenceWorker

PROVENANCE = "synthetic model, indicative parameters"


@dataclass
class ReplayScenarioResult:
    """Measured synthetic outcomes for one closed-loop replay scenario."""

    name: str
    governed: bool
    survived: bool
    collapsed_at_s: Optional[float]
    freq_nadir_hz: float
    freq_peak_hz: float
    max_freq_excursion_hz: float
    miner_shed_peak_kw: float
    ai_energy_kwh: float
    miner_energy_kwh: float
    tokens_produced: int
    tokens_per_kwh: float
    batch_jobs_submitted: int
    batch_jobs_completed_24h: int
    batch_completion_pct: float
    token_revenue_usd: float
    mining_revenue_usd: float
    total_revenue_usd: float
    mining_only_baseline_usd: float
    trace_t: list[float] = field(default_factory=list)
    trace_hz: list[float] = field(default_factory=list)
    trace_ai_kw: list[float] = field(default_factory=list)
    trace_miner_kw: list[float] = field(default_factory=list)


@dataclass
class TideReplayReport:
    """Complete multi-scenario replay proof bundle."""

    provenance: str
    site_summary: str
    assumptions: dict[str, Any]
    scenarios: list[ReplayScenarioResult]

    def to_dict(self) -> dict[str, Any]:
        """Serialize report cleanly to JSON-ready dict."""
        return {
            "provenance": self.provenance,
            "site_summary": self.site_summary,
            "assumptions": self.assumptions,
            "scenarios": [asdict(s) for s in self.scenarios],
        }


def _run_scenario(
    *,
    name: str,
    mode: str,  # "burst" | "gas_sag" | "trip"
    governed: bool,
    site: SiteParams = SITE,
    dispatch_cfg: Optional[DispatchConfig] = None,
    joules_per_token: float = 0.08,
    tokens_per_job: int = 16_000,
) -> ReplayScenarioResult:
    """Execute one closed-loop replay on ``IslandPlant``."""
    cfg = dispatch_cfg or DispatchConfig(
        ai_max_kw=site.gpu_kw,
        miner_max_kw=site.miner_full_kw,
    )
    bess_kw = 500.0 if mode == "trip" else 0.0
    relay_enabled = mode == "trip"
    dur_s = 120.0 if mode == "gas_sag" else 40.0
    dt = 0.01 if mode == "gas_sag" else 0.005

    initial_gpu = 0.0 if mode == "burst" else site.gpu_kw
    plant = IslandPlant(
        site=site,
        bess_kw=bess_kw,
        relay_enabled=relay_enabled,
        initial_gpu_kw=initial_gpu,
    )
    miner_start_kw = plant.miners_act

    store = TideStore(":memory:")
    worker = SimulatedInferenceWorker(joules_per_token=joules_per_token)
    dispatcher = MeritOrderDispatcher(cfg)
    governor = TideGovernor(
        store,
        worker,
        dispatcher=dispatcher,
        ramp_safety_factor=0.16,
    )

    # Seed synthetic batch queue sized so the replay window stays under active load.
    jobs_submitted = 40_000
    pending_tokens = float(jobs_submitted * tokens_per_job)
    tokens_done = 0.0
    ai_kwh = 0.0
    miner_kwh = 0.0
    miner_peak_shed = 0.0

    # Seed one pending dummy batch item so store.queue_depth() reports active work
    seed_file = store.save_file(
        "replay.jsonl",
        (
            '{"custom_id":"r1","method":"POST","url":"/v1/chat/completions",'
            '"body":{"model":"qwen3-coder-30b-a3b","messages":[{"role":"user","content":"hi"}]}}\n'
        ).encode("utf-8"),
    )
    store.create_batch(seed_file.id)

    gpu_kw = initial_gpu
    target_gpu_kw = initial_gpu
    next_ctrl_t = 0.5
    healthy_s = 0.0
    steps = int(round(dur_s / dt))
    sample_every = max(1, int(round(0.25 / dt)))
    trace_t: list[float] = []
    trace_hz: list[float] = []
    trace_ai: list[float] = []
    trace_miners: list[float] = []
    t0_event = 5.0 if mode == "gas_sag" else 2.0
    trip_done = False

    for k in range(steps + 1):
        t = k * dt

        if mode == "trip" and not trip_done and t >= t0_event:
            plant.trip_genset(1, t=t)
            trip_done = True

        # Available genset power profile
        if mode == "gas_sag":
            lo = 0.6 * site.rated_kw  # 3.0 -> 1.8 MW total
            if t < t0_event:
                av = site.rated_kw
            elif t < t0_event + 60.0:
                av = site.rated_kw - (site.rated_kw - lo) * (t - t0_event) / 60.0
            else:
                av = lo
            avail = [av] * site.gensets
        else:
            avail = [site.rated_kw] * site.gensets

        # Fast hardware 81U relay
        plant.step_relay(dt, t=t)

        # 1 s supervisory Mithra + Tide loop
        if t >= next_ctrl_t - 1e-9 and plant.survived:
            online_cap = sum(a for o, a in zip(plant.online, avail) if o)
            dispatchable = max(0.0, 0.85 * online_cap - site.aux_kw)
            genset_ramp = plant.units_online * site.ramp_up * site.rated_kw

            if mode == "burst":
                # Batch burst wave: heavy arrivals from t=2..18s and t=24..36s
                burst_active = (2.0 <= t <= 18.0) or (24.0 <= t <= 36.0)
                desired_ai = site.gpu_kw if (burst_active and pending_tokens > 0) else 0.0
            else:
                desired_ai = site.gpu_kw if pending_tokens > 0 else 0.0

            if governed:
                sig = HeadroomSignal(
                    timestamp=datetime.now(timezone.utc),
                    available_headroom_kw=min(dispatchable, desired_ai + site.miner_full_kw),
                    genset_ramp_kw_s=genset_ramp,
                    bus_hz=plant.f,
                    nominal_hz=site.f0,
                    bess_kw=plant.Pb,
                    bess_soc_pct=plant.bess_soc_pct,
                    safe_state=False,
                    breaker_52m_open=plant.relay_open,
                )
                # Temporarily cap dispatcher ai_max_kw to desired_ai for idle burst windows
                orig_max = dispatcher.config.ai_max_kw
                dispatcher.config.ai_max_kw = desired_ai
                dec = governor.evaluate(sig, dt_s=1.0)
                dispatcher.config.ai_max_kw = orig_max
                target_gpu_kw = dec.ramped_ai_kw if dec.admitting else 0.0
                miner_target = dec.dispatch.miner_target_kw
            else:
                # Unregulated GPU steps directly to desired_ai on arrival
                target_gpu_kw = desired_ai
                miner_target = max(0.0, min(site.miner_full_kw, dispatchable - target_gpu_kw))

            # Supervisory miner target & 52-M reclose interlock
            if plant.relay_open:
                if abs(plant.f - site.f0) < 0.3:
                    healthy_s += 1.0
                else:
                    healthy_s = 0.0
                if healthy_s >= 5.0:
                    plant.reclose_miner_feeder(t=t)
                    healthy_s = 0.0
            else:
                if plant.miners_cmd > miner_target + site.miner_kw:
                    level = math.floor(miner_target / site.miner_kw) * site.miner_kw
                    plant.command_miners(level, delay_s=2.0, t=t)
                elif (
                    plant.miners_cmd < miner_target - site.miner_kw
                    and abs(plant.f - site.f0) < 0.3
                ):
                    level = min(miner_target, plant.miners_cmd + 50.0)
                    plant.command_miners(level, delay_s=2.0, t=t)

            next_ctrl_t += 1.0

        # Smooth GPU electrical draw transition (governed uses chunked-prefill
        # ramp ~60 kW/s; unregulated jumps in ~50 ms like a raw burst).
        ramp_rate = 60.0 if governed else 9600.0
        if target_gpu_kw > gpu_kw:
            gpu_kw = min(target_gpu_kw, gpu_kw + ramp_rate * dt)
        else:
            gpu_kw = max(target_gpu_kw, gpu_kw - ramp_rate * dt)

        prio_kw = gpu_kw + site.aux_kw
        plant.step_physics(dt, prio_kw=prio_kw, avail_kw=avail, t=t, t_event=t0_event)

        if plant.survived:
            step_ai_kwh = gpu_kw * dt / 3600.0
            step_miner_kwh = plant.miners_act * dt / 3600.0
            ai_kwh += step_ai_kwh
            miner_kwh += step_miner_kwh
            miner_peak_shed = max(miner_peak_shed, max(0.0, miner_start_kw - plant.miners_act))
            if pending_tokens > 0 and gpu_kw > 1.0:
                step_joules = gpu_kw * 1000.0 * dt
                produced = min(pending_tokens, step_joules / joules_per_token)
                tokens_done += produced
                pending_tokens -= produced

        if k % sample_every == 0:
            trace_t.append(round(t, 2))
            trace_hz.append(round(plant.f if plant.survived else 0.0, 3))
            trace_ai.append(round(gpu_kw if plant.survived else 0.0, 1))
            trace_miners.append(round(plant.miners_act if plant.survived else 0.0, 1))

    toks_per_kwh = (tokens_done / ai_kwh) if ai_kwh > 0 else 0.0
    # Project completion over 24 h window at the sustained replay rate.
    sustained_toks_per_s = tokens_done / max(1.0, dur_s)
    jobs_completed_24h = min(
        jobs_submitted,
        int((sustained_toks_per_s * 86400.0) / tokens_per_job) if plant.survived else 0,
    )
    completion_pct = 100.0 * jobs_completed_24h / max(1, jobs_submitted)

    hash_rate_usd = dispatcher.allocate(100.0, queue_has_work=False).mining_rev_usd_per_kwh
    token_rev = (tokens_done / 1_000_000.0) * cfg.token_price_usd_per_m
    mining_rev = miner_kwh * hash_rate_usd
    baseline_mining_rev = (ai_kwh + miner_kwh) * hash_rate_usd
    max_exc = max(abs(plant.nadir - site.f0), abs(plant.peak - site.f0))

    store.close()
    return ReplayScenarioResult(
        name=name,
        governed=governed,
        survived=plant.survived,
        collapsed_at_s=round(plant.collapsed, 3) if plant.collapsed is not None else None,
        freq_nadir_hz=round(plant.nadir, 3),
        freq_peak_hz=round(plant.peak, 3),
        max_freq_excursion_hz=round(max_exc, 3),
        miner_shed_peak_kw=round(miner_peak_shed, 1),
        ai_energy_kwh=round(ai_kwh, 3),
        miner_energy_kwh=round(miner_kwh, 3),
        tokens_produced=int(round(tokens_done)),
        tokens_per_kwh=round(toks_per_kwh, 1),
        batch_jobs_submitted=jobs_submitted,
        batch_jobs_completed_24h=jobs_completed_24h,
        batch_completion_pct=round(completion_pct, 1),
        token_revenue_usd=round(token_rev, 4),
        mining_revenue_usd=round(mining_rev, 4),
        total_revenue_usd=round(token_rev + mining_rev, 4),
        mining_only_baseline_usd=round(baseline_mining_rev, 4),
        trace_t=trace_t,
        trace_hz=trace_hz,
        trace_ai_kw=trace_ai,
        trace_miner_kw=trace_miners,
    )


def run_tide_replay(
    site: SiteParams = SITE,
    dispatch_cfg: Optional[DispatchConfig] = None,
    joules_per_token: float = 0.08,
) -> TideReplayReport:
    """Run the standard Tide vs unregulated replay comparison on ``plant.py``."""
    cfg = dispatch_cfg or DispatchConfig(
        ai_max_kw=site.gpu_kw,
        miner_max_kw=site.miner_full_kw,
    )
    scenarios = [
        _run_scenario(
            name="1a. Bursty batch arrivals — Unregulated (no Tide, no BESS)",
            mode="burst",
            governed=False,
            site=site,
            dispatch_cfg=cfg,
            joules_per_token=joules_per_token,
        ),
        _run_scenario(
            name="1b. Bursty batch arrivals — Tide 1 s ramp governor (no BESS)",
            mode="burst",
            governed=True,
            site=site,
            dispatch_cfg=cfg,
            joules_per_token=joules_per_token,
        ),
        _run_scenario(
            name="2. Fuel-gas sag (3.0 -> 1.8 MW) — Tide + Mithra 1 s + miners",
            mode="gas_sag",
            governed=True,
            site=site,
            dispatch_cfg=cfg,
            joules_per_token=joules_per_token,
        ),
        _run_scenario(
            name="3. Genset trip (1 of 2 lost) — 81U + 500 kW BESS + Tide pause/resume",
            mode="trip",
            governed=True,
            site=site,
            dispatch_cfg=cfg,
            joules_per_token=joules_per_token,
        ),
    ]
    return TideReplayReport(
        provenance=PROVENANCE,
        site_summary=(
            f"{site.gensets} x {site.rated_kw / 1000:.1f} MW gas gensets @ {site.f0:.0f} Hz, "
            f"{site.gpu_kw:.0f} kW batch GPU tier + {site.aux_kw:.0f} kW aux, "
            f"{site.miner_full_kw / 1000:.2f} MW interruptible miners"
        ),
        assumptions={
            "joules_per_token": joules_per_token,
            "hashprice_usd_ph_day": cfg.hashprice_usd_ph_day,
            "fleet_j_per_th": cfg.fleet_j_per_th,
            "token_price_usd_per_m": cfg.token_price_usd_per_m,
            "note": "Indicative synthetic estimates assuming 100% sell-through; not site data.",
        },
        scenarios=scenarios,
    )


def _svg_freq_chart(title: str, series: list[tuple[str, str, list[float], list[float]]]) -> str:
    """Render a minimal inline SVG frequency comparison chart."""
    w, h = 700, 200
    pad_l, pad_r, pad_t, pad_b = 50, 16, 26, 28
    t_max = max((max(ts) for _, _, ts, _ in series if ts), default=40.0)
    f_min, f_max = 56.5, 61.5

    def sx(t: float) -> float:
        return pad_l + (t / max(1e-6, t_max)) * (w - pad_l - pad_r)

    def sy(f: float) -> float:
        clamped = max(f_min, min(f_max, f))
        return pad_t + (1.0 - (clamped - f_min) / (f_max - f_min)) * (h - pad_t - pad_b)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" '
        'style="background:#0f172a;border-radius:8px;width:100%;height:auto;display:block;">',
        f'<text x="{pad_l}" y="17" fill="#e2e8f0" font-family="sans-serif" '
        f'font-size="12" font-weight="600">{html.escape(title)}</text>',
    ]
    ref_lines = [
        (60.0, "#475569", ""),
        (59.3, "#f59e0b", "4,4"),
        (57.0, "#ef4444", "4,4"),
    ]
    for ref_f, color, dash in ref_lines:
        y = sy(ref_f)
        da = f' stroke-dasharray="{dash}"' if dash else ""
        parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{w - pad_r}" y2="{y:.1f}" '
            f'stroke="{color}" stroke-width="1"{da}/>'
            f'<text x="{pad_l - 6}" y="{y + 3:.1f}" fill="#94a3b8" text-anchor="end" '
            f'font-family="monospace" font-size="9">{ref_f:.1f}</text>'
        )
    lx = pad_l + 6
    for label, color, ts, fs in series:
        pts = " ".join(f"{sx(t):.1f},{sy(f):.1f}" for t, f in zip(ts, fs) if f > 0)
        parts.append(f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{pts}"/>')
        parts.append(
            f'<rect x="{lx}" y="{h - 16}" width="10" height="3" fill="{color}"/>'
            f'<text x="{lx + 14}" y="{h - 12}" fill="#cbd5e1" font-family="sans-serif" '
            f'font-size="10">{html.escape(label)}</text>'
        )
        lx += 240
    parts.append("</svg>")
    return "\n".join(parts)


def render_replay_html(report: TideReplayReport) -> str:
    """Render a self-contained HTML proof report for ``run_tide_replay``."""
    rows_html = []
    for s in report.scenarios:
        status = (
            '<span style="color:#4ade80;font-weight:700;">SURVIVED</span>'
            if s.survived
            else f'<span style="color:#f87171;font-weight:700;">LOST @ {s.collapsed_at_s}s</span>'
        )
        rows_html.append(
            "<tr>"
            f"<td>{html.escape(s.name)}</td>"
            f"<td>{status}</td>"
            f"<td>{s.freq_nadir_hz:.2f} / {s.freq_peak_hz:.2f} Hz</td>"
            f"<td>&plusmn;{s.max_freq_excursion_hz:.2f} Hz</td>"
            f"<td>{s.tokens_per_kwh / 1e6:.1f}M tok/kWh</td>"
            f"<td>{s.batch_completion_pct:.0f}%</td>"
            f"<td>${s.total_revenue_usd:.2f} vs ${s.mining_only_baseline_usd:.2f}</td>"
            "</tr>"
        )
    s1a, s1b = report.scenarios[0], report.scenarios[1]
    s2, s3 = report.scenarios[2], report.scenarios[3]
    chart_burst = _svg_freq_chart(
        "Bursty Batch Arrivals (No BESS): Unregulated vs Tide Ramp Governor",
        [
            ("Unregulated burst", "#ef4444", s1a.trace_t, s1a.trace_hz),
            ("Tide 1 s governor", "#38bdf8", s1b.trace_t, s1b.trace_hz),
        ],
    )
    chart_sag = _svg_freq_chart(
        "Fuel-Gas Sag (3.0 -> 1.8 MW) & Genset Trip (81U + 500 kW BESS + Tide)",
        [
            ("Fuel-gas sag (Tide + Mithra 1 s)", "#22c55e", s2.trace_t, s2.trace_hz),
            ("Genset trip (81U + BESS + Tide)", "#a78bfa", s3.trace_t, s3.trace_hz),
        ],
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>Mithra Tide — Power-Following Batch Inference Replay ({PROVENANCE})</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background:#020617;
           color:#e2e8f0; margin:0; padding:32px; line-height:1.5; }}
    .wrap {{ max-width:940px; margin:0 auto; }}
    .banner {{ background:#78350f; color:#fef3c7; padding:12px 16px; border-radius:8px;
               font-size:13px; font-weight:600; margin-bottom:20px; }}
    h1 {{ margin:0 0 6px; font-size:24px; }}
    h2 {{ margin:26px 0 10px; font-size:17px; color:#93c5fd; border-bottom:1px solid #1e293b;
          padding-bottom:6px; }}
    .meta {{ color:#94a3b8; font-size:13px; margin-bottom:18px; }}
    table {{ width:100%; border-collapse:collapse; font-size:13px; }}
    th, td {{ border:1px solid #1e293b; padding:8px 10px; text-align:left; }}
    th {{ background:#0f172a; color:#cbd5e1; }}
    .charts {{ display:flex; flex-direction:column; gap:16px; margin-top:14px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="banner">PROVENANCE NOTICE: {html.escape(report.provenance.upper())} —
      Replay generated on app/sim/plant.py. Hardware owns fast protection; Tide governs
      slow-band batch inference admission and ramp rate only.</div>
    <h1>Mithra Tide &mdash; Power-Following Batch Inference Replay</h1>
    <div class="meta">Site: <strong>{html.escape(report.site_summary)}</strong></div>

    <h2>1. Closed-Loop Replay Results (app/sim/plant.py)</h2>
    <table>
      <thead>
        <tr>
          <th>Scenario</th><th>Outcome</th><th>Nadir / Peak</th><th>Max Excursion</th>
          <th>Throughput</th><th>24h SLA</th><th>Hybrid vs Hash-Only (window)</th>
        </tr>
      </thead>
      <tbody>{"".join(rows_html)}</tbody>
    </table>

    <h2>2. Bus Frequency Traces</h2>
    <div class="charts">{chart_burst}{chart_sag}</div>
  </div>
</body>
</html>
"""


def write_replay_artifacts(report: TideReplayReport, out_dir: Path) -> tuple[Path, Path]:
    """Write ``tide-replay-report.json`` and ``tide-replay-report.html``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "tide-replay-report.json"
    html_path = out_dir / "tide-replay-report.html"
    json_path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    html_path.write_text(render_replay_html(report), encoding="utf-8")
    return json_path, html_path
