"""Study runner and HTML / PDF report generator (pure Python stdlib).

Re-runs the three standard disturbance events (genset trip, AI training swings,
fuel-gas sag) through ``app.sim.plant.simulate`` using calibrated site
parameters, evaluates them against the hard acceptance criteria in
``docs/AI-TIER-REFERENCE.md``, and writes self-contained HTML (with inline SVG
frequency traces) and PDF reports.

Every output produced from synthetic data carries the explicit banner
``synthetic model, indicative parameters`` per Mithra guardrails.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from app.sim.plant import SimResult, simulate
from app.study.calibrate import CalibrationResult, calibrate_dataset
from app.study.ingest import SYNTHETIC_LABEL, SiteDataset


@dataclass(frozen=True)
class EventEvaluation:
    """One simulated scenario scored against AI-TIER-REFERENCE.md criteria."""

    key: str
    title: str
    event: str
    arch: str
    bess_kw: float
    passed: bool
    criterion: str
    result: SimResult


@dataclass(frozen=True)
class StudyReport:
    """Complete readiness study result ready for HTML/PDF rendering."""

    site_name: str
    calibration: CalibrationResult
    evaluations: tuple[EventEvaluation, ...]
    bess_recommended_kw: float


def _evaluate_trip(res: SimResult) -> tuple[bool, str]:
    """Trip hard criteria: bus survives, nadir >= 57.0 Hz, peak < 66.0 Hz."""
    passed = res.survived and res.nadir >= 57.0 and res.peak < 66.0
    return passed, "Survived, nadir >= 57.0 Hz, no 81O trip (< 66.0 Hz)"


def _evaluate_gpu(res: SimResult) -> tuple[bool, str]:
    """AI swing hard criteria: survived, Hz > 59.3 Hz (no 81U pickup) and 59.7-60.3 Hz."""
    passed = res.survived and res.nadir >= 59.7 and res.peak <= 60.3
    return passed, "Survived, 59.7 <= Hz <= 60.3 (no 81U pickup / no miner hold)"


def _evaluate_gas(res: SimResult) -> tuple[bool, str]:
    """Fuel sag hard criteria: survived, Hz inside +/- 0.3 Hz of nominal."""
    passed = res.survived and res.nadir >= 59.7 and res.peak <= 60.3
    return passed, "Survived, Hz within 59.7-60.3 Hz (+/- 0.3 Hz)"


def run_study(
    dataset: SiteDataset,
    *,
    bess_kw: float | None = None,
) -> StudyReport:
    """Calibrate ``dataset`` and re-run the three disturbance events."""
    cal = calibrate_dataset(dataset)
    site = cal.site_params
    lat = cal.miner_latency_s
    bess_target = float(bess_kw if bess_kw is not None else dataset.bess_kw_rating)
    if bess_target <= 0.0:
        bess_target = 500.0

    cases = [
        ("trip_legacy", "1a. Genset trip — Legacy 10 s, no BESS", "trip", "today", 0.0),
        (
            "trip_twospeed",
            f"1b. Genset trip — 81U relay + 1 s Mithra + {bess_target:.0f} kW BESS",
            "trip",
            "twospeed",
            bess_target,
        ),
        ("gpu_nobess", "2a. AI swings (30-100%) — No BESS", "gpu", "fast", 0.0),
        (
            "gpu_bess",
            f"2b. AI swings (30-100%) — 81U + 1 s Mithra + {bess_target:.0f} kW BESS",
            "gpu",
            "twospeed",
            bess_target,
        ),
        ("gas_legacy", "3a. Fuel-gas sag — Legacy 10 s, no BESS", "gas", "today", 0.0),
        ("gas_target", "3b. Fuel-gas sag — 1 s target policy, no BESS", "gas", "fast", 0.0),
        (
            "gas_bess",
            f"3c. Fuel-gas sag — 81U + 1 s Mithra + {bess_target:.0f} kW BESS",
            "gas",
            "twospeed",
            bess_target,
        ),
    ]

    evals: list[EventEvaluation] = []
    for key, title, ev, arch, bkw in cases:
        res = simulate(event=ev, arch=arch, bess_kw=bkw, latency=lat, site=site)
        if ev == "trip":
            passed, crit = _evaluate_trip(res)
        elif ev == "gpu":
            passed, crit = _evaluate_gpu(res)
        else:
            passed, crit = _evaluate_gas(res)
        evals.append(
            EventEvaluation(
                key=key,
                title=title,
                event=ev,
                arch=arch,
                bess_kw=bkw,
                passed=passed,
                criterion=crit,
                result=res,
            )
        )

    # Recommend minimum BESS (in 100 kW steps) where two-speed trip + AI swing both pass.
    recommended = bess_target
    for cand in (300.0, 400.0, 500.0, 600.0, 700.0, 800.0, 1000.0):
        r_trip = simulate(event="trip", arch="twospeed", bess_kw=cand, latency=lat, site=site)
        r_gpu = simulate(event="gpu", arch="twospeed", bess_kw=cand, latency=lat, site=site)
        if _evaluate_trip(r_trip)[0] and _evaluate_gpu(r_gpu)[0]:
            recommended = cand
            break

    return StudyReport(
        site_name=dataset.site_name,
        calibration=cal,
        evaluations=tuple(evals),
        bess_recommended_kw=recommended,
    )


def _svg_frequency_chart(
    title: str,
    series: Sequence[tuple[str, str, SimResult]],
    *,
    width: int = 680,
    height: int = 210,
) -> str:
    """Render a self-contained SVG frequency comparison plot."""
    pad_l, pad_r, pad_t, pad_b = 52, 18, 28, 30
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    all_t = [row.t for _, _, r in series for row in r.rows]
    t_max = max(all_t) if all_t else 1.0
    f_min, f_max = 53.5, 62.5

    def sx(t_val: float) -> float:
        return pad_l + (t_val / max(1e-6, t_max)) * plot_w

    def sy(f_val: float) -> float:
        clamped = max(f_min, min(f_max, f_val))
        return pad_t + (1.0 - (clamped - f_min) / (f_max - f_min)) * plot_h

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" style="background:#0f172a;border-radius:8px;">',
        f'<text x="{pad_l}" y="18" fill="#e2e8f0" font-family="sans-serif" '
        f'font-size="12" font-weight="600">{html.escape(title)}</text>',
    ]

    # Reference frequency grid lines (60 Hz nominal, 59.3 Hz 81U, 57.0 Hz hard floor)
    for hz, label, color, dash in (
        (60.0, "60.0 Hz", "#475569", ""),
        (59.3, "59.3 (81U)", "#f59e0b", "4,4"),
        (57.0, "57.0 floor", "#ef4444", "4,4"),
    ):
        y = sy(hz)
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        lines.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
            f'stroke="{color}" stroke-width="1"{dash_attr}/>'
        )
        lines.append(
            f'<text x="{pad_l - 6}" y="{y + 3:.1f}" fill="#94a3b8" text-anchor="end" '
            f'font-family="monospace" font-size="9">{hz:.1f}</text>'
        )

    for idx, (label, color, res) in enumerate(series):
        stride = max(1, len(res.rows) // 250)
        pts = [
            f"{sx(row.t):.1f},{sy(row.f if row.f > 0 else f_min):.1f}"
            for row in res.rows[::stride]
        ]
        if pts:
            lines.append(
                f'<polyline fill="none" stroke="{color}" stroke-width="2" '
                f'points="{" ".join(pts)}"/>'
            )
        lx = pad_l + 10 + idx * 210
        ly = height - 10
        lines.append(
            f'<rect x="{lx}" y="{ly - 8}" width="10" height="3" fill="{color}"/>'
            f'<text x="{lx + 14}" y="{ly - 4}" fill="#cbd5e1" font-family="sans-serif" '
            f'font-size="10">{html.escape(label)}</text>'
        )

    lines.append("</svg>")
    return "\n".join(lines)


def render_html_report(report: StudyReport) -> str:
    """Render a self-contained HTML engineering readiness study report."""
    cal = report.calibration
    site = cal.site_params
    ev_by_key = {e.key: e for e in report.evaluations}

    banner_bg = "#78350f" if cal.is_synthetic else "#064e3b"
    banner_text = (
        f"PROVENANCE NOTICE: {SYNTHETIC_LABEL.upper()} — "
        "All figures below come from synthetic traces, not site recordings."
        if cal.is_synthetic
        else f"PROVENANCE: {cal.data_label} — Verify all protection settings "
        "with the host's protection engineer before commissioning."
    )

    trip_svg = _svg_frequency_chart(
        "Event 1: Genset Trip (1 of N units lost)",
        [
            ("Legacy 10 s, 0 kW BESS", "#ef4444", ev_by_key["trip_legacy"].result),
            ("81U + 1 s + BESS", "#22c55e", ev_by_key["trip_twospeed"].result),
        ],
    )
    gpu_svg = _svg_frequency_chart(
        "Event 2: AI Training Load Swings (30% <-> 100%)",
        [
            ("No BESS", "#f59e0b", ev_by_key["gpu_nobess"].result),
            ("81U + 1 s + BESS", "#38bdf8", ev_by_key["gpu_bess"].result),
        ],
    )
    gas_svg = _svg_frequency_chart(
        "Event 3: Fuel-Gas Sag (3.0 -> 1.8 MW over 60 s)",
        [
            ("Legacy 10 s", "#ef4444", ev_by_key["gas_legacy"].result),
            ("1 s target policy", "#22c55e", ev_by_key["gas_target"].result),
        ],
    )

    rows_html = []
    for ev in report.evaluations:
        r = ev.result
        badge = (
            '<span style="color:#4ade80;font-weight:700;">PASS</span>'
            if ev.passed
            else '<span style="color:#f87171;font-weight:700;">FAIL</span>'
        )
        status = "Survived" if r.survived else f"Lost @ {r.collapsed:.2f} s"
        rows_html.append(
            f"<tr><td>{html.escape(ev.title)}</td>"
            f"<td>{status}</td>"
            f"<td>{r.nadir:.2f} Hz</td>"
            f"<td>{r.peak:.2f} Hz</td>"
            f"<td>{r.bess_kwh_out:.2f} kWh</td>"
            f"<td>{badge}</td></tr>"
        )

    notes_html = "".join(f"<li>{html.escape(n)}</li>" for n in cal.notes)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>Mithra AI-Tier Readiness Study — {html.escape(report.site_name)}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background:#020617;
           color:#e2e8f0; margin:0; padding:32px; line-height:1.5; }}
    .wrap {{ max-width:860px; margin:0 auto; }}
    .banner {{ background:{banner_bg}; color:#fef3c7; padding:12px 16px;
              border-radius:8px; font-size:13px; font-weight:600; margin-bottom:24px; }}
    h1 {{ margin:0 0 4px 0; font-size:24px; }}
    h2 {{ margin:28px 0 10px 0; font-size:17px; border-bottom:1px solid #1e293b;
         padding-bottom:6px; color:#93c5fd; }}
    .meta {{ color:#94a3b8; font-size:13px; margin-bottom:20px; }}
    table {{ width:100%; border-collapse:collapse; margin:12px 0; font-size:13px; }}
    th, td {{ border:1px solid #1e293b; padding:8px 10px; text-align:left; }}
    th {{ background:#0f172a; color:#cbd5e1; }}
    .charts {{ display:flex; flex-direction:column; gap:16px; margin-top:12px; }}
    .foot {{ margin-top:28px; padding-top:12px; border-top:1px solid #1e293b;
            color:#94a3b8; font-size:12px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="banner">{html.escape(banner_text)}</div>
    <h1>Mithra AI-Tier Readiness Study</h1>
    <div class="meta">
      Site: <strong>{html.escape(report.site_name)}</strong> &middot;
      Provenance: <strong>{html.escape(cal.data_label)}</strong> &middot;
      Recording: {cal.duration_s:.1f} s at {cal.sample_dt_ms:.1f} ms median step
    </div>

    <h2>1. Calibrated Site Parameters ({html.escape(cal.data_label)})</h2>
    <table>
      <thead><tr><th>Parameter</th><th>Fitted Value</th><th>Details</th></tr></thead>
      <tbody>
        <tr><td>Inertia constant (H)</td><td>{cal.h_fit_s:.3f} s</td>
            <td>Fitted from {cal.h_windows_used} high-SNR disturbance windows</td></tr>
        <tr><td>Engine / governor lag (Te)</td><td>{cal.te_fit_s:.3f} s</td>
            <td>Governor-ODE replay RMSE: {cal.governor_rmse_kw:.2f} kW</td></tr>
        <tr><td>Load acceptance (ramp_up)</td><td>{cal.ramp_up_fit_pu_s:.3f} pu/s</td>
            <td>Max lean-burn loading rate per genset ({site.rated_kw:.0f} kW rated)</td></tr>
        <tr><td>Miner release latency</td><td>{cal.miner_latency_s:.3f} s</td>
            <td>Measured across {cal.curtail_events_used} curtail command event(s)</td></tr>
        <tr><td>Estimated priority aux</td><td>{cal.aux_kw_used:.1f} kW</td>
            <td>GPU tier nameplate: {site.gpu_kw:.0f} kW; miners: {site.miners}</td></tr>
        <tr><td>Recommended grid-forming BESS</td><td>{report.bess_recommended_kw:.0f} kW</td>
            <td>Minimum BESS with 81U stage-1 relay meeting trip + AI swing criteria</td></tr>
      </tbody>
    </table>

    <h2>2. Disturbance Event Re-Runs (app/sim/plant.py)</h2>
    <table>
      <thead>
        <tr>
          <th>Scenario</th><th>Outcome</th><th>Nadir</th><th>Peak</th>
          <th>BESS Out</th><th>Status</th>
        </tr>
      </thead>
      <tbody>{"".join(rows_html)}</tbody>
    </table>

    <h2>3. Frequency Response Traces</h2>
    <div class="charts">
      {trip_svg}
      {gpu_svg}
      {gas_svg}
    </div>

    <h2>4. Protection Ownership &amp; Engineering Notes</h2>
    <p>
      <strong>Mithra is supervisory only (1 s+ loop).</strong> Fast protection —
      genset 81U/O &amp; 32R trips, 81U stage-1/2 relay on the miner feeder, and
      grid-forming BESS droop — belongs to hardware and the host&apos;s protection
      engineer. GPU power caps are used strictly as pre-job ramps, never as protection.
    </p>
    <ul>{notes_html}</ul>

    <div class="foot">
      Generated by Mithra Study Engine (app/study/report.py) &middot;
      Data status: {html.escape(cal.data_label)}.
    </div>
  </div>
</body>
</html>
"""


def _pdf_escape(text: str) -> str:
    """Escape a string for PDF literal string objects ``(...)`` (Latin-1 safe)."""
    safe = text.encode("latin-1", "replace").decode("latin-1")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def render_pdf_report(report: StudyReport) -> bytes:
    """Generate a valid, dependency-free PDF 1.4 summary study report."""
    cal = report.calibration
    site = cal.site_params

    lines: list[tuple[str, int, str]] = [
        ("F2", 16, f"Mithra AI-Tier Readiness Study - {report.site_name}"),
        ("F2", 10, f"PROVENANCE: {cal.data_label.upper()}"),
        (
            "F1",
            9,
            f"Recording: {cal.duration_s:.1f} s | Median step: {cal.sample_dt_ms:.1f} ms | "
            f"Gensets: {site.gensets} x {site.rated_kw:.0f} kW @ {site.f0:.0f} Hz",
        ),
        ("F1", 9, ""),
        ("F2", 12, "1. Calibrated Dynamic Parameters"),
        (
            "F1",
            10,
            f"  Inertia constant H           : {cal.h_fit_s:.3f} s "
            f"({cal.h_windows_used} windows)",
        ),
        (
            "F1",
            10,
            f"  Engine / governor lag Te     : {cal.te_fit_s:.3f} s "
            f"(ODE RMSE {cal.governor_rmse_kw:.2f} kW)",
        ),
        ("F1", 10, f"  Load acceptance (ramp_up)    : {cal.ramp_up_fit_pu_s:.3f} pu/s"),
        (
            "F1",
            10,
            f"  Miner release latency        : {cal.miner_latency_s:.3f} s "
            f"({cal.curtail_events_used} events)",
        ),
        (
            "F1",
            10,
            f"  Priority load (GPU + aux)    : {site.gpu_kw:.0f} + {cal.aux_kw_used:.0f} kW",
        ),
        ("F1", 10, f"  Recommended BESS (with 81U)  : {report.bess_recommended_kw:.0f} kW"),
        ("F1", 9, ""),
        ("F2", 12, "2. Disturbance Re-Runs (app/sim/plant.py)"),
    ]
    for ev in report.evaluations:
        r = ev.result
        verdict = "PASS" if ev.passed else "FAIL"
        outcome = "OK" if r.survived else f"LOST@{r.collapsed:.2f}s"
        lines.append(
            (
                "F1",
                9,
                f"  [{verdict}] {ev.title}: {outcome} | nadir {r.nadir:.2f} Hz, "
                f"peak {r.peak:.2f} Hz, BESS {r.bess_kwh_out:.2f} kWh",
            )
        )

    lines.extend(
        [
            ("F1", 9, ""),
            ("F2", 12, "3. Safety Boundaries & Caveats"),
            ("F1", 9, "  - Mithra is supervisory only (1 s+ loop). Fast protection (genset"),
            ("F1", 9, "    controllers, 81U relays, grid-forming BESS) belongs to hardware."),
            ("F1", 9, "  - GPU power caps are pre-job ramps only, never protection."),
            ("F1", 9, f"  - Provenance: {cal.data_label}."),
        ]
    )
    for note in cal.notes:
        lines.append(("F1", 9, f"  - {note[:92]}"))

    stream_cmds = ["BT", "50 750 Td"]
    y_cursor = 750
    for font, size, text in lines:
        if y_cursor < 60:
            break
        stream_cmds.append(f"/{font} {size} Tf")
        stream_cmds.append(f"({_pdf_escape(text)}) Tj")
        step = size + 5
        stream_cmds.append(f"0 -{step} Td")
        y_cursor -= step
    stream_cmds.append("ET")
    stream_bytes = ("\n".join(stream_cmds) + "\n").encode("latin-1")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>\nendobj\n",
        (
            f"6 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"endstream\nendobj\n"
        ),
    ]

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(buf)


def write_study_reports(
    report: StudyReport,
    out_dir: str | Path,
    *,
    stem: str = "mithra-study-report",
) -> tuple[Path, Path]:
    """Write both HTML and PDF study reports into ``out_dir``."""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    html_path = target_dir / f"{stem}.html"
    pdf_path = target_dir / f"{stem}.pdf"
    html_path.write_text(render_html_report(report), encoding="utf-8")
    pdf_path.write_bytes(render_pdf_report(report))
    return html_path, pdf_path
