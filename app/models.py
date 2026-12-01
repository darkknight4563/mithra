"""Pydantic models shared across the API."""

from datetime import datetime, timezone
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


def _utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


class CamelModel(BaseModel):
    """Base for models serialized to the frontend as camelCase JSON.

    Python attributes stay snake_case (service code is unaffected); JSON in/out
    uses camelCase aliases. `populate_by_name=True` lets us keep constructing
    instances with snake_case keyword args.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class HealthResponse(BaseModel):
    """Response body for the GET /health endpoint."""

    status: str


class PlcReading(CamelModel):
    """A single power reading from the generator's PLC."""

    timestamp: datetime = Field(default_factory=_utcnow)
    generator_kw: float
    status: Literal["OK", "FAULT"] = "OK"
    # Electrical frequency of the islanded bus. None when the source (a bare
    # kW register, or an older simulator) does not report it.
    frequency_hz: Optional[float] = None
    # Optional capacity inputs for the "target" control policy. None = not
    # reported: all installed gensets are assumed online and no fuel limit.
    # Controller inputs only: excluded from the /api/plc wire contract.
    units_online: Optional[int] = Field(None, exclude=True)
    fuel_limited_kw: Optional[float] = Field(None, exclude=True)


class BessReading(CamelModel):
    """A single reading from a grid-forming battery (BESS)."""

    timestamp: datetime = Field(default_factory=_utcnow)
    power_kw: float  # + discharging into the bus, - charging
    soc_pct: float  # state of charge, 0-100


class GpuTierReading(CamelModel):
    """Power of the priority AI (GPU) tier, summed over the devices read."""

    timestamp: datetime = Field(default_factory=_utcnow)
    power_kw: float  # measured draw
    # Sum of the enforced power limits: the most the tier can draw before
    # the controller acts. None when the backend cannot read limits.
    limit_kw: Optional[float] = None
    gpus: int = 0  # devices behind the limits (0 = server-level reading)
    min_limit_w: Optional[float] = None  # lowest settable per-GPU limit
    default_limit_w: Optional[float] = None  # per-GPU limit to release back to


class RelayReading(CamelModel):
    """Read-only status from the 81U under-frequency relay and 52-M breaker."""

    timestamp: datetime = Field(default_factory=_utcnow)
    pickup_81u: bool = False  # 81U under-frequency pickup element active
    trip_81u: bool = False  # 81U trip output active
    breaker_52m_closed: bool = True  # True = 52-M closed, False = open


class Miner(CamelModel):
    """State of a single mining unit."""

    id: Annotated[int, Field(ge=1, le=99)]
    ip: str
    priority: Annotated[int, Field(ge=1, le=99)]
    status: Literal["ON", "OFF", "BOOTING", "ERROR"]
    power_kw: float
    hashrate_mhs: Optional[float] = None
    last_seen: datetime = Field(default_factory=_utcnow)
    block: Optional[str] = None  # optional PDU / container block name
    firmware: Optional[str] = None  # bos | luxos | whatsminer | stock | simulated


class ReleaseLatencyEvent(CamelModel):
    """One measured command-to-release curtailment latency sample."""

    timestamp: datetime = Field(default_factory=_utcnow)
    miner_id: int
    block: Optional[str] = None
    firmware: str
    command_kw: float
    latency_s: float
    source: Literal["meter", "api"] = "meter"


class FirmwareLatencyStats(CamelModel):
    """Summary of measured curtailment release latencies for one firmware type."""

    firmware: str
    count: int
    min_s: float
    median_s: float
    p95_s: float
    max_s: float
    last_s: float


class ControllerState(BaseModel):
    """Aggregate state of the control loop, surfaced to the dashboard."""

    mode: Literal["SIMULATION", "LIVE"]
    buffer_factor: float
    hysteresis: float
    loop_interval: int
    available_kw: float
    mining_load_kw: float
    active_miners: int
    latest_plc_kw: float
    # Frequency governor view: latest Hz and how the controller classified it.
    #   N/A  — source reports no frequency (kW-only control)
    #   OK   — inside the add/shed band
    #   HOLD — below nominal minus add margin: no ADD allowed
    #   LOW  — under-frequency: shed one miner per tick
    #   TRIP — below trip threshold: failsafe, all miners off
    latest_hz: Optional[float] = None
    frequency_status: Literal["N/A", "OK", "HOLD", "LOW", "TRIP"] = "N/A"
    # Which fleet adapter is driving the miners.
    fleet_backend: Literal["SIMULATED", "CGMINER"] = "SIMULATED"
    # "target" policy view (None / False under "legacy").
    control_policy: Literal["legacy", "target"] = "legacy"
    target_kw: Optional[float] = None  # miner power target this tick
    bess_kw: Optional[float] = None
    bess_soc_pct: Optional[float] = None
    data_stale: bool = False
    # Capacity and priority load the target was computed from (target policy).
    capacity_kw: Optional[float] = None
    priority_kw: Optional[float] = None
    priority_basis: Literal["static", "measured"] = "static"
    gpu_precap_w: Optional[float] = None  # per-GPU cap while a pre-cap releases
    # 81U relay & 52-M miner feeder status (None when no relay driver configured).
    breaker_52m_closed: Optional[bool] = None
    relay_81u_trip: Optional[bool] = None
    reclose_permitted: Optional[bool] = None


class LogEvent(CamelModel):
    """A timestamped event for the activity log."""

    timestamp: datetime = Field(default_factory=_utcnow)
    level: Literal["INFO", "WARN", "CRITICAL"]
    message: str


class AuditEntry(CamelModel):
    """Immutable audit record for a control action or access denial."""

    timestamp: datetime = Field(default_factory=_utcnow)
    actor: str
    action: str
    target: str
    outcome: Literal["ALLOWED", "DENIED", "EXECUTED", "FAILED"]
    detail: str = ""
    source_ip: Optional[str] = None


class TelemetrySample(CamelModel):
    """One persisted time-series snapshot recorded per control-loop tick."""

    timestamp: datetime = Field(default_factory=_utcnow)
    generator_kw: float
    frequency_hz: Optional[float] = None
    capacity_kw: Optional[float] = None
    priority_kw: Optional[float] = None
    mining_load_kw: float = 0.0
    target_kw: Optional[float] = None
    bess_kw: Optional[float] = None
    bess_soc_pct: Optional[float] = None
    active_miners: int = 0
    breaker_52m_closed: Optional[bool] = None
    relay_81u_trip: Optional[bool] = None
    data_stale: bool = False
    decision: str = "NONE"


class AlertItem(CamelModel):
    """Structured operational alert raised by the supervisory alert engine."""

    id: int
    timestamp: datetime = Field(default_factory=_utcnow)
    severity: Literal["INFO", "WARN", "CRITICAL"]
    code: str
    message: str
    active: bool = True
    acknowledged: bool = False
