"""Physics-based site parameter identification using ``app.sim.plant``.

Recovers the four key dynamic parameters of an islanded gas-genset site from
high-rate historian / recorder CSV exports:
  1. ``H`` (inertia constant, s) via integral swing-equation regression
  2. ``Te`` (engine/governor power lag when loading, s) via governor-ODE replay
  3. ``ramp_up`` (lean-burn load acceptance rate, pu/s) via joint ODE replay
  4. ``latency`` (miner command-to-meter release latency, s) via step detection

Pure Python stdlib only — no external numerical dependencies.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, replace
from typing import Callable, Sequence

from app.sim.plant import SiteParams
from app.study.ingest import SiteDataset, SiteSample


@dataclass(frozen=True)
class CalibrationResult:
    """Calibrated site parameters, diagnostics, and provenance metadata."""

    site_params: SiteParams
    miner_latency_s: float
    h_fit_s: float
    te_fit_s: float
    ramp_up_fit_pu_s: float
    aux_kw_used: float
    governor_rmse_kw: float
    h_windows_used: int
    curtail_events_used: int
    is_synthetic: bool
    data_label: str
    sample_dt_ms: float
    duration_s: float
    notes: tuple[str, ...] = ()


def _infer_aux_kw(dataset: SiteDataset) -> float:
    """Determine priority auxiliary kW from explicit channel or steady baseline."""
    aux_vals = [s.aux_kw for s in dataset.samples if s.aux_kw is not None]
    if aux_vals:
        return statistics.median(aux_vals)

    # Estimate constant un-metered priority aux from quasi-steady samples.
    samples = dataset.samples
    residuals: list[float] = []
    for i in range(1, len(samples)):
        dt = samples[i].t - samples[i - 1].t
        if dt <= 0:
            continue
        df_dt = abs(samples[i].bus_hz - samples[i - 1].bus_hz) / dt
        if df_dt < 0.05:
            p_unmetered = (
                samples[i].total_gen_kw
                + samples[i].bess_kw
                - samples[i].miner_feeder_kw
                - samples[i].gpu_kw
            )
            residuals.append(max(0.0, p_unmetered))
    if residuals:
        return statistics.median(residuals)
    return dataset.aux_kw_nominal


def _online_count(sample: SiteSample, rated_kw: float) -> int:
    """Count gensets carrying non-trivial output (online on the bus)."""
    threshold = 0.01 * rated_kw
    count = sum(1 for p in sample.genset_kw if p > threshold)
    return max(1, count)


def fit_inertia_h(
    dataset: SiteDataset,
    *,
    aux_kw: float,
    window_s: float = 0.16,
) -> tuple[float, int]:
    """Identify aggregate inertia constant ``H`` (s) via integral swing equation.

    Integrates ``f0 * (P_gen + P_bess - P_load) dt = 2 * H * N_on * P_rated * df``
    over disturbance windows with strong frequency excursions, using trimmed
    regression through the origin so step-edge aliasing and noise cancel out.
    """
    samples = dataset.samples
    dt_med = dataset.median_dt_s
    if dt_med <= 0 or len(samples) < 4:
        return 1.0, 0

    span = max(2, int(round(window_s / dt_med)))
    f0 = dataset.nominal_hz
    rated = dataset.rated_kw_per_genset

    ratios: list[float] = []
    pairs: list[tuple[float, float]] = []

    for i in range(0, len(samples) - span):
        s_a = samples[i]
        s_b = samples[i + span]
        if s_a.bus_hz < 0.85 * f0 or s_b.bus_hz < 0.85 * f0:
            continue
        df = s_b.bus_hz - s_a.bus_hz
        if abs(df) < 0.08:
            continue

        # Ensure constant number of online units inside the window.
        n_on = _online_count(s_a, rated)
        if any(_online_count(samples[j], rated) != n_on for j in range(i + 1, i + span + 1)):
            continue

        # Trapezoidal integration of net accelerating power.
        p_int = 0.0
        for j in range(i, i + span):
            s0 = samples[j]
            s1 = samples[j + 1]
            dt = s1.t - s0.t
            if dt <= 0:
                continue
            aux0 = s0.aux_kw if s0.aux_kw is not None else aux_kw
            aux1 = s1.aux_kw if s1.aux_kw is not None else aux_kw
            dp0 = s0.total_gen_kw + s0.bess_kw - (s0.miner_feeder_kw + s0.gpu_kw + aux0)
            dp1 = s1.total_gen_kw + s1.bess_kw - (s1.miner_feeder_kw + s1.gpu_kw + aux1)
            p_int += 0.5 * (dp0 + dp1) * dt

        x = 2.0 * n_on * rated * df
        y = f0 * p_int
        if x * y <= 0.0:
            continue
        h_local = y / x
        if 0.15 <= h_local <= 5.0:
            ratios.append(h_local)
            pairs.append((x, y))

    if not ratios:
        return 1.0, 0

    # Trim outliers outside +/- 35% of the median ratio, then regress through origin.
    med = statistics.median(ratios)
    kept = [
        (x, y) for (x, y), h_val in zip(pairs, ratios) if 0.65 * med <= h_val <= 1.35 * med
    ]
    if not kept:
        return round(med, 4), len(ratios)

    num = sum(x * y for x, y in kept)
    den = sum(x * x for x, _ in kept)
    h_fit = num / den if den > 0 else med
    return max(0.15, min(5.0, h_fit)), len(kept)


def fit_miner_latency(
    dataset: SiteDataset,
    *,
    min_drop_kw: float = 20.0,
    max_search_s: float = 20.0,
) -> tuple[float, int]:
    """Measure command-to-meter miner curtailment release latency (s)."""
    samples = dataset.samples
    if not dataset.curtail_commands or len(samples) < 3:
        return 3.0, 0

    latencies: list[float] = []
    for cmd in dataset.curtail_commands:
        # Baseline miner feeder kW just before the curtail command.
        pre = [s.miner_feeder_kw for s in samples if cmd.t - 0.5 <= s.t <= cmd.t + 1e-6]
        if not pre:
            continue
        baseline = statistics.median(pre)
        drop = baseline - cmd.target_kw
        if drop < min_drop_kw:
            continue

        threshold = baseline - 0.5 * drop
        prev_s: SiteSample | None = None
        for s in samples:
            if s.t < cmd.t:
                prev_s = s
                continue
            if s.t > cmd.t + max_search_s:
                break
            if s.miner_feeder_kw <= threshold:
                if prev_s is not None and prev_s.miner_feeder_kw > threshold:
                    frac = (prev_s.miner_feeder_kw - threshold) / max(
                        1e-9, prev_s.miner_feeder_kw - s.miner_feeder_kw
                    )
                    t_cross = prev_s.t + frac * (s.t - prev_s.t)
                else:
                    t_cross = s.t
                lat = t_cross - cmd.t
                if 0.0 <= lat <= max_search_s:
                    latencies.append(lat)
                break
            prev_s = s

    if not latencies:
        return 3.0, 0
    return statistics.median(latencies), len(latencies)


def _simulate_governor_rmse(
    samples: Sequence[SiteSample],
    site: SiteParams,
    te: float,
    ramp_up: float,
    *,
    max_sub_dt: float = 0.005,
) -> float:
    """Replay the ``app.sim.plant`` governor ODE driven by recorded bus Hz.

    Returns weighted RMSE (kW) against recorded per-genset power. Active
    loading / frequency-excursion samples are weighted higher so steady tails
    do not mask ``Te`` and ``ramp_up`` sensitivity.
    """
    n_gen = len(samples[0].genset_kw)
    f0 = site.f0
    rated = site.rated_kw
    kp = site.Kp
    ki = site.Ki
    te_down = site.Te_down
    boost_tau = site.boost_tau_s

    pm = list(samples[0].genset_kw)
    integ = [p / rated for p in pm]
    boost = list(pm)
    limited = [False] * n_gen

    sq_err = 0.0
    w_sum = 0.0

    for k in range(len(samples) - 1):
        s0 = samples[k]
        s1 = samples[k + 1]
        if s0.bus_hz < site.uf_fast or s1.bus_hz < site.uf_fast:
            break
        dt_total = s1.t - s0.t
        if dt_total <= 0.0:
            continue

        n_sub = max(1, int(math.ceil(dt_total / max_sub_dt)))
        dt = dt_total / n_sub
        f_a = s0.bus_hz
        f_b = s1.bus_hz

        for m in range(n_sub):
            frac = m / n_sub
            f_now = f_a + frac * (f_b - f_a)
            err = (f0 - f_now) / f0
            for i in range(n_gen):
                # Skip tripped unit (recorded output near zero).
                if s1.genset_kw[i] < 0.01 * rated and s0.genset_kw[i] < 0.01 * rated:
                    pm[i] = 0.0
                    continue
                cap = 1.0
                if not (limited[i] and err > 0.0):
                    integ[i] = min(max(integ[i] + ki * err * dt, 0.0), cap)
                u = min(max(kp * err + integ[i], 0.0), cap) * rated
                tau = te if u > pm[i] else te_down
                delta = (u - pm[i]) / tau * dt
                boost[i] = max(pm[i], boost[i] - (boost[i] - pm[i]) * dt / boost_tau)
                delta_free = delta
                if pm[i] + delta > boost[i]:
                    delta = min(
                        delta,
                        max(boost[i] - pm[i], 0.0) + ramp_up * rated * dt,
                    )
                limited[i] = delta < delta_free - 1e-9 or pm[i] + delta >= rated
                pm[i] = min(pm[i] + delta, rated)

        # Compare against recorded per-genset kW at s1.
        dp_obs = max(abs(s1.genset_kw[i] - s0.genset_kw[i]) for i in range(n_gen))
        weight = 3.0 if (abs(f0 - s1.bus_hz) > 0.04 or dp_obs > 3.0) else 0.5
        for i in range(n_gen):
            if s1.genset_kw[i] < 0.01 * rated:
                continue
            diff = pm[i] - s1.genset_kw[i]
            sq_err += weight * diff * diff
            w_sum += weight

    return math.sqrt(sq_err / w_sum) if w_sum > 0 else 0.0


def _nelder_mead_2d(
    fn: Callable[[float, float], float],
    x0: tuple[float, float],
    step: tuple[float, float],
    bounds: tuple[tuple[float, float], tuple[float, float]],
    *,
    max_iter: int = 60,
    tol: float = 1e-4,
) -> tuple[tuple[float, float], float]:
    """Bounded 2D Nelder-Mead simplex minimiser (pure Python stdlib)."""
    (lo0, hi0), (lo1, hi1) = bounds

    def clamp(pt: tuple[float, float]) -> tuple[float, float]:
        return (min(hi0, max(lo0, pt[0])), min(hi1, max(lo1, pt[1])))

    def eval_pt(pt: tuple[float, float]) -> tuple[float, tuple[float, float]]:
        c = clamp(pt)
        return fn(c[0], c[1]), c

    p0 = clamp(x0)
    p1 = clamp((p0[0] + step[0], p0[1]))
    p2 = clamp((p0[0], p0[1] + step[1]))
    simplex = [eval_pt(p0), eval_pt(p1), eval_pt(p2)]

    for _ in range(max_iter):
        simplex.sort(key=lambda item: item[0])
        if simplex[-1][0] - simplex[0][0] < tol:
            break
        f_best, best = simplex[0]
        f_mid, mid = simplex[1]
        f_worst, worst = simplex[2]

        cx = 0.5 * (best[0] + mid[0])
        cy = 0.5 * (best[1] + mid[1])

        # Reflection
        f_ref, ref = eval_pt((cx + (cx - worst[0]), cy + (cy - worst[1])))
        if f_best <= f_ref < f_mid:
            simplex[2] = (f_ref, ref)
            continue
        if f_ref < f_best:
            # Expansion
            f_exp, exp = eval_pt((cx + 2.0 * (ref[0] - cx), cy + 2.0 * (ref[1] - cy)))
            simplex[2] = (f_exp, exp) if f_exp < f_ref else (f_ref, ref)
            continue

        # Contraction
        if f_ref < f_worst:
            f_con, con = eval_pt((cx + 0.5 * (ref[0] - cx), cy + 0.5 * (ref[1] - cy)))
        else:
            f_con, con = eval_pt((cx + 0.5 * (worst[0] - cx), cy + 0.5 * (worst[1] - cy)))
        if f_con < min(f_ref, f_worst):
            simplex[2] = (f_con, con)
            continue

        # Shrink toward best
        simplex[1] = eval_pt((0.5 * (best[0] + mid[0]), 0.5 * (best[1] + mid[1])))
        simplex[2] = eval_pt((0.5 * (best[0] + worst[0]), 0.5 * (best[1] + worst[1])))

    simplex.sort(key=lambda item: item[0])
    return simplex[0][1], simplex[0][0]


def fit_governor_params(
    dataset: SiteDataset,
    base_site: SiteParams,
) -> tuple[float, float, float]:
    """Identify engine loading lag ``Te`` (s) and load acceptance ``ramp_up`` (pu/s).

    Uses a coarse 2D grid search over ``app.sim.plant``'s governor ODE followed
    by bounded 2D Nelder-Mead refinement.
    """
    samples = dataset.samples
    if len(samples) < 5:
        return base_site.Te, base_site.ramp_up, 0.0

    te_grid = (0.20, 0.35, 0.55, 0.80, 1.15, 1.60)
    ramp_grid = (0.10, 0.16, 0.24, 0.34, 0.48, 0.70)

    best_te = base_site.Te
    best_ramp = base_site.ramp_up
    best_rmse = float("inf")

    for te in te_grid:
        for ramp in ramp_grid:
            rmse = _simulate_governor_rmse(samples, base_site, te, ramp)
            if rmse < best_rmse:
                best_rmse = rmse
                best_te = te
                best_ramp = ramp

    (te_opt, ramp_opt), rmse_opt = _nelder_mead_2d(
        lambda te, ramp: _simulate_governor_rmse(samples, base_site, te, ramp),
        x0=(best_te, best_ramp),
        step=(0.12 * best_te, 0.15 * best_ramp),
        bounds=((0.05, 3.0), (0.05, 1.5)),
        max_iter=60,
        tol=1e-4,
    )
    return te_opt, ramp_opt, rmse_opt


def calibrate_dataset(dataset: SiteDataset) -> CalibrationResult:
    """Fit ``H``, ``Te``, ``ramp_up``, and miner ``latency`` from a ``SiteDataset``."""
    base_site = dataset.base_site_params()
    aux_kw = _infer_aux_kw(dataset)
    h_fit, h_windows = fit_inertia_h(dataset, aux_kw=aux_kw)
    latency_fit, curtail_events = fit_miner_latency(dataset)
    te_fit, ramp_fit, gov_rmse = fit_governor_params(dataset, base_site)

    calibrated_site = replace(
        base_site,
        H=round(h_fit, 4),
        Te=round(te_fit, 4),
        ramp_up=round(ramp_fit, 4),
        aux_kw=round(aux_kw, 2),
    )

    notes: list[str] = []
    if dataset.is_synthetic:
        notes.append(
            "Input trace is synthetic (synthetic model, indicative parameters). "
            "Do not use as field protection settings."
        )
    if h_windows == 0:
        notes.append("No high-SNR frequency disturbance windows found; H kept at default.")
    if curtail_events == 0:
        notes.append("No curtail command events detected; miner release latency kept at default.")
    if dataset.median_dt_s > 0.105:
        notes.append(
            f"Median sampling interval ({dataset.median_dt_s * 1000:.0f} ms) exceeds "
            "the recommended 20-100 ms range; dynamic accuracy may degrade."
        )

    return CalibrationResult(
        site_params=calibrated_site,
        miner_latency_s=round(latency_fit, 4),
        h_fit_s=round(h_fit, 4),
        te_fit_s=round(te_fit, 4),
        ramp_up_fit_pu_s=round(ramp_fit, 4),
        aux_kw_used=round(aux_kw, 2),
        governor_rmse_kw=round(gov_rmse, 3),
        h_windows_used=h_windows,
        curtail_events_used=curtail_events,
        is_synthetic=dataset.is_synthetic,
        data_label=dataset.data_label,
        sample_dt_ms=round(dataset.median_dt_s * 1000.0, 2),
        duration_s=round(dataset.duration_s, 2),
        notes=tuple(notes),
    )
