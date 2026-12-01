"""Scenario-injection endpoints (protected by control token and audited)."""

from fastapi import APIRouter, Depends, Request

from app.routers.ws import broadcast_snapshot
from app.schemas import ScenarioCommand
from app.services.controller import controller
from app.services.security import Actor, audit_log, require_control

router = APIRouter(prefix="/api", tags=["scenario"])


def _record_scenario(actor: Actor, request: Request, name: str, detail: str) -> None:
    audit_log.record(
        actor=actor.label,
        action="SCENARIO",
        target=f"sim:{name}",
        outcome="EXECUTED",
        detail=detail,
        source_ip=request.client.host if request.client else None,
    )


@router.post("/scenario")
async def scenario(
    command: ScenarioCommand,
    request: Request,
    actor: Actor = Depends(require_control),
) -> dict:
    """Apply a scenario by name (written-spec form) and broadcast."""
    controller.apply_scenario(command.scenario, command.enabled)
    _record_scenario(actor, request, command.scenario, f"enabled={command.enabled}")
    await broadcast_snapshot()
    return {"success": True, "scenario": command.scenario, "enabled": command.enabled}


@router.post("/sim/ramp")
async def sim_ramp(request: Request, actor: Actor = Depends(require_control)) -> dict:
    """Frontend alias: start the gradual power ramp-up."""
    controller.apply_scenario("ramp_up", True)
    _record_scenario(actor, request, "ramp_up", "enabled=True")
    await broadcast_snapshot()
    return {"success": True, "scenario": "ramp_up"}


@router.post("/sim/drop")
async def sim_drop(
    request: Request,
    pct: float = 20.0,
    actor: Actor = Depends(require_control),
) -> dict:
    """Frontend alias: apply an instant power drop of ``pct`` percent."""
    controller.apply_scenario("sudden_drop", True, pct=pct / 100.0)
    _record_scenario(actor, request, "sudden_drop", f"pct={pct}")
    await broadcast_snapshot()
    return {"success": True, "scenario": "sudden_drop", "pct": pct}


@router.post("/sim/noisy")
async def sim_noisy(
    request: Request,
    on: bool = True,
    actor: Actor = Depends(require_control),
) -> dict:
    """Frontend alias: toggle the noisy-gas fluctuation on or off."""
    controller.apply_scenario("noisy_gas", enabled=on)
    _record_scenario(actor, request, "noisy_gas", f"on={on}")
    await broadcast_snapshot()
    return {"success": True, "scenario": "noisy_gas", "enabled": on}


@router.post("/sim/underfreq")
async def sim_underfreq(request: Request, actor: Actor = Depends(require_control)) -> dict:
    """Frontend alias: hold the bus under-frequency (overloaded engine) for 25 s."""
    controller.apply_scenario("underfrequency", True)
    _record_scenario(actor, request, "underfrequency", "enabled=True")
    await broadcast_snapshot()
    return {"success": True, "scenario": "underfrequency"}
