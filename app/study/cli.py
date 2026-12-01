"""CLI entry point for the Mithra readiness study engine.

Usage examples:
  python -m app.study.cli --synthetic --out-dir ./study-out
  python -m app.study.cli --csv site_trace.csv --out-dir ./study-out --site-data
"""

from __future__ import annotations

import argparse
from pathlib import Path

from app.study.ingest import generate_synthetic_dataset, load_dataset_csv, save_dataset_csv
from app.study.report import run_study, write_study_reports


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the study CLI."""
    parser = argparse.ArgumentParser(
        description="Mithra AI-tier readiness study calibration and report generator."
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--csv", type=Path, help="Path to historian CSV recording.")
    src.add_argument(
        "--synthetic",
        action="store_true",
        help="Generate a synthetic sample recording from app.sim.plant and run the study.",
    )
    parser.add_argument("--curtail-csv", type=Path, default=None, help="Optional curtail log CSV.")
    parser.add_argument("--site-name", default="Reference Island Site", help="Site display name.")
    parser.add_argument(
        "--site-data",
        action="store_true",
        help="Mark imported CSV as real site data (default: synthetic label).",
    )
    parser.add_argument("--bess-kw", type=float, default=500.0, help="Target BESS rating (kW).")
    parser.add_argument("--out-dir", type=Path, default=Path("study-out"), help="Output folder.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run calibration and emit HTML + PDF study reports."""
    args = build_parser().parse_args(argv)
    if args.synthetic:
        dataset = generate_synthetic_dataset(site_name=args.site_name)
        save_dataset_csv(dataset, args.out_dir / "sample-synthetic-recording.csv")
    else:
        dataset = load_dataset_csv(
            args.csv,
            curtail_csv=args.curtail_csv,
            site_name=args.site_name,
            is_synthetic=not args.site_data,
            bess_kw_rating=args.bess_kw,
        )

    study = run_study(dataset, bess_kw=args.bess_kw)
    html_path, pdf_path = write_study_reports(study, args.out_dir)
    cal = study.calibration
    print(f"Provenance : {cal.data_label}")
    print(
        f"Fitted     : H={cal.h_fit_s:.3f} s, Te={cal.te_fit_s:.3f} s, "
        f"ramp_up={cal.ramp_up_fit_pu_s:.3f} pu/s, latency={cal.miner_latency_s:.3f} s"
    )
    print(f"HTML report: {html_path}")
    print(f"PDF report : {pdf_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
