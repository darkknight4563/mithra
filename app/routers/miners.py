"""Miner REST endpoints (individual, per-block, and curtailment latency stats)."""

from fastapi import APIRouter, HTTPException

from app.routers.ws import broadcast_snapshot
from app.schemas import (
    BlockPowerResponse,
    FleetLatencyResponse,
    MinerResponse,
    MinersResponse,
    PowerCommand,
)
from app.services.controller import controller

router = APIRouter(prefix="/api/miners", tags=["miners"])


@router.get("", response_model=MinersResponse)
async def list_miners() -> MinersResponse:
    """Return the full miner fleet."""
    return MinersResponse(miners=controller.miners.list_miners())


@router.get("/latency", response_model=FleetLatencyResponse)
async def miner_latency(limit: int = 50) -> FleetLatencyResponse:
    """Return measured command-to-meter release latencies grouped by firmware."""
    tracker = getattr(controller.miners, "latency_tracker", None)
    if tracker is None:
        return FleetLatencyResponse(byFirmware={}, events=[])
    return FleetLatencyResponse(
        byFirmware=tracker.summary_by_firmware(),
        events=tracker.recent_events(limit=limit),
    )


@router.post("/blocks/{block}/power", response_model=BlockPowerResponse)
async def set_block_power(block: str, command: PowerCommand) -> BlockPowerResponse:
    """Turn every miner in a named power/container block ON or OFF."""
    set_block = getattr(controller.miners, "set_block_power", None)
    if not callable(set_block):
        raise HTTPException(status_code=501, detail="Fleet backend does not support block control")
    try:
        updated = set_block(block, command.state)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Miner block {block!r} not found")
    controller.log(
        "INFO",
        f"Miner block {block} ({len(updated)} units) power state changed to {command.state}",
    )
    await broadcast_snapshot()
    return BlockPowerResponse(block=block, state=command.state, miners=updated)


@router.post("/{miner_id}/power", response_model=MinerResponse)
async def set_power(miner_id: int, command: PowerCommand) -> MinerResponse:
    """Turn a miner ON or OFF, then broadcast the change to WS clients."""
    try:
        miner = controller.miners.set_power(miner_id, command.state)
    except KeyError:
        raise HTTPException(status_code=404, detail="Miner not found")
    controller.log("INFO", f"Miner {miner_id} power state changed to {command.state}")
    await broadcast_snapshot()
    return MinerResponse(miner=miner)
