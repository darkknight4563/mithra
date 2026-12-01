"""API request/response schemas (the wire contract for the frontend).

Domain models live in app.models; these wrap them into the envelopes the Lovable
dashboard expects and provide the camelCase superset for controller state.
"""

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.models import (
    AlertItem,
    AuditEntry,
    BessReading,
    FirmwareLatencyStats,
    GpuTierReading,
    LogEvent,
    Miner,
    PlcReading,
    RelayReading,
    ReleaseLatencyEvent,
    TelemetrySample,
)


class ControllerStateOut(BaseModel):
    """Controller state as camelCase JSON.

    Superset: both the names from the written spec (loopInterval / availableKw /
    miningLoadKw) and the names the live frontend reads (loopIntervalSec /
    availablePowerKw / currentLoadKw) are emitted so neither side breaks.
    """

    model_config = ConfigDict(populate_by_name=True)

    mode: str
    bufferFactor: float
    hysteresis: float
    loopInterval: int
    loopIntervalSec: int
    availableKw: float
    availablePowerKw: float
    miningLoadKw: float
    currentLoadKw: float
    activeMiners: int
    latestPlcKw: float
    latestHz: Optional[float] = None
    frequencyStatus: str = "N/A"
    fleetBackend: str = "SIMULATED"
    controlPolicy: str = "legacy"
    targetKw: Optional[float] = None
    bessKw: Optional[float] = None
    bessSocPct: Optional[float] = None
    dataStale: bool = False
    breaker52mClosed: Optional[bool] = None
    relay81uTrip: Optional[bool] = None
    reclosePermitted: Optional[bool] = None

    @classmethod
    def from_state(cls, s) -> "ControllerStateOut":
        """Build the camelCase superset DTO from an internal ControllerState."""
        return cls(
            mode=s.mode,
            bufferFactor=s.buffer_factor,
            hysteresis=s.hysteresis,
            loopInterval=s.loop_interval,
            loopIntervalSec=s.loop_interval,
            availableKw=s.available_kw,
            availablePowerKw=s.available_kw,
            miningLoadKw=s.mining_load_kw,
            currentLoadKw=s.mining_load_kw,
            activeMiners=s.active_miners,
            latestPlcKw=s.latest_plc_kw,
            latestHz=s.latest_hz,
            frequencyStatus=s.frequency_status,
            fleetBackend=s.fleet_backend,
            controlPolicy=s.control_policy,
            targetKw=s.target_kw,
            bessKw=s.bess_kw,
            bessSocPct=s.bess_soc_pct,
            dataStale=s.data_stale,
            breaker52mClosed=s.breaker_52m_closed,
            relay81uTrip=s.relay_81u_trip,
            reclosePermitted=s.reclose_permitted,
        )


# ---- response envelopes ------------------------------------------------------


class PlcLatestResponse(BaseModel):
    """Envelope for the latest PLC reading."""

    reading: PlcReading


class MinersResponse(BaseModel):
    """Envelope for the full miner list."""

    miners: list[Miner]


class MinerResponse(BaseModel):
    """Envelope for a single (updated) miner."""

    miner: Miner


class BlockPowerResponse(BaseModel):
    """Envelope for a per-block miner power command."""

    block: str
    state: Literal["ON", "OFF"]
    miners: list[Miner]


class FleetLatencyResponse(BaseModel):
    """Command-to-meter release latency stats grouped by miner firmware."""

    byFirmware: dict[str, FirmwareLatencyStats]
    events: list[ReleaseLatencyEvent]


class ControllerStateResponse(BaseModel):
    """Envelope for the controller state."""

    state: ControllerStateOut


class LogsResponse(BaseModel):
    """Envelope for a list of log events."""

    items: list[LogEvent]
    total: int = 0
    dropped: int = 0


class WatchdogStateResponse(BaseModel):
    """Reliability watchdog and safe-state supervisor snapshot."""

    healthy: bool
    safeStateActive: bool
    safeStateReason: Optional[str] = None
    lastBeatAgeS: float
    timeoutS: float
    beatCount: int
    restartCount: int
    minersHeld: bool
    gpuUntouched: bool = True


class AuditLogResponse(BaseModel):
    """Envelope for control-action audit entries."""

    items: list[AuditEntry]


class HistoryResponse(BaseModel):
    """Envelope for SQLite time-series historian samples."""

    count: int
    items: list[TelemetrySample]


class AlertsResponse(BaseModel):
    """Envelope for operational alerts."""

    activeCount: int
    items: list[AlertItem]


class AlertResponse(BaseModel):
    """Envelope for a single alert (e.g. after acknowledgement)."""

    alert: AlertItem


# ---- request bodies ----------------------------------------------------------


class PowerCommand(BaseModel):
    """Body for a miner power toggle."""

    state: Literal["ON", "OFF"]


class ConfigUpdate(BaseModel):
    """Live controller-param update. Accepts both loopInterval and loopIntervalSec."""

    model_config = ConfigDict(populate_by_name=True)

    bufferFactor: Optional[float] = None
    hysteresis: Optional[float] = None
    loopInterval: Optional[int] = Field(None, ge=1)
    loopIntervalSec: Optional[int] = Field(None, ge=1)


class BessStateResponse(BaseModel):
    """Battery driver state: backend, latest reading (None if no battery)."""

    backend: str
    reading: Optional[BessReading] = None
    stale: bool = False


class GpuTierStateResponse(BaseModel):
    """GPU tier driver state, including an active pre-cap (W per GPU)."""

    backend: str
    reading: Optional[GpuTierReading] = None
    stale: bool = False
    precapW: Optional[float] = None


class CapacityStateResponse(BaseModel):
    """What the target policy sees: capacity, priority load and the target."""

    controlPolicy: str
    gensetRatedKw: float
    gensetsInstalled: int
    unitsOnline: Optional[int] = None  # None = not reported by the genset driver
    fuelLimitedKw: Optional[float] = None  # None = not reported
    capacityKw: float
    priorityKw: float
    priorityBasis: str  # "static" (RESERVED_PRIORITY_KW) or "measured" (GPU tier)
    targetKw: Optional[float] = None  # last miner target (target policy only)


class PrecapCommand(BaseModel):
    """Body for a GPU pre-cap before a known AI load step."""

    capW: Optional[float] = Field(None, gt=0)  # per GPU; omit for GPU_PRECAP_W


class PrecapResponse(BaseModel):
    """The per-GPU cap actually applied (clamped to the GPU's range)."""

    capW: float


class RelayStateResponse(BaseModel):
    """Read-only 81U relay & 52-M breaker status and supervisory reclose permissive."""

    backend: str
    reading: Optional[RelayReading] = None
    stale: bool = False
    minersConfirmedAsleep: bool = False
    reclosePermitted: bool = False
    recloseBlockedReason: Optional[str] = None


class ScenarioCommand(BaseModel):
    """Body for the written-spec scenario endpoint."""

    scenario: Literal["ramp_up", "sudden_drop", "noisy_gas", "underfrequency"]
    enabled: bool = True
