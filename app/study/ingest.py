"""CSV / historian data ingestion and synthetic commissioning dataset generator.

Imports site recordings (bus Hz, per-genset kW at 20-100 ms, miner feeder kW,
curtail command timestamps, battery power/SOC, GPU power at >= 10 Hz, fuel
pressure) into a typed ``SiteDataset`` for calibration.

Also generates synthetic commissioning recordings from ``app.sim.plant`` so the
calibration pipeline can be round-trip verified without real hardware. Every
synthetic dataset is explicitly tagged ``is_synthetic=True``.
"""

from __future__ import annotations

import csv
import io
import random
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from app.sim.plant import SITE, IslandPlant, SiteParams

SYNTHETIC_LABEL = "synthetic model, indicative parameters"
SITE_DATA_LABEL = "calibrated from site data"


@dataclass(frozen=True)
class SiteSample:
    """One timestamped row from a site historian or high-rate recorder."""

    t: float  # elapsed seconds from start of recording
    bus_hz: float
    genset_kw: tuple[float, ...]  # per-genset electrical output (kW)
    miner_feeder_kw: float
    bess_kw: float = 0.0  # + discharging, - charging
    bess_soc_pct: Optional[float] = None
    gpu_kw: float = 0.0
    aux_kw: Optional[float] = None
    fuel_pressure_kpa: Optional[float] = None
    curtail_cmd_kw: Optional[float] = None

    @property
    def total_gen_kw(self) -> float:
        """Sum of per-genset electrical power (kW)."""
        return sum(self.genset_kw)


@dataclass(frozen=True)
class CurtailCommand:
    """Timestamped supervisory miner curtailment command."""

    t: float  # elapsed seconds matching SiteSample.t
    target_kw: float


@dataclass
class SiteDataset:
    """Structured site recording ready for calibration."""

    samples: list[SiteSample]
    curtail_commands: list[CurtailCommand] = field(default_factory=list)
    site_name: str = "Reference Island Site"
    is_synthetic: bool = True
    nominal_hz: float = 60.0
    rated_kw_per_genset: float = 1500.0
    miner_kw: float = 5.676
    miners: int = 230
    bess_kw_rating: float = 500.0
    bess_kwh: float = 1000.0
    gpu_rated_kw: float = 480.0
    aux_kw_nominal: float = 200.0

    @property
    def data_label(self) -> str:
        """Mandatory provenance label per Mithra guardrails."""
        return SYNTHETIC_LABEL if self.is_synthetic else SITE_DATA_LABEL

    @property
    def genset_count(self) -> int:
        """Number of genset channels in the recording."""
        return len(self.samples[0].genset_kw) if self.samples else 0

    @property
    def median_dt_s(self) -> float:
        """Median sampling interval in seconds."""
        if len(self.samples) < 2:
            return 0.0
        dts = sorted(
            self.samples[i + 1].t - self.samples[i].t
            for i in range(len(self.samples) - 1)
            if self.samples[i + 1].t > self.samples[i].t
        )
        if not dts:
            return 0.0
        return dts[len(dts) // 2]

    @property
    def duration_s(self) -> float:
        """Recording span in seconds."""
        if len(self.samples) < 2:
            return 0.0
        return self.samples[-1].t - self.samples[0].t

    def base_site_params(self) -> SiteParams:
        """Build a SiteParams skeleton populated with known nameplate metadata."""
        return SiteParams(
            f0=self.nominal_hz,
            gensets=max(1, self.genset_count),
            rated_kw=self.rated_kw_per_genset,
            gpu_kw=self.gpu_rated_kw,
            aux_kw=self.aux_kw_nominal,
            miner_kw=self.miner_kw,
            miners=self.miners,
            bess_kwh=self.bess_kwh,
        )


def _parse_time(raw: str, t0_iso: Optional[datetime]) -> tuple[float, Optional[datetime]]:
    """Parse either numeric seconds or an ISO-8601 timestamp into elapsed seconds."""
    text = raw.strip()
    try:
        return float(text), t0_iso
    except ValueError:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if t0_iso is None:
            return 0.0, dt
        return (dt - t0_iso).total_seconds(), t0_iso


def _opt_float(row: dict[str, str], keys: Sequence[str]) -> Optional[float]:
    """Return the first present, non-empty float value from ``keys``."""
    for key in keys:
        if key in row and row[key].strip() != "":
            return float(row[key])
    return None


def _find_genset_columns(headers: Sequence[str]) -> list[str]:
    """Identify per-genset kW columns in sorted numeric order."""
    candidates: list[tuple[int, str]] = []
    for h in headers:
        low = h.lower()
        for prefix in ("genset_", "gen_", "g"):
            if low.startswith(prefix) and low.endswith("_kw"):
                mid = low[len(prefix):-3]
                if mid.isdigit():
                    candidates.append((int(mid), h))
                    break
    candidates.sort(key=lambda item: item[0])
    return [h for _, h in candidates]


def load_curtail_commands_csv(
    path: str | Path, *, t0_iso: Optional[datetime] = None
) -> list[CurtailCommand]:
    """Load a standalone curtail command CSV (columns: t/timestamp, target_kw/command_kw)."""
    commands: list[CurtailCommand] = []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for raw_row in reader:
            row = {k.strip().lower(): (v or "") for k, v in raw_row.items() if k is not None}
            t_raw = row.get("t") or row.get("timestamp") or row.get("time_s")
            val = _opt_float(row, ("target_kw", "command_kw", "curtail_cmd_kw", "miners_cmd_kw"))
            if t_raw is None or val is None:
                continue
            t_sec, t0_iso = _parse_time(t_raw, t0_iso)
            commands.append(CurtailCommand(t=t_sec, target_kw=val))
    commands.sort(key=lambda c: c.t)
    return commands


def load_dataset_csv(
    path: str | Path,
    *,
    curtail_csv: Optional[str | Path] = None,
    site_name: str = "Imported Site Recording",
    is_synthetic: bool = True,
    nominal_hz: float = 60.0,
    rated_kw_per_genset: float = 1500.0,
    miner_kw: float = 5.676,
    miners: int = 230,
    bess_kw_rating: float = 500.0,
    bess_kwh: float = 1000.0,
    gpu_rated_kw: float = 480.0,
    aux_kw_nominal: float = 200.0,
) -> SiteDataset:
    """Import a CSV / historian export into a ``SiteDataset``."""
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        return parse_dataset_csv(
            handle.read(),
            curtail_csv=curtail_csv,
            site_name=site_name,
            is_synthetic=is_synthetic,
            nominal_hz=nominal_hz,
            rated_kw_per_genset=rated_kw_per_genset,
            miner_kw=miner_kw,
            miners=miners,
            bess_kw_rating=bess_kw_rating,
            bess_kwh=bess_kwh,
            gpu_rated_kw=gpu_rated_kw,
            aux_kw_nominal=aux_kw_nominal,
        )


def parse_dataset_csv(
    csv_text: str,
    *,
    curtail_csv: Optional[str | Path] = None,
    site_name: str = "Imported Site Recording",
    is_synthetic: bool = True,
    nominal_hz: float = 60.0,
    rated_kw_per_genset: float = 1500.0,
    miner_kw: float = 5.676,
    miners: int = 230,
    bess_kw_rating: float = 500.0,
    bess_kwh: float = 1000.0,
    gpu_rated_kw: float = 480.0,
    aux_kw_nominal: float = 200.0,
) -> SiteDataset:
    """Parse CSV text into a ``SiteDataset`` with flexible column aliases."""
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise ValueError("CSV input has no header row")

    lower_headers = [h.strip().lower() for h in reader.fieldnames if h is not None]
    genset_cols = _find_genset_columns(lower_headers)
    has_total_gen = any(k in lower_headers for k in ("gen_kw", "generator_kw", "total_gen_kw"))
    if not genset_cols and not has_total_gen:
        raise ValueError("CSV must contain per-genset columns (genset_1_kw, ...) or gen_kw")

    samples: list[SiteSample] = []
    inline_cmds: list[CurtailCommand] = []
    t0_iso: Optional[datetime] = None

    for raw_row in reader:
        row = {k.strip().lower(): (v or "") for k, v in raw_row.items() if k is not None}
        t_raw = row.get("t") or row.get("timestamp") or row.get("time_s") or row.get("time")
        hz = _opt_float(row, ("bus_hz", "hz", "frequency_hz", "freq_hz"))
        if t_raw is None or hz is None:
            continue
        t_sec, t0_iso = _parse_time(t_raw, t0_iso)

        if genset_cols:
            gen_tuple = tuple(float(row[c]) for c in genset_cols)
        else:
            total_gen = _opt_float(row, ("gen_kw", "generator_kw", "total_gen_kw")) or 0.0
            gen_tuple = (total_gen,)

        feeder = _opt_float(row, ("miner_feeder_kw", "feeder_kw", "miners_kw")) or 0.0
        bess_kw = _opt_float(row, ("bess_kw", "battery_kw", "pcs_kw")) or 0.0
        bess_soc = _opt_float(row, ("bess_soc_pct", "battery_soc_pct", "soc_pct"))
        gpu_kw = _opt_float(row, ("gpu_kw", "ai_kw", "gpu_power_kw")) or 0.0
        aux_kw = _opt_float(row, ("aux_kw", "priority_aux_kw"))
        fuel_p = _opt_float(row, ("fuel_pressure_kpa", "fuel_pressure", "gas_pressure_kpa"))
        cmd_kw = _opt_float(row, ("curtail_cmd_kw", "miners_cmd_kw", "curtail_target_kw"))
        if cmd_kw is not None:
            inline_cmds.append(CurtailCommand(t=t_sec, target_kw=cmd_kw))

        samples.append(
            SiteSample(
                t=t_sec,
                bus_hz=hz,
                genset_kw=gen_tuple,
                miner_feeder_kw=feeder,
                bess_kw=bess_kw,
                bess_soc_pct=bess_soc,
                gpu_kw=gpu_kw,
                aux_kw=aux_kw,
                fuel_pressure_kpa=fuel_p,
                curtail_cmd_kw=cmd_kw,
            )
        )

    if len(samples) < 5:
        raise ValueError(f"Too few valid rows in CSV ({len(samples)})")

    samples.sort(key=lambda s: s.t)
    commands = (
        load_curtail_commands_csv(curtail_csv, t0_iso=t0_iso)
        if curtail_csv is not None
        else inline_cmds
    )

    return SiteDataset(
        samples=samples,
        curtail_commands=commands,
        site_name=site_name,
        is_synthetic=is_synthetic,
        nominal_hz=nominal_hz,
        rated_kw_per_genset=rated_kw_per_genset,
        miner_kw=miner_kw,
        miners=miners,
        bess_kw_rating=bess_kw_rating,
        bess_kwh=bess_kwh,
        gpu_rated_kw=gpu_rated_kw,
        aux_kw_nominal=aux_kw_nominal,
    )


def save_dataset_csv(dataset: SiteDataset, path: str | Path) -> Path:
    """Write a ``SiteDataset`` to a standard CSV historian export."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    n_gen = dataset.genset_count
    cmd_by_t = {round(c.t, 4): c.target_kw for c in dataset.curtail_commands}

    headers = ["t", "bus_hz"] + [f"genset_{i + 1}_kw" for i in range(n_gen)] + [
        "miner_feeder_kw",
        "bess_kw",
        "bess_soc_pct",
        "gpu_kw",
        "aux_kw",
        "fuel_pressure_kpa",
        "curtail_cmd_kw",
    ]
    with out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        for s in dataset.samples:
            cmd = s.curtail_cmd_kw
            if cmd is None:
                cmd = cmd_by_t.get(round(s.t, 4))
            row: list[object] = [f"{s.t:.4f}", f"{s.bus_hz:.5f}"]
            row.extend(f"{p:.3f}" for p in s.genset_kw)
            row.extend(
                [
                    f"{s.miner_feeder_kw:.3f}",
                    f"{s.bess_kw:.3f}",
                    "" if s.bess_soc_pct is None else f"{s.bess_soc_pct:.2f}",
                    f"{s.gpu_kw:.3f}",
                    "" if s.aux_kw is None else f"{s.aux_kw:.3f}",
                    "" if s.fuel_pressure_kpa is None else f"{s.fuel_pressure_kpa:.2f}",
                    "" if cmd is None else f"{cmd:.3f}",
                ]
            )
            writer.writerow(row)
    return out


def generate_synthetic_dataset(
    site: SiteParams = SITE,
    *,
    latency: float = 3.0,
    bess_kw: float = 0.0,
    sample_dt_s: float = 0.02,
    physics_dt_s: float = 0.002,
    noise_hz: float = 0.0,
    noise_kw: float = 0.0,
    seed: int = 42,
    site_name: str = "Synthetic Reference Site",
) -> SiteDataset:
    """Generate a high-rate commissioning recording from ``app.sim.plant``.

    Excitation sequence (28 s total, designed to excite all four parameters):
      * 0-2 s   : steady baseline at nominal frequency
      * 2-10 s  : moderate AI GPU steps (0.3 <-> 1.0 of gpu_kw, 2 s half-period)
                  exciting inertia ``H`` and engine lag ``Te``
      * 10-16 s : miner curtail command (-450 kW) at t=10.0 s, exposing
                  command-to-meter release ``latency`` and unloading response
      * 18-28 s : large load-acceptance step (+700 kW on miners/load after boost
                  memory has decayed) exposing lean-burn ``ramp_up`` and ``H``
    """
    rng = random.Random(seed)
    start_miners = min(site.miner_full_kw, 0.55 * site.gensets * site.rated_kw)
    plant = IslandPlant(
        site,
        bess_kw=bess_kw,
        relay_enabled=False,
        initial_gpu_kw=0.3 * site.gpu_kw,
        initial_miners_kw=start_miners,
    )

    dur = 28.0
    steps = int(round(dur / physics_dt_s))
    sample_every = max(1, int(round(sample_dt_s / physics_dt_s)))
    curtail_t = 10.0
    curtail_drop = min(450.0, 0.45 * start_miners)
    curtail_target = max(0.0, start_miners - curtail_drop)
    curtail_sent = False
    curtail_cmds = [CurtailCommand(t=curtail_t, target_kw=curtail_target)]

    step_t = 18.0
    step_kw = min(540.0, 0.18 * site.gensets * site.rated_kw)
    samples: list[SiteSample] = []

    for k in range(steps + 1):
        t = k * physics_dt_s
        if not curtail_sent and t >= curtail_t:
            plant.command_miners(curtail_target, delay_s=latency, t=t)
            curtail_sent = True

        # GPU / priority excitation
        if t < 2.0:
            gpu = 0.3 * site.gpu_kw
        elif t < 10.0:
            gpu = site.gpu_kw if int((t - 2.0) // 2.0) % 2 == 0 else 0.3 * site.gpu_kw
        elif t < step_t:
            gpu = 0.3 * site.gpu_kw
        else:
            # Large upward load step to saturate lean-burn ramp_up cleanly.
            gpu = 0.3 * site.gpu_kw + step_kw

        avail = [site.rated_kw] * site.gensets
        plant.step(physics_dt_s, prio_kw=gpu + site.aux_kw, avail_kw=avail, t=t, t_event=2.0)

        if k % sample_every == 0:
            hz_val = plant.f + (rng.gauss(0.0, noise_hz) if noise_hz > 0 else 0.0)
            gen_vals = tuple(
                max(0.0, p + (rng.gauss(0.0, noise_kw) if noise_kw > 0 else 0.0))
                for p in plant.Pm
            )
            feeder_val = max(
                0.0,
                plant.miners_act + (rng.gauss(0.0, noise_kw) if noise_kw > 0 else 0.0),
            )
            bess_val = plant.Pb + (rng.gauss(0.0, noise_kw * 0.5) if noise_kw > 0 else 0.0)
            gpu_val = max(0.0, gpu + (rng.gauss(0.0, noise_kw * 0.5) if noise_kw > 0 else 0.0))
            cmd_val = curtail_target if abs(t - curtail_t) < 0.5 * sample_dt_s else None
            samples.append(
                SiteSample(
                    t=round(t, 4),
                    bus_hz=hz_val,
                    genset_kw=gen_vals,
                    miner_feeder_kw=feeder_val,
                    bess_kw=bess_val,
                    bess_soc_pct=plant.bess_soc_pct,
                    gpu_kw=gpu_val,
                    aux_kw=site.aux_kw,
                    fuel_pressure_kpa=420.0,
                    curtail_cmd_kw=cmd_val,
                )
            )

    return SiteDataset(
        samples=samples,
        curtail_commands=curtail_cmds,
        site_name=site_name,
        is_synthetic=True,
        nominal_hz=site.f0,
        rated_kw_per_genset=site.rated_kw,
        miner_kw=site.miner_kw,
        miners=site.miners,
        bess_kw_rating=bess_kw if bess_kw > 0 else 500.0,
        bess_kwh=site.bess_kwh,
        gpu_rated_kw=site.gpu_kw,
        aux_kw_nominal=site.aux_kw,
    )
