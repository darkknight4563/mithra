"""Controller state + live config REST endpoints."""

from fastapi import APIRouter, Depends, Request

from app.routers.ws import broadcast_snapshot
from app.schemas import ConfigUpdate, ControllerStateOut, ControllerStateResponse
from app.services.controller import controller
from app.services.security import Actor, audit_log, require_control, require_read

router = APIRouter(prefix="/api/controller", tags=["controller"])


@router.get("/state", response_model=ControllerStateResponse, dependencies=[Depends(require_read)])
async def get_state() -> ControllerStateResponse:
    """Return the current controller state (camelCase superset)."""
    return ControllerStateResponse(state=ControllerStateOut.from_state(controller.state))


@router.put("/config", response_model=ControllerStateResponse)
async def update_config(
    config: ConfigUpdate,
    request: Request,
    actor: Actor = Depends(require_control),
) -> ControllerStateResponse:
    """Update live control-loop parameters and reflect them in shared state."""
    if config.bufferFactor is not None:
        controller.buffer_factor = config.bufferFactor
        controller.state.buffer_factor = config.bufferFactor
    if config.hysteresis is not None:
        controller.hysteresis = config.hysteresis
        controller.state.hysteresis = config.hysteresis
    interval = config.loopInterval if config.loopInterval is not None else config.loopIntervalSec
    if interval is not None:
        controller.loop_interval = interval
        controller.state.loop_interval = interval
    detail = (
        f"buffer={controller.buffer_factor}, "
        f"hysteresis={controller.hysteresis}, loop={controller.loop_interval}s"
    )
    controller.log("INFO", f"Controller config updated: {detail}")
    audit_log.record(
        actor=actor.label,
        action="CONFIG_UPDATE",
        target="controller:config",
        outcome="EXECUTED",
        detail=detail,
        source_ip=request.client.host if request.client else None,
    )
    await broadcast_snapshot()
    return ControllerStateResponse(state=ControllerStateOut.from_state(controller.state))
