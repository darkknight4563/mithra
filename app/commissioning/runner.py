"""Staged human-in-the-loop site acceptance test runner (Task 11).

Runs the three commissioning tests from ``docs/AI-TIER-REFERENCE.md`` staged at
50% load and/or 100% load against ``app/sim/plant.py`` (``sim`` mode) or the
local loopback ``EmulatedModbusSite`` (``modbus`` mode). Never talks to real
equipment.

Before every staged test, prompts the operator / protection engineer holding
the stop (`go` / `skip` / `stop`, or Ctrl-C). Any stop/abort immediately halts
remaining tests while preserving completed results for the signed report.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable, Literal, Optional

from app.services.bess import SunSpecBess
from app.services.genset import ModbusGenset
from app.services.relay import ModbusRelay
from app.sim.harness import (
    ClosedLoopResult,
    TimestampedBessProxy,
    TimestampedPlcProxy,
    TimestampedRelayProxy,
    run_closed_loop,
)
from app.sim.modbus_server import (
    SUNSPEC_BASE,
    UNIT_DSE,
    UNIT_RELAY,
    UNIT_SUNSPEC,
    EmulatedModbusSite,
    dse_register_map,
    relay_register_map,
)
from app.sim.plant import SITE, IslandPlant, SiteParams, simulate
from app.study.ingest import SYNTHETIC_LABEL

RunMode = Literal["sim", "modbus"]
StageMode = Literal["50pct", "100pct", "both"]
TestStatus = Literal["PASS", "FAIL", "SKIPPED", "ABORTED_BY_OPERATOR"]
ConfirmFn = Callable[[str], str]


@dataclass(frozen=True)
class CommissioningTestResult:
    """Measured outcome and model prediction for one staged acceptance test."""

    test_id: str
    title: str
    stage: str
    status: TestStatus
    criterion: str
    survived: Optional[bool] = None
    nadir_hz: Optional[float] = None
    peak_hz: Optional[float] = None
    recovery_s: Optional[float] = None
    relay_opened: Optional[bool] = None
    model_predicted_nadir_hz: Optional[float] = None
    model_predicted_peak_hz: Optional[float] = None
    notes: str = ""

    def to_dict(self) -> dict:
        """Serialize to canonical camelCase dict for report signing."""
        return {
            "testId": self.test_id,
            "title": self.title,
            "stage": self.stage,
            "status": self.status,
            "criterion": self.criterion,
            "survived": self.survived,
            "nadirHz": self.nadir_hz,
            "peakHz": self.peak_hz,
            "recoveryS": self.recovery_s,
            "relayOpened": self.relay_opened,
            "modelPredictedNadirHz": self.model_predicted_nadir_hz,
            "modelPredictedPeakHz": self.model_predicted_peak_hz,
            "notes": self.notes,
        }


@dataclass
class CommissioningRun:
    """Full commissioning session result ready for cryptographic signing."""

    site_name: str
    operator: str
    protection_engineer: str
    mode: RunMode
    provenance: str
    operator_confirmation: str
    bess_kw: float
    started_at: str
    completed_at: str
    overall_status: Literal["PASS", "FAIL", "ABORTED"]
    tests: list[CommissioningTestResult] = field(default_factory=list)

    def to_payload(self) -> dict:
        """Build deterministic payload dict (the canonical object that gets signed)."""
        return {
            "siteName": self.site_name,
            "operator": self.operator,
            "protectionEngineer": self.protection_engineer,
            "mode": self.mode,
            "provenance": self.provenance,
            "operatorConfirmation": self.operator_confirmation,
            "bessKw": self.bess_kw,
            "startedAt": self.started_at,
            "completedAt": self.completed_at,
            "overallStatus": self.overall_status,
            "tests": [t.to_dict() for t in self.tests],
        }


def _scaled_site(base: SiteParams, load_fraction: float) -> SiteParams:
    """Scale priority AI/aux and miner count for staged 50% vs 100% testing."""
    return replace(
        base,
        gpu_kw=round(base.gpu_kw * load_fraction, 2),
        aux_kw=round(base.aux_kw * load_fraction, 2),
        miners=max(1, int(round(base.miners * load_fraction))),
    )


def _execute_harness(
    *,
    mode: RunMode,
    site: SiteParams,
    event: str,
    bess_kw: float,
    bess_discharge_threshold_kw: float,
    dur: float,
    use_gpu_driver: bool = False,
    gpu_fn=None,
    on_tick_before=None,
) -> ClosedLoopResult:
    """Run closed-loop test either in-process (``sim``) or over local Modbus TCP."""
    if mode == "sim":
        return run_closed_loop(
            event=event,
            policy="target",
            site=site,
            bess_kw=bess_kw,
            relay_enabled=True,
            bess_discharge_threshold_kw=bess_discharge_threshold_kw,
            use_gpu_driver=use_gpu_driver,
            gpu_fn=gpu_fn,
            on_tick_before=on_tick_before,
            physics_dt=0.002,
            loop_interval=1,
            dur=dur,
        )

    # Local loopback Modbus TCP (DSE Unit 1, SunSpec Unit 3, 81U Relay Unit 4).
    with ExitStack() as stack:
        clients: list[object] = []
        srv_holder: list[EmulatedModbusSite] = []

        def make_plc(plant: IslandPlant, clock):
            srv = stack.enter_context(EmulatedModbusSite(plant, host="127.0.0.1", port=0))
            srv_holder.append(srv)
            drv = ModbusGenset(
                srv.host, srv.port, UNIT_DSE, dse_register_map(plant.site.gensets)
            )
            clients.append(drv._client)
            return TimestampedPlcProxy(drv, clock)

        def make_bess(_plant: IslandPlant, clock):
            if bess_kw <= 0:
                return None
            srv = srv_holder[0]
            drv = SunSpecBess(srv.host, srv.port, UNIT_SUNSPEC, base=SUNSPEC_BASE)
            clients.append(drv._client)
            return TimestampedBessProxy(drv, clock)

        def make_relay(_plant: IslandPlant, clock):
            srv = srv_holder[0]
            drv = ModbusRelay(srv.host, srv.port, UNIT_RELAY, relay_register_map())
            clients.append(drv._client)
            return TimestampedRelayProxy(drv, clock)

        try:
            return run_closed_loop(
                event=event,
                policy="target",
                site=site,
                bess_kw=bess_kw,
                relay_enabled=True,
                bess_discharge_threshold_kw=bess_discharge_threshold_kw,
                use_gpu_driver=use_gpu_driver,
                gpu_fn=gpu_fn,
                on_tick_before=on_tick_before,
                physics_dt=0.002,
                loop_interval=1,
                dur=dur,
                plc_factory=make_plc,
                bess_factory=make_bess,
                relay_factory=make_relay,
            )
        finally:
            for c in clients:
                try:
                    c.close()  # type: ignore[attr-defined]
                except Exception:
                    pass


def _run_one_test(
    test_id: str,
    title: str,
    stage: str,
    load_fraction: float,
    *,
    base_site: SiteParams,
    mode: RunMode,
    bess_kw: float,
) -> CommissioningTestResult:
    """Execute one staged acceptance test and score against AI-TIER-REFERENCE.md."""
    site = _scaled_site(base_site, load_fraction)

    if test_id == "trip":
        pred = simulate(event="trip", arch="twospeed", bess_kw=bess_kw, site=site)
        res = _execute_harness(
            mode=mode,
            site=site,
            event="trip",
            bess_kw=bess_kw,
            bess_discharge_threshold_kw=max(5.0, 0.05 * bess_kw),
            dur=45.0,
        )
        ok_base = (
            res.survived
            and res.nadir >= 57.0
            and res.peak < 66.0
            and res.recovery_s is not None
            and res.recovery_s <= 5.0
        )
        if load_fraction >= 0.99:
            passed = ok_base and res.relay_opened and res.relay_reclose_t is not None
            crit = "Survived, nadir >= 57.0 Hz, < 66.0 Hz, 81U opens/recloses 52-M, rec <= 5 s"
        else:
            passed = ok_base
            crit = "Survived (50% stage), nadir >= 57.0 Hz, < 66.0 Hz, recovery <= 5 s"
        return CommissioningTestResult(
            test_id=test_id,
            title=title,
            stage=stage,
            status="PASS" if passed else "FAIL",
            criterion=crit,
            survived=res.survived,
            nadir_hz=round(res.nadir, 3),
            peak_hz=round(res.peak, 3),
            recovery_s=None if res.recovery_s is None else round(res.recovery_s, 3),
            relay_opened=res.relay_opened,
            model_predicted_nadir_hz=round(pred.nadir, 3),
            model_predicted_peak_hz=round(pred.peak, 3),
            notes=f"miners_final={res.miners_final_kw:.1f} kW",
        )

    if test_id == "ai_step":
        pred = simulate(event="gpu", arch="twospeed", bess_kw=bess_kw, site=site)
        swings = _execute_harness(
            mode=mode,
            site=site,
            event="gpu",
            bess_kw=bess_kw,
            bess_discharge_threshold_kw=max(5.0, 0.05 * bess_kw),
            dur=25.0,
        )
        precapped = {"done": False}

        def gpu_cold(t: float) -> float:
            return 0.3 * site.gpu_kw if t < 3.0 else site.gpu_kw

        def apply_precap(t: float, controller, _plant) -> None:
            if not precapped["done"] and t >= 2.0:
                controller.precap_gpus(250.0)
                precapped["done"] = True

        precap = _execute_harness(
            mode=mode,
            site=site,
            event="gpu",
            bess_kw=bess_kw,
            bess_discharge_threshold_kw=max(5.0, 0.05 * bess_kw),
            dur=50.0,
            use_gpu_driver=True,
            gpu_fn=gpu_cold,
            on_tick_before=apply_precap,
        )
        nadir = min(swings.nadir, precap.nadir)
        peak = max(swings.peak, precap.peak)
        steps_ok = all(s <= 50.5 for s in precap.gpu_limit_steps_kw)
        passed = (
            swings.survived
            and precap.survived
            and not swings.relay_opened
            and not precap.relay_opened
            and swings.nadir >= 59.7
            and swings.peak <= 60.3
            and precap.nadir > 59.3
            and precap.gpu_precap_released
            and steps_ok
        )
        return CommissioningTestResult(
            test_id=test_id,
            title=title,
            stage=stage,
            status="PASS" if passed else "FAIL",
            criterion="Swings 59.7-60.3 Hz (no 81U), pre-cap steps <= 50 kW & Hz > 59.3",
            survived=swings.survived and precap.survived,
            nadir_hz=round(nadir, 3),
            peak_hz=round(peak, 3),
            recovery_s=0.0 if (swings.survived and precap.survived) else None,
            relay_opened=swings.relay_opened or precap.relay_opened,
            model_predicted_nadir_hz=round(pred.nadir, 3),
            model_predicted_peak_hz=round(pred.peak, 3),
            notes=(
                f"precap_steps={len(precap.gpu_limit_steps_kw)}, "
                f"released={precap.gpu_precap_released}"
            ),
        )

    # test_id == "fuel_sag"
    pred = simulate(event="gas", arch="twospeed", bess_kw=bess_kw, site=site)
    res = _execute_harness(
        mode=mode,
        site=site,
        event="gas",
        bess_kw=bess_kw,
        bess_discharge_threshold_kw=5.0,
        dur=100.0,
    )
    passed = (
        res.survived
        and res.nadir >= 59.7
        and res.peak <= 60.3
        and res.max_target_lag_ticks <= 2
        and res.max_bess_discharge_streak_s <= 6.0
    )
    return CommissioningTestResult(
        test_id=test_id,
        title=title,
        stage=stage,
        status="PASS" if passed else "FAIL",
        criterion="Survived, 59.7-60.3 Hz, target lag <= 2 ticks, BESS discharge <= 6 s",
        survived=res.survived,
        nadir_hz=round(res.nadir, 3),
        peak_hz=round(res.peak, 3),
        recovery_s=0.0 if res.survived else None,
        relay_opened=res.relay_opened,
        model_predicted_nadir_hz=round(pred.nadir, 3),
        model_predicted_peak_hz=round(pred.peak, 3),
        notes=(
            f"bess_streak={res.max_bess_discharge_streak_s:.2f}s, "
            f"lag={res.max_target_lag_ticks}"
        ),
    )


def run_commissioning_suite(
    *,
    site_name: str = "Reference Island Site",
    operator: str = "Commissioning Operator",
    protection_engineer: str = "Unassigned (required before field run)",
    mode: RunMode = "sim",
    stage_mode: StageMode = "both",
    bess_kw: float = 500.0,
    base_site: SiteParams = SITE,
    auto_approve: bool = False,
    confirm_fn: Optional[ConfirmFn] = None,
    emit: Callable[[str], None] = print,
) -> CommissioningRun:
    """Execute staged commissioning tests with human-in-the-loop stop/abort."""
    started = datetime.now(timezone.utc).isoformat()
    prompt_fn: ConfirmFn = confirm_fn if confirm_fn is not None else input

    stages: list[tuple[str, float]] = []
    if stage_mode in ("50pct", "both"):
        stages.append(("50% load", 0.5))
    if stage_mode in ("100pct", "both"):
        stages.append(("100% load", 1.0))

    plan = [
        ("trip", "1. Genset trip (52-G2 open)"),
        ("ai_step", "2. AI training swings + cold-start pre-cap"),
        ("fuel_sag", "3. Fuel-gas sag (3.0 -> 1.8 MW over 60 s)"),
    ]

    results: list[CommissioningTestResult] = []
    aborted = False

    for stage_label, frac in stages:
        for test_id, title in plan:
            if aborted:
                results.append(
                    CommissioningTestResult(
                        test_id=test_id,
                        title=title,
                        stage=stage_label,
                        status="ABORTED_BY_OPERATOR",
                        criterion="Halted by human-in-the-loop stop",
                        notes="Not executed after operator stop.",
                    )
                )
                continue

            if not auto_approve:
                prompt_text = (
                    f"\n[{stage_label}] {title} (mode={mode}, BESS={bess_kw:.0f} kW)\n"
                    "Confirm protection engineer present and hardware trips enabled.\n"
                    "Type 'go' to run, 'skip' to skip, or 'stop' to abort: "
                )
                try:
                    ans = prompt_fn(prompt_text).strip().lower()
                except (KeyboardInterrupt, EOFError):
                    ans = "stop"
                if ans in ("stop", "abort", "q", "quit", "no", "n"):
                    aborted = True
                    emit(f"[STOP] Operator halted commissioning before [{stage_label}] {title}")
                    results.append(
                        CommissioningTestResult(
                            test_id=test_id,
                            title=title,
                            stage=stage_label,
                            status="ABORTED_BY_OPERATOR",
                            criterion="Halted by human-in-the-loop stop",
                            notes="Operator issued stop prior to execution.",
                        )
                    )
                    continue
                if ans == "skip":
                    results.append(
                        CommissioningTestResult(
                            test_id=test_id,
                            title=title,
                            stage=stage_label,
                            status="SKIPPED",
                            criterion="Skipped by operator",
                            notes="Operator selected skip.",
                        )
                    )
                    continue

            try:
                res = _run_one_test(
                    test_id,
                    title,
                    stage_label,
                    frac,
                    base_site=base_site,
                    mode=mode,
                    bess_kw=bess_kw,
                )
                results.append(res)
                emit(
                    f"[{res.status}] {stage_label} | {title} -> "
                    f"nadir={res.nadir_hz} Hz, peak={res.peak_hz} Hz"
                )
            except KeyboardInterrupt:
                aborted = True
                emit(f"[STOP] KeyboardInterrupt during [{stage_label}] {title}")
                results.append(
                    CommissioningTestResult(
                        test_id=test_id,
                        title=title,
                        stage=stage_label,
                        status="ABORTED_BY_OPERATOR",
                        criterion="Halted by operator interrupt (Ctrl-C)",
                        notes="Aborted mid-test via KeyboardInterrupt.",
                    )
                )

    completed = datetime.now(timezone.utc).isoformat()
    if aborted:
        overall: Literal["PASS", "FAIL", "ABORTED"] = "ABORTED"
    elif any(r.status == "FAIL" for r in results) or not any(r.status == "PASS" for r in results):
        overall = "FAIL"
    else:
        overall = "PASS"

    return CommissioningRun(
        site_name=site_name,
        operator=operator,
        protection_engineer=protection_engineer,
        mode=mode,
        provenance=SYNTHETIC_LABEL,
        operator_confirmation="auto (--yes)" if auto_approve else "interactive",
        bess_kw=bess_kw,
        started_at=started,
        completed_at=completed,
        overall_status=overall,
        tests=results,
    )
