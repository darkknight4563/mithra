"""Battery (BESS) reading layer.

Mirrors the PLC layer: a small interface plus an in-process simulator. The
"target" control policy reads battery power and state of charge so it can see
a deficit that a grid-forming battery hides by holding frequency up.

Hardware: `SunSpecBess` reads a SunSpec-compliant battery/PCS over Modbus TCP
(BESS_BACKEND=SUNSPEC). It has been tested against mocked registers only.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Optional

from pymodbus.exceptions import ConnectionException, ModbusException, ModbusIOException

from app.models import BessReading


class BessInterface(ABC):
    """Abstract battery. Implementations return the current power and SOC."""

    @abstractmethod
    def read(self) -> BessReading:
        """Return the latest battery reading."""
        raise NotImplementedError


class SimulatedBess(BessInterface):
    """In-process fake battery whose power and SOC are set directly."""

    def __init__(self, power_kw: float = 0.0, soc_pct: float = 80.0) -> None:
        """Start idle at the given state of charge."""
        self.power_kw = power_kw
        self.soc_pct = soc_pct

    def read(self) -> BessReading:
        """Return the configured power and state of charge."""
        return BessReading(power_kw=self.power_kw, soc_pct=self.soc_pct)


# ---- SunSpec Modbus ---------------------------------------------------------
#
# Register layouts below are from the SunSpec Alliance model definitions
# (github.com/sunspec/models, json/model_<id>.json), checked 28 Nov 2026.
# Offsets are relative to the model's first register (its ID point).
#
#   Map start : "SunS" = 0x5375 0x6E53 at the base address (40000, 50000 or
#               0), then a chain of models, each [ID, L, L registers of data],
#               ended by ID 0xFFFF (SunSpec Information Model Specification).
#   Model 1   : Common.  Mn (manufacturer) string[16] at 2, Md (model)
#               string[16] at 18. Logged once to identify the device.
#   Model 701 : DER AC Measurement.  W int16 at 10, W_SF sunssf at 116.
#               "Active power is positive for DER generation and negative for
#               absorption" = + discharge, our convention. Preferred source.
#   Model 713 : DER Storage Capacity.  SoC uint16 at 4, Pct_SF sunssf at 8.
#               Preferred SOC source.
#   Model 802 : Battery Base.  SoC uint16 at 11, W int16 at 47 ("Total power
#               flowing to/from the battery bank", DC, sign not defined by the
#               model), SoC_SF at 56, W_SF at 63 (W_SF optional). Fallback for
#               both values; its W is multiplied by BESS_DC_POWER_SIGN.
#   Model 714 (DER DC Measurement, DCW) is not used: DC power per port with
#   no defined sign adds nothing model 802 does not.
#
# Unimplemented values read 0x8000 (int16, sunssf) or 0xFFFF (uint16).
# Value = raw x 10^SF.
_SUNS = (0x5375, 0x6E53)
_END = 0xFFFF
_MAX_MODELS = 64
_POINTS = {  # (model, value offset, scale-factor offset, signed)
    "ac_w": (701, 10, 116, True),
    "dc_w": (802, 47, 63, True),
    "soc_713": (713, 4, 8, False),
    "soc_802": (802, 11, 56, False),
}


def _scaled(raw: int, sf_raw: int, signed: bool) -> Optional[float]:
    """Apply a SunSpec scale factor; None for unimplemented values."""
    if sf_raw == 0x8000 or raw == (0x8000 if signed else 0xFFFF):
        return None
    if signed and raw >= 0x8000:
        raw -= 0x10000
    sf = sf_raw - 0x10000 if sf_raw >= 0x8000 else sf_raw
    return raw * 10.0 ** sf


def _text(regs: list[int]) -> str:
    """Decode a SunSpec string (two ASCII chars per register, NUL padded)."""
    raw = b"".join(r.to_bytes(2, "big") for r in regs)
    return raw.split(b"\0", 1)[0].decode("ascii", "replace").strip()


class SunSpecBess(BessInterface):
    """SunSpec Modbus TCP battery reader: power (kW, + discharge) and SOC.

    The model chain is scanned on first read. On any failure the last good
    reading is returned with its original timestamp, so the target policy's
    staleness rule (no restores, shed to STALE_TARGET_KW) handles a dead link.
    Before the first good read a zero reading stamped at the epoch is
    returned, which is stale at once.
    """

    def __init__(
        self,
        host: str,
        port: int = 502,
        unit_id: int = 1,
        *,
        base: int = 40000,
        dc_power_sign: float = 1.0,
        client=None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Store connection params; accept an injected pymodbus client."""
        self.unit_id = unit_id
        self.base = base
        self.dc_power_sign = dc_power_sign
        self._logger = logger or logging.getLogger(__name__)
        self.models: Optional[dict[int, int]] = None  # model id -> start address
        self._last_good: Optional[BessReading] = None
        if client is not None:
            self._client = client
        else:  # pragma: no cover - real network client
            from pymodbus.client import ModbusTcpClient

            self._client = ModbusTcpClient(host=host, port=port)

    def _read(self, address: int, count: int) -> list[int]:
        """Read ``count`` holding registers at ``address``."""
        result = self._client.read_holding_registers(
            address, count=count, device_id=self.unit_id
        )
        if result.isError():
            raise ModbusIOException(f"Error response reading register {address}")
        return list(result.registers)

    def scan(self) -> dict[int, int]:
        """Walk the SunSpec model chain; return {model id: start address}."""
        if tuple(self._read(self.base, 2)) != _SUNS:
            raise ValueError(f"No SunSpec marker at {self.base}")
        models: dict[int, int] = {}
        address = self.base + 2
        for _ in range(_MAX_MODELS):
            model_id, length = self._read(address, 2)
            if model_id == _END:
                break
            models.setdefault(model_id, address)
            address += 2 + length
        if 1 in models:
            regs = self._read(models[1] + 2, 32)
            self._logger.info(
                "SunSpec battery: %s %s, models %s",
                _text(regs[:16]), _text(regs[16:]), sorted(models),
            )
        return models

    def _point(self, name: str) -> Optional[float]:
        """Read one scaled point if its model is present."""
        model, offset, sf_offset, signed = _POINTS[name]
        start = self.models.get(model) if self.models else None
        if start is None:
            return None
        raw = self._read(start + offset, 1)[0]
        sf_raw = self._read(start + sf_offset, 1)[0]
        return _scaled(raw, sf_raw, signed)

    def _read_once(self) -> BessReading:
        """Scan if needed, then read power and SOC."""
        if self.models is None:
            self.models = self.scan()
        watts = self._point("ac_w")
        if watts is None:
            dc = self._point("dc_w")
            watts = dc * self.dc_power_sign if dc is not None else None
        soc = self._point("soc_713")
        if soc is None:
            soc = self._point("soc_802")
        if watts is None or soc is None:
            raise ValueError(
                f"SunSpec device lacks power or SOC (models {sorted(self.models)})"
            )
        return BessReading(power_kw=round(watts / 1000.0, 2), soc_pct=round(soc, 1))

    def read(self) -> BessReading:
        """Return the latest reading, or the last good one if the read fails."""
        try:
            self._last_good = self._read_once()
            return self._last_good
        except (ModbusException, ConnectionException, OSError, ValueError) as exc:
            self._logger.error("SunSpec battery read failed: %s", exc)
            self.models = None  # rescan next time (device may have restarted)
            try:
                self._client.close()
            except Exception:  # pragma: no cover - best effort
                pass
        if self._last_good is not None:
            return self._last_good
        return BessReading(
            timestamp=datetime.fromtimestamp(0, timezone.utc), power_kw=0.0, soc_pct=0.0
        )


def get_bess(settings) -> Optional[BessInterface]:
    """Return the configured battery source, or None when there is no battery."""
    if settings.bess_backend == "SIMULATED":
        return SimulatedBess()
    if settings.bess_backend == "SUNSPEC":
        return SunSpecBess(
            settings.bess_host,
            settings.bess_port,
            settings.bess_unit_id,
            base=settings.bess_sunspec_base,
            dc_power_sign=settings.bess_dc_power_sign,
        )
    return None
