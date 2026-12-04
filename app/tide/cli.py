"""Command-line interface for Tide replay proofs.

Usage::

    python -m app.tide.cli replay --out-dir ../output/tide-replay
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Optional

from app.tide.dispatcher import DispatchConfig
from app.tide.replay import run_tide_replay, write_replay_artifacts


def main(argv: Optional[list[str]] = None) -> int:
    """Run Tide CLI commands."""
    parser = argparse.ArgumentParser(
        prog="python -m app.tide.cli",
        description="Mithra Tide — power-following batch-inference replay & proof CLI.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    rep = sub.add_parser(
        "replay",
        help="Replay synthetic islanded-bus batch inference scenarios on app/sim/plant.py.",
    )
    rep.add_argument("--out-dir", default="tide-replay-out", help="Output report directory.")
    rep.add_argument("--hashprice", type=float, default=25.57, help="USD/PH/day (indicative).")
    rep.add_argument("--fleet-j-th", type=float, default=13.5, help="Miner efficiency J/TH.")
    rep.add_argument("--token-price", type=float, default=0.135, help="Batch USD per 1M tokens.")
    rep.add_argument("--j-per-token", type=float, default=0.08, help="GPU Joules per token.")

    args = parser.parse_args(argv)
    if args.cmd == "replay":
        cfg = DispatchConfig(
            hashprice_usd_ph_day=args.hashprice,
            fleet_j_per_th=args.fleet_j_th,
            token_price_usd_per_m=args.token_price,
        )
        report = run_tide_replay(dispatch_cfg=cfg, joules_per_token=args.j_per_token)
        json_p, html_p = write_replay_artifacts(report, Path(args.out_dir))
        print(f"Provenance: {report.provenance}")
        for s in report.scenarios:
            print(
                f"  - {s.name}: survived={s.survived} "
                f"nadir={s.freq_nadir_hz:.2f}Hz peak={s.freq_peak_hz:.2f}Hz "
                f"tok/kWh={s.tokens_per_kwh / 1e6:.1f}M 24h={s.batch_completion_pct:.0f}%"
            )
        print(f"Wrote {json_p} and {html_p}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
