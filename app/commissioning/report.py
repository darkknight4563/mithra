"""Signed commissioning test reports (JSON, HTML, PDF) and tamper verification.

Computes a canonical JSON SHA-256 digest and optional HMAC-SHA256 signature
(stdlib ``hashlib`` + ``hmac`` — zero external dependencies) so commissioning
reports are tamper-evident and verifiable via ``verify_signed_report``.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from app.commissioning.runner import CommissioningRun


def canonical_json_bytes(payload: dict) -> bytes:
    """Serialize ``payload`` into deterministic canonical UTF-8 JSON bytes."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_report(
    run: CommissioningRun,
    *,
    signing_key: Optional[str] = None,
    signed_by: Optional[str] = None,
) -> dict:
    """Wrap ``run`` into a signed commissioning report envelope."""
    payload = run.to_payload()
    raw = canonical_json_bytes(payload)
    digest = hashlib.sha256(raw).hexdigest()
    key = (signing_key or "").strip()
    sig: dict = {
        "algorithm": "HMAC-SHA256" if key else "SHA-256",
        "sha256": digest,
        "signedBy": signed_by or run.operator,
        "signedAt": datetime.now(timezone.utc).isoformat(),
    }
    if key:
        sig["hmacSha256"] = hmac.new(key.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return {"payload": payload, "signature": sig}


def verify_signed_report(
    report: dict,
    *,
    signing_key: Optional[str] = None,
) -> tuple[bool, str]:
    """Verify SHA-256 digest (and HMAC-SHA256 when signed/keyed).

    Returns ``(ok, reason)``.
    """
    if not isinstance(report, dict) or "payload" not in report or "signature" not in report:
        return False, "missing payload or signature block"
    payload = report["payload"]
    sig = report["signature"]
    if not isinstance(payload, dict) or not isinstance(sig, dict):
        return False, "malformed payload or signature block"

    raw = canonical_json_bytes(payload)
    expected_sha = hashlib.sha256(raw).hexdigest()
    recorded_sha = str(sig.get("sha256", ""))
    if not hmac.compare_digest(expected_sha, recorded_sha):
        return False, "SHA-256 payload digest mismatch (report tampered)"

    algo = sig.get("algorithm", "SHA-256")
    if algo == "HMAC-SHA256":
        if not signing_key:
            return False, "HMAC-SHA256 report requires signing_key to verify authenticity"
        expected_mac = hmac.new(signing_key.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        recorded_mac = str(sig.get("hmacSha256", ""))
        if not hmac.compare_digest(expected_mac, recorded_mac):
            return False, "HMAC-SHA256 signature mismatch (wrong key or tampered)"
        return True, "valid HMAC-SHA256 signature and SHA-256 digest"

    if signing_key:
        return False, "report is SHA-256 only (not HMAC-SHA256 signed)"
    return True, "valid SHA-256 payload digest"


def render_commissioning_html(signed_report: dict) -> str:
    """Render a printable HTML commissioning certificate with signature block."""
    p = signed_report["payload"]
    sig = signed_report["signature"]
    rows = []
    for t in p["tests"]:
        st = t["status"]
        color = "#4ade80" if st == "PASS" else ("#f87171" if st == "FAIL" else "#fbbf24")
        obs = (
            f"{t['nadirHz']} / {t['peakHz']} Hz"
            if t["nadirHz"] is not None
            else "-"
        )
        pred = (
            f"{t['modelPredictedNadirHz']} / {t['modelPredictedPeakHz']} Hz"
            if t["modelPredictedNadirHz"] is not None
            else "-"
        )
        rows.append(
            f"<tr><td>{html.escape(t['stage'])}</td>"
            f"<td>{html.escape(t['title'])}</td>"
            f"<td>{obs}</td><td>{pred}</td>"
            f"<td>{html.escape(t['criterion'])}</td>"
            f'<td style="color:{color};font-weight:700;">{html.escape(st)}</td></tr>'
        )

    hmac_line = (
        f"<div><strong>HMAC-SHA256:</strong> <code>{html.escape(sig['hmacSha256'])}</code></div>"
        if "hmacSha256" in sig
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>Mithra Commissioning Test Report — {html.escape(p['siteName'])}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; background:#020617; color:#e2e8f0;
           margin:0; padding:30px; line-height:1.45; }}
    .wrap {{ max-width:900px; margin:0 auto; }}
    .banner {{ background:#78350f; color:#fef3c7; padding:10px 14px; border-radius:8px;
              font-size:12.5px; font-weight:600; margin-bottom:20px; }}
    table {{ width:100%; border-collapse:collapse; margin:14px 0; font-size:13px; }}
    th, td {{ border:1px solid #1e293b; padding:8px; text-align:left; }}
    th {{ background:#0f172a; }}
    .sig {{ background:#0f172a; border:1px solid #334155; border-radius:8px;
           padding:12px 14px; font-family:monospace; font-size:12px; margin-top:18px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="banner">
      PROVENANCE: {html.escape(p['provenance'].upper())} &middot;
      Mode: {html.escape(p['mode'])} &middot;
      Supervisory commissioning only — fast protection belongs to hardware.
    </div>
    <h1>Mithra Site Acceptance Commissioning Report</h1>
    <p>
      <strong>Site:</strong> {html.escape(p['siteName'])} &middot;
      <strong>Overall:</strong> {html.escape(p['overallStatus'])} &middot;
      <strong>BESS:</strong> {p['bessKw']:.0f} kW<br/>
      <strong>Operator:</strong> {html.escape(p['operator'])} &middot;
      <strong>Protection Engineer:</strong> {html.escape(p['protectionEngineer'])} &middot;
      <strong>Confirmation:</strong> {html.escape(p['operatorConfirmation'])}
    </p>
    <table>
      <thead>
        <tr>
          <th>Stage</th><th>Test</th><th>Observed Nadir/Peak</th>
          <th>Model Prediction</th><th>Hard Pass Criteria</th><th>Status</th>
        </tr>
      </thead>
      <tbody>{"".join(rows)}</tbody>
    </table>
    <div class="sig">
      <div><strong>Algorithm:</strong> {html.escape(sig['algorithm'])}</div>
      <div><strong>SHA-256:</strong> <code>{html.escape(sig['sha256'])}</code></div>
      {hmac_line}
      <div><strong>Signed By:</strong> {html.escape(sig['signedBy'])}
           at {html.escape(sig['signedAt'])}</div>
    </div>
  </div>
</body>
</html>
"""


def _pdf_escape(text: str) -> str:
    safe = text.encode("latin-1", "replace").decode("latin-1")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def render_commissioning_pdf(signed_report: dict) -> bytes:
    """Render a valid, dependency-free PDF 1.4 commissioning test certificate."""
    p = signed_report["payload"]
    sig = signed_report["signature"]
    lines: list[tuple[str, int, str]] = [
        ("F2", 15, f"Mithra Commissioning Test Report - {p['siteName']}"),
        ("F2", 10, f"OVERALL: {p['overallStatus']} | PROVENANCE: {p['provenance'].upper()}"),
        (
            "F1",
            9,
            f"Mode: {p['mode']} | BESS: {p['bessKw']:.0f} kW | "
            f"Confirmation: {p['operatorConfirmation']}",
        ),
        (
            "F1",
            9,
            f"Operator: {p['operator']} | Protection Engineer: {p['protectionEngineer']}",
        ),
        ("F1", 9, f"Started: {p['startedAt']} | Completed: {p['completedAt']}"),
        ("F1", 9, ""),
        ("F2", 11, "Acceptance Test Results"),
    ]
    for t in p["tests"]:
        obs = (
            f"nadir {t['nadirHz']} / peak {t['peakHz']} Hz"
            if t["nadirHz"] is not None
            else "n/a"
        )
        lines.append(
            ("F1", 9, f"  [{t['status']}] {t['stage']} - {t['title']}: {obs}")
        )
    lines.extend(
        [
            ("F1", 9, ""),
            ("F2", 11, "Cryptographic Signature & Sign-Off"),
            ("F1", 9, f"  Algorithm : {sig['algorithm']}"),
            ("F1", 8, f"  SHA-256   : {sig['sha256']}"),
        ]
    )
    if "hmacSha256" in sig:
        lines.append(("F1", 8, f"  HMAC      : {sig['hmacSha256']}"))
    lines.extend(
        [
            ("F1", 9, f"  Signed By : {sig['signedBy']} ({sig['signedAt']})"),
            ("F1", 9, "  Safety    : Mithra is supervisory only; hardware owns fast protection."),
        ]
    )

    cmds = ["BT", "48 750 Td"]
    y = 750
    for font, size, text in lines:
        if y < 55:
            break
        cmds.append(f"/{font} {size} Tf")
        cmds.append(f"({_pdf_escape(text[:105])}) Tj")
        step = size + 5
        cmds.append(f"0 -{step} Td")
        y -= step
    cmds.append("ET")
    stream = ("\n".join(cmds) + "\n").encode("latin-1")

    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>\nendobj\n",
        (
            f"6 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"endstream\nendobj\n"
        ),
    ]
    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for obj in objs:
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


def write_commissioning_reports(
    signed_report: dict,
    out_dir: str | Path,
    *,
    stem: str = "commissioning-report",
) -> tuple[Path, Path, Path]:
    """Write signed JSON, HTML, and PDF commissioning reports into ``out_dir``."""
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    json_path = target / f"{stem}.json"
    html_path = target / f"{stem}.html"
    pdf_path = target / f"{stem}.pdf"
    json_path.write_text(json.dumps(signed_report, indent=2, sort_keys=True), encoding="utf-8")
    html_path.write_text(render_commissioning_html(signed_report), encoding="utf-8")
    pdf_path.write_bytes(render_commissioning_pdf(signed_report))
    return json_path, html_path, pdf_path
