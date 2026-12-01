"""Tests for the commissioning CLI, human-in-the-loop stop, and signed reports (Task 11)."""

from __future__ import annotations

import copy
import json

from app.commissioning.cli import main as comm_cli_main
from app.commissioning.report import (
    render_commissioning_html,
    render_commissioning_pdf,
    sign_report,
    verify_signed_report,
)
from app.commissioning.runner import run_commissioning_suite
from app.study.ingest import SYNTHETIC_LABEL


def test_staged_commissioning_suite_passes_50pct_and_100pct_in_sim():
    """All three tests pass at both 50% and 100% load with model predictions recorded."""
    run = run_commissioning_suite(
        site_name="Test Island Site",
        operator="Ali",
        protection_engineer="PE-1",
        mode="sim",
        stage_mode="both",
        bess_kw=500.0,
        auto_approve=True,
        emit=lambda _msg: None,
    )
    assert run.overall_status == "PASS"
    assert run.provenance == SYNTHETIC_LABEL
    assert len(run.tests) == 6
    assert all(t.status == "PASS" for t in run.tests), run.tests
    assert all(t.model_predicted_nadir_hz is not None for t in run.tests)


def test_commissioning_suite_passes_over_real_modbus_tcp():
    """100% load commissioning suite passes end-to-end over local loopback Modbus TCP."""
    run = run_commissioning_suite(
        site_name="Modbus Bench Site",
        operator="Ali",
        mode="modbus",
        stage_mode="100pct",
        bess_kw=500.0,
        auto_approve=True,
        emit=lambda _msg: None,
    )
    assert run.overall_status == "PASS"
    assert len(run.tests) == 3
    assert all(t.status == "PASS" for t in run.tests), run.tests


def test_human_in_the_loop_skip_and_stop_halts_cleanly():
    """Operator 'skip' skips one test; 'stop' immediately halts all remaining tests."""
    answers = iter(["skip", "stop"])

    run = run_commissioning_suite(
        site_name="HITL Site",
        operator="Ali",
        mode="sim",
        stage_mode="100pct",
        bess_kw=500.0,
        auto_approve=False,
        confirm_fn=lambda _prompt: next(answers),
        emit=lambda _msg: None,
    )
    assert run.overall_status == "ABORTED"
    assert run.operator_confirmation == "interactive"
    assert [t.status for t in run.tests] == [
        "SKIPPED",
        "ABORTED_BY_OPERATOR",
        "ABORTED_BY_OPERATOR",
    ]

    # KeyboardInterrupt during prompt also aborts cleanly.
    def raise_ctrl_c(_prompt: str) -> str:
        raise KeyboardInterrupt

    aborted = run_commissioning_suite(
        mode="sim",
        stage_mode="100pct",
        auto_approve=False,
        confirm_fn=raise_ctrl_c,
        emit=lambda _msg: None,
    )
    assert aborted.overall_status == "ABORTED"
    assert all(t.status == "ABORTED_BY_OPERATOR" for t in aborted.tests)


def test_signed_report_hmac_verification_and_tamper_detection():
    """HMAC-SHA256 signature verifies intact payload and rejects tampering or wrong key."""
    run = run_commissioning_suite(
        site_name="Signed Site",
        operator="Ali",
        mode="sim",
        stage_mode="100pct",
        auto_approve=True,
        emit=lambda _msg: None,
    )
    signed = sign_report(run, signing_key="site-commissioning-secret", signed_by="Ali")
    assert signed["signature"]["algorithm"] == "HMAC-SHA256"

    ok, msg = verify_signed_report(signed, signing_key="site-commissioning-secret")
    assert ok is True, msg

    # Wrong key fails verification.
    ok_bad_key, _ = verify_signed_report(signed, signing_key="wrong-key")
    assert ok_bad_key is False

    # Missing key fails verification for HMAC-signed report.
    ok_no_key, _ = verify_signed_report(signed)
    assert ok_no_key is False

    # Tampering with any metric fails verification.
    tampered = copy.deepcopy(signed)
    tampered["payload"]["tests"][0]["nadirHz"] = 60.0
    ok_tampered, reason = verify_signed_report(tampered, signing_key="site-commissioning-secret")
    assert ok_tampered is False
    assert "mismatch" in reason.lower()

    # HTML and PDF outputs render with provenance and signature digest.
    html_doc = render_commissioning_html(signed)
    assert "<!DOCTYPE html>" in html_doc
    assert SYNTHETIC_LABEL.upper() in html_doc
    assert signed["signature"]["sha256"] in html_doc

    pdf_bytes = render_commissioning_pdf(signed)
    assert pdf_bytes.startswith(b"%PDF-1.4\n")
    assert pdf_bytes.rstrip().endswith(b"%%EOF")
    assert signed["signature"]["sha256"].encode("latin-1") in pdf_bytes


def test_commissioning_cli_run_and_verify_end_to_end(tmp_path):
    """CLI run writes JSON/HTML/PDF and CLI verify exits 0 on intact, 1 on tampered."""
    rc = comm_cli_main(
        [
            "run",
            "--site-name",
            "CLI Demo Site",
            "--operator",
            "Ali",
            "--protection-engineer",
            "PE-Test",
            "--mode",
            "sim",
            "--stage",
            "100pct",
            "--signing-key",
            "k-123",
            "--out-dir",
            str(tmp_path),
            "--yes",
        ]
    )
    assert rc == 0
    json_path = tmp_path / "commissioning-report.json"
    html_path = tmp_path / "commissioning-report.html"
    pdf_path = tmp_path / "commissioning-report.pdf"
    assert json_path.exists() and html_path.exists() and pdf_path.exists()

    assert comm_cli_main(["verify", str(json_path), "--signing-key", "k-123"]) == 0
    assert comm_cli_main(["verify", str(json_path), "--signing-key", "bad"]) == 1

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data["payload"]["overallStatus"] = "FAIL"
    json_path.write_text(json.dumps(data), encoding="utf-8")
    assert comm_cli_main(["verify", str(json_path), "--signing-key", "k-123"]) == 1
