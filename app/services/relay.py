"""81U under-frequency relay and 52-M miner-feeder breaker reader (read-only).

**Mithra is supervisory only.** Fast protection (81U stage-1/2 under-frequency
trips on the miner feeder breaker 52-M) belongs strictly to hardware and the
host's protection engineer. This module has *no write methods*: it only reads
relay pickup/trip flags and the 52-M breaker auxiliary contact so Mithra can
hold miners asleep after a trip and block its supervisory reclose permissive
until every miner is confirmed asleep and bus frequency has recovered.

Backends (RELAY_BACKEND):
  * ``NONE``      — no relay driver (default).
  * ``SIMULATED`` — in-process fake (`SimulatedRelay`).
  * ``MODBUS``    — Modbus TCP reader (`ModbusRelay`) using a `RelayRegisterMap`
                    (DNP3 planned for a later revision).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Optional

from pymodbus.exceptions import ConnectionException, ModbusException, ModbusIOException

from app.models import RelayReading

_EPOCH = datetime.fromtimestamp(0, timezone.utc)


class RelayInterface(ABC):
    """Read-only interface to an 81U relay and 52-M miner-feeder breaker."""

    @abstractmethod
    def read(self) -> RelayReading:
        """Return the latest 81U pickup/trip and 52-M breaker status."""
        raise NotImplementedError


class SimulatedRelay(RelayInterface):
    """In-process fake 81U relay and 52-M miner-feeder breaker."""

    def __init__(
        self,
        *,
        pickup_81u: bool = False,
        trip_81u: bool = False,
        breaker_52m_closed: bool = True,
    ) -> None:
        """Start healthy with 52-M closed and no 81U pickup or trip."""
        self.pickup_81u = pickup_81u
        self.trip_81u = trip_81u
        self.breaker_52m_closed = breaker_52m_closed

    def read(self) -> RelayReading:
        """Return the configured relay and breaker state."""
        return RelayReading(
            pickup_81u=self.pickup_81u,
            trip_81u=self.trip_81u,
            breaker_52m_closed=self.breaker_52m_closed,
        )


@dataclass(frozen=True)
class RelayRegisterMap:
    """Modbus holding-register layout for 81U pickup/trip and 52-M breaker status.

    Addresses are zero-based PDU holding-register offsets as pymodbus expects.
    If ``breaker_register`` is None, ``breaker_closed_mask`` is applied to
    ``status_register``; otherwise 52-M status is read from ``breaker_register``.
    """

    name: str
    status_register: int = 0
    pickup_81u_mask: int = 0x0001
    trip_81u_mask: int = 0x0002
    breaker_closed_mask: int = 0x0004
    breaker_register: Optional[int] = None
    verified: bool = False
    notes: str = ""

    def with_overrides(self, **kwargs) -> "RelayRegisterMap":
        """Return a copy with the non-None entries of ``kwargs`` applied."""
        clean = {k: v for k, v in kwargs.items() if v is not None}
        return replace(self, **clean)


RELAY_MAPS: dict[str, RelayRegisterMap] = {
    "generic": RelayRegisterMap(
        name="generic",
        status_register=0,
        pickup_81u_mask=0x0001,
        trip_81u_mask=0x0002,
        breaker_closed_mask=0x0004,
        verified=True,
        notes="Single status word: bit 0=81U pickup, bit 1=81U trip, bit 2=52-M closed.",
    ),
    "sel_751": RelayRegisterMap(
        name="sel_751",
        status_register=0,
        pickup_81u_mask=0x0001,
        trip_81u_mask=0x0002,
        breaker_closed_mask=0x0004,
        verified=False,
        notes="SEL-751 Modbus user map is configured in AcSELerator; verify addresses on site.",
    ),
    "abb_ref615": RelayRegisterMap(
        name="abb_ref615",
        status_register=0,
        pickup_81u_mask=0x0001,
        trip_81u_mask=0x0002,
        breaker_closed_mask=0x0004,
        verified=False,
        notes="ABB REF615 Modbus map varies by configuration; verify addresses on site.",
    ),
}


def resolve_relay_map(settings) -> RelayRegisterMap:
    """Build a ``RelayRegisterMap`` from settings: preset + per-field overrides."""
    try:
        base = RELAY_MAPS[settings.relay_map]
    except KeyError as exc:
        raise ValueError(
            f"Unknown RELAY_MAP {settings.relay_map!r}; choose one of {sorted(RELAY_MAPS)}"
        ) from exc
    return base.with_overrides(
        status_register=settings.relay_status_register,
        breaker_register=settings.relay_breaker_register,
        pickup_81u_mask=settings.relay_pickup_mask,
        trip_81u_mask=settings.relay_trip_mask,
        breaker_closed_mask=settings.relay_breaker_closed_mask,
    )


class ModbusRelay(RelayInterface):
    """Read-only Modbus TCP driver for an 81U relay and 52-M breaker status.

    On any Modbus or I/O error the last good reading is returned with its
    original timestamp so the controller's staleness rule handles link loss
    conservatively (sheds miners and blocks reclose). Before the first good
    read an epoch-stamped open-breaker reading is returned, which is stale at
    once.
    """

    def __init__(
        self,
        host: str,
        port: int = 502,
        unit_id: int = 1,
        register_map: Optional[RelayRegisterMap] = None,
        *,
        client=None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Store connection params and register map; accept an injected client."""
        self.host = host
        self.port = port
        self.unit_id = unit_id
        self.map = register_map or RELAY_MAPS["generic"]
        self._logger = logger or logging.getLogger(__name__)
        self._last_good: Optional[RelayReading] = None
        if client is not None:
            self._client = client
        else:  # pragma: no cover - real network client
            from pymodbus.client import ModbusTcpClient

            self._client = ModbusTcpClient(host=host, port=port)
        if not self.map.verified:
            self._logger.warning(
                "Relay register map %r is NOT hardware-verified — confirm "
                "addresses against the relay's Modbus map (%s)",
                self.map.name,
                self.map.notes,
            )

    def _read_reg(self, address: int) -> int:
        """Read one holding register at ``address`` using pymodbus 3.13 ``device_id=``."""
        result = self._client.read_holding_registers(
            address, count=1, device_id=self.unit_id
        )
        if result.isError():
            raise ModbusIOException(f"Error response reading relay register {address}")
        return int(result.registers[0])

    def _read_once(self) -> RelayReading:
        """Read 81U status word (and optional separate 52-M register)."""
        status_word = self._read_reg(self.map.status_register)
        breaker_word = (
            self._read_reg(self.map.breaker_register)
            if self.map.breaker_register is not None
            else status_word
        )
        return RelayReading(
            pickup_81u=bool(status_word & self.map.pickup_81u_mask),
            trip_81u=bool(status_word & self.map.trip_81u_mask),
            breaker_52m_closed=bool(breaker_word & self.map.breaker_closed_mask),
        )

    def read(self) -> RelayReading:
        """Return the latest reading, or the last good (stale) one on failure."""
        try:
            self._last_good = self._read_once()
            return self._last_good
        except (ModbusException, ConnectionException, OSError, ValueError) as exc:
            self._logger.error("Relay Modbus read failed: %s", exc)
            try:
                self._client.close()
            except Exception:  # pragma: no cover - best effort
                pass
        if self._last_good is not None:
            return self._last_good
        return RelayReading(
            timestamp=_EPOCH,
            pickup_81u=False,
            trip_81u=False,
            breaker_52m_closed=False,
        )


def get_relay(settings) -> Optional[RelayInterface]:
    """Return the configured 81U relay / 52-M breaker reader, or None."""
    if settings.relay_backend == "SIMULATED":
        return SimulatedRelay()
    if settings.relay_backend == "MODBUS":
        return ModbusRelay(
            settings.relay_host,
            settings.relay_port,
            settings.relay_unit_id,
            resolve_relay_map(settings),
        )
    return None
