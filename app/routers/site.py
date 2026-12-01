"""Site driver state: battery, GPU tier, capacity; plus the GPU pre-cap action.

The GET endpoints are read-only. They report the controller's last reading
and read the device once only if the loop has not read it yet (the legacy
policy never reads the battery or GPU tier).
"""

from fastapi import APIRouter, HTTPException

from app.config import settings
from app.schemas import (
    BessStateResponse,
    CapacityStateResponse,
    GpuTierStateResponse,
    PrecapCommand,
    PrecapResponse,
    RelayStateResponse,
)
from app.services.controller import controller

router = APIRouter(prefix="/api", tags=["site"])


def _bess():
    """Last battery reading, or a fresh one, or None without a battery."""
    if controller.bess is None:
        return None
    return controller.last_bess or controller.bess.read()


def _gpu():
    """Last GPU tier reading, or a fresh one, or None without a GPU driver."""
    if controller.gpu is None:
        return None
    return controller.last_gpu or controller.gpu.read()


def _relay():
    """Last 81U/52-M reading, or a fresh one, or None without a relay driver."""
    if controller.relay is None:
        return None
    return controller.last_relay or controller.relay.read()


@router.get("/bess", response_model=BessStateResponse)
async def bess_state() -> BessStateResponse:
    """Battery power (kW, + discharge) and state of charge."""
    reading = _bess()
    stale = reading is not None and controller.reading_is_stale(reading)
    return BessStateResponse(backend=settings.bess_backend, reading=reading, stale=stale)


@router.get("/gpu", response_model=GpuTierStateResponse)
async def gpu_state() -> GpuTierStateResponse:
    """GPU tier power, enforced limits and any active pre-cap."""
    reading = _gpu()
    stale = reading is not None and controller.reading_is_stale(reading)
    return GpuTierStateResponse(
        backend=settings.gpu_backend,
        reading=reading,
        stale=stale,
        precapW=controller.state.gpu_precap_w,
    )


@router.get("/capacity", response_model=CapacityStateResponse)
async def capacity_state() -> CapacityStateResponse:
    """Engine capacity, priority (AI + aux) load and its basis, miner target."""
    readings = controller.recent_readings()
    plc = readings[-1] if readings else controller.plc.read_power()
    gpu = _gpu()
    if gpu is not None and controller.reading_is_stale(gpu):
        gpu = None
    priority, basis = controller.priority_kw(gpu)
    return CapacityStateResponse(
        controlPolicy=controller.control_policy,
        gensetRatedKw=controller.genset_rated_kw,
        gensetsInstalled=controller.gensets_installed,
        unitsOnline=plc.units_online,
        fuelLimitedKw=plc.fuel_limited_kw,
        capacityKw=round(controller.available_capacity_kw(plc), 2),
        priorityKw=round(priority, 2),
        priorityBasis=basis,
        targetKw=controller.state.target_kw,
    )


@router.post("/gpu/precap", response_model=PrecapResponse)
async def gpu_precap(cmd: PrecapCommand) -> PrecapResponse:
    """Cap GPU power before a known AI load step (e.g. from a job prolog).

    Mithra then releases the cap in bounded steps as the bus allows. This is
    supervisory load shaping, not protection.
    """
    try:
        watts = controller.precap_gpus(cmd.capW)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return PrecapResponse(capW=watts)


@router.get("/relay", response_model=RelayStateResponse)
async def relay_state() -> RelayStateResponse:
    """Read-only 81U relay & 52-M breaker status and reclose permissive."""
    reading = _relay()
    stale = reading is not None and controller.reading_is_stale(reading)
    asleep = controller.miners_confirmed_asleep()
    permitted, reason = controller.reclose_status()
    if stale:
        permitted, reason = False, "stale data"
    elif reading is not None and not reading.breaker_52m_closed and not asleep:
        permitted, reason = False, "miners not confirmed asleep"
    return RelayStateResponse(
        backend=settings.relay_backend,
        reading=reading,
        stale=stale,
        minersConfirmedAsleep=asleep,
        reclosePermitted=permitted,
        recloseBlockedReason=reason,
    )
