"""CLI for staged site commissioning acceptance tests and signature verification.

Examples:
  python -m app.commissioning.cli run --site-name "Demo" --operator "Ali" --out-dir ./comm-out
  python -m app.commissioning.cli verify ./comm-out/commissioning-report.json --signing-key secret
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from app.commissioning.report import (
    sign_report,
    verify_signed_report,
    write_commissioning_reports,
)
from app.commissioning.runner import run_commissioning_suite


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser with ``run`` and ``verify`` subcommands."""
    parser = argparse.ArgumentParser(
        description="Mithra commissioning CLI (HITL acceptance tests + signed report)."
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    run_p = sub.add_parser("run", help="Run staged commissioning acceptance tests.")
    run_p.add_argument("--site-name", default="Reference Island Site")
    run_p.add_argument("--operator", default="Commissioning Operator")
    run_p.add_argument(
        "--protection-engineer",
        default="Unassigned (required before field run)",
    )
    run_p.add_argument("--mode", choices=("sim", "modbus"), default="sim")
    run_p.add_argument("--stage", choices=("50pct", "100pct", "both"), default="both")
    run_p.add_argument("--bess-kw", type=float, default=500.0)
    run_p.add_argument("--out-dir", type=Path, default=Path("commissioning-out"))
    run_p.add_argument(
        "--signing-key",
        default=None,
        help="Optional HMAC-SHA256 signing key (or MITHRA_SIGNING_KEY env var).",
    )
    run_p.add_argument(
        "--yes",
        action="store_true",
        help="Non-interactive rehearsal mode (skips per-test confirmation prompt).",
    )

    ver_p = sub.add_parser("verify", help="Verify a signed commissioning-report.json file.")
    ver_p.add_argument("report_path", type=Path)
    ver_p.add_argument("--signing-key", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Execute ``run`` or ``verify`` subcommand."""
    args = build_parser().parse_args(argv)
    if args.subcommand == "verify":
        key = args.signing_key or os.environ.get("MITHRA_SIGNING_KEY")
        data = json.loads(args.report_path.read_text(encoding="utf-8"))
        ok, reason = verify_signed_report(data, signing_key=key)
        print(f"[{'VALID' if ok else 'INVALID'}] {reason}")
        return 0 if ok else 1

    key = args.signing_key or os.environ.get("MITHRA_SIGNING_KEY")
    run = run_commissioning_suite(
        site_name=args.site_name,
        operator=args.operator,
        protection_engineer=args.protection_engineer,
        mode=args.mode,
        stage_mode=args.stage,
        bess_kw=args.bess_kw,
        auto_approve=args.yes,
    )
    signed = sign_report(run, signing_key=key, signed_by=args.operator)
    json_path, html_path, pdf_path = write_commissioning_reports(signed, args.out_dir)
    print(f"Overall : {run.overall_status} ({run.provenance})")
    print(f"Signed  : {signed['signature']['algorithm']} {signed['signature']['sha256'][:16]}...")
    print(f"JSON    : {json_path}")
    print(f"HTML    : {html_path}")
    print(f"PDF     : {pdf_path}")
    return 0 if run.overall_status == "PASS" else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
